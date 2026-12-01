//! Native request routing.
//!
//! This replaces the axum `Router` and its tower layers on the request path. One
//! `matchit` lookup finds the route. The native controls run around it, and the
//! handler runs without boxed futures or a per-request service clone. The
//! observable behaviour matches what the axum router did for Bessemer's routes:
//! - paths are matched with the same `matchit` syntax and percent-decoded the
//!   same way;
//! - `GET` routes also answer `HEAD`;
//! - 404 and 405 come from the same fallbacks, and 405 carries an `Allow`
//!   header;
//! - the matched template labels telemetry;
//! - Starlette's `int`, `float` and `uuid` path converters are checked right
//!   after the lookup, and a value that does not match is a 404; a `path`
//!   converter is a catch-all that also matches an empty remainder.
//! - `Content-Length` is set from an exact body size, and `HEAD` bodies are
//!   removed last.

use crate::{RequestInfo, Route, ServerState, controls, error};
use axum::{
    body::{Body, HttpBody},
    extract::{ConnectInfo, Request},
    http::{HeaderValue, Method, StatusCode, header},
    response::Response,
};
use std::{collections::HashMap, net::SocketAddr, sync::Arc, time::Instant};

/// Path parameters, percent-decoded, or `Err` when a value is not UTF-8.
pub(crate) type PathParams = Result<PathValues, ()>;

/// A request's decoded path parameters in template order. A route has a few
/// at most, so a list searched in place replaces a hashed map, and the names
/// are the route's own shared strings rather than copies.
#[derive(Debug, Default)]
pub(crate) struct PathValues(Vec<(Arc<str>, String)>);

impl PathValues {
    pub(crate) fn get(&self, name: &str) -> Option<&str> {
        self.0
            .iter()
            .find(|(key, _)| &**key == name)
            .map(|(_, value)| value.as_str())
    }

    pub(crate) fn take(&mut self, name: &str) -> Option<String> {
        let index = self.0.iter().position(|(key, _)| &**key == name)?;
        Some(self.0.swap_remove(index).1)
    }

    pub(crate) fn into_map(self) -> HashMap<String, String> {
        self.0
            .into_iter()
            .map(|(name, value)| (name.to_string(), value))
            .collect()
    }
}

impl std::ops::Index<&str> for PathValues {
    type Output = String;

    fn index(&self, name: &str) -> &String {
        &self
            .0
            .iter()
            .find(|(key, _)| &**key == name)
            .expect("no such path parameter")
            .1
    }
}

/// The parameter names in a path template, in order: `{name}` and `{*name}`,
/// with `{{` and `}}` as literal braces.
fn template_names(template: &str) -> Vec<Arc<str>> {
    let mut names = Vec::new();
    let bytes = template.as_bytes();
    let mut index = 0;
    while index < bytes.len() {
        match bytes[index] {
            b'{' if bytes.get(index + 1) == Some(&b'{') => index += 2,
            b'{' => {
                let end = template[index..]
                    .find('}')
                    .map_or(bytes.len(), |n| index + n);
                let name = &template[index + 1..end];
                names.push(Arc::from(name.strip_prefix('*').unwrap_or(name)));
                index = end + 1;
            }
            _ => index += 1,
        }
    }
    names
}

/// A Starlette path converter other than `str`, which needs nothing.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Converter {
    Int,
    Float,
    Uuid,
    /// The catch-all `{*name}` that `{name:path}` becomes.
    Path,
}

impl Converter {
    pub(crate) fn parse(name: &str) -> Option<Self> {
        match name {
            "int" => Some(Self::Int),
            "float" => Some(Self::Float),
            "uuid" => Some(Self::Uuid),
            "path" => Some(Self::Path),
            _ => None,
        }
    }

    /// Whether a decoded value matches Starlette's pattern for the converter.
    fn matches(self, value: &str) -> bool {
        let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
        match self {
            // `[0-9]+`
            Self::Int => digits(value),
            // `[0-9]+(\.[0-9]+)?`
            Self::Float => match value.split_once('.') {
                Some((whole, fraction)) => digits(whole) && digits(fraction),
                None => digits(value),
            },
            // Lower-case hyphenated hex, 8-4-4-4-12.
            Self::Uuid => {
                value.len() == 36
                    && value.bytes().enumerate().all(|(index, byte)| {
                        if matches!(index, 8 | 13 | 18 | 23) {
                            byte == b'-'
                        } else {
                            matches!(byte, b'0'..=b'9' | b'a'..=b'f')
                        }
                    })
            }
            Self::Path => true,
        }
    }
}

/// A `matchit` value: the path entry, and whether this is the extra path a
/// `{name:path}` route registers for an empty remainder (`/files/`).
#[derive(Clone, Copy)]
struct Target {
    entry: usize,
    empty_tail: bool,
}

struct PathEntry {
    template: Box<str>,
    /// The template's parameter names, in the order `matchit` reports them.
    names: Box<[Arc<str>]>,
    /// Converters to check after a match; empty for most routes.
    checks: Box<[(Box<str>, Converter)]>,
    /// The `{name:path}` parameter's name, when the path ends in one.
    tail: Option<Box<str>>,
    /// Routes in registration order. Each path has at most one per method.
    routes: Vec<Route>,
    /// The `Allow` value axum built for this path, used on 405 responses.
    allow: HeaderValue,
}

/// Compiled routes: one `matchit` entry per path, with its methods.
struct Table {
    paths: matchit::Router<Target>,
    entries: Vec<PathEntry>,
}

/// An HTTP/2 extended CONNECT for a WebSocket (RFC 8441), which the
/// transport hands on as a GET. Only HTTP/2 requests can be one, so others
/// skip the extensions lookup.
fn opens_websocket(request: &Request) -> bool {
    request.version() == axum::http::Version::HTTP_2
        && request
            .extensions()
            .get::<crate::websocket::Http2Connect>()
            .is_some()
}

/// The refusal of an extended CONNECT to something that is not a WebSocket
/// route: any status but a `2xx` fails the client's handshake.
fn not_a_websocket_route() -> Response {
    error(StatusCode::BAD_REQUEST, "Not a WebSocket route")
}

pub(crate) struct Dispatcher {
    table: Table,
    state: Arc<ServerState>,
    controls: Arc<controls::Controls>,
}

enum Selected<'a> {
    Route(&'a Route),
    MethodNotAllowed,
    NotFound,
}

/// The methods one route adds to `Allow`. `GET` routes also answer `HEAD`.
pub(crate) fn allowed(method: &Method) -> &'static [&'static str] {
    match *method {
        Method::GET => &["GET", "HEAD"],
        Method::HEAD => &["HEAD"],
        Method::POST => &["POST"],
        Method::PUT => &["PUT"],
        Method::PATCH => &["PATCH"],
        Method::DELETE => &["DELETE"],
        Method::OPTIONS => &["OPTIONS"],
        Method::TRACE => &["TRACE"],
        Method::CONNECT => &["CONNECT"],
        _ => &[],
    }
}

fn validate_path(path: &str) -> Result<(), String> {
    if !path.starts_with('/') {
        return Err(format!("route path must start with `/`: {path}"));
    }
    // Pre-0.8 axum capture syntax is rejected rather than matched literally.
    if path
        .split('/')
        .any(|segment| segment.starts_with(':') || segment.starts_with('*'))
    {
        return Err(format!("invalid route path: {path}"));
    }
    Ok(())
}

impl Table {
    fn new(routes: Vec<Route>) -> Result<Self, String> {
        let mut paths = matchit::Router::new();
        let mut entries: Vec<PathEntry> = Vec::new();
        let mut by_template: HashMap<String, usize> = HashMap::new();
        for route in routes {
            validate_path(&route.path)?;
            if allowed(&route.method).is_empty() {
                return Err(format!("unsupported route method: {}", route.method));
            }
            // A route's own methods are deduplicated; merging another route
            // into the same path appends its list, as axum did.
            let mut own = String::new();
            for method in allowed(&route.method) {
                if !own.contains(method) {
                    if !own.is_empty() {
                        own.push(',');
                    }
                    own.push_str(method);
                }
            }
            if let Some(&index) = by_template.get(&route.path) {
                let entry = &mut entries[index];
                // Python rejects this first; the check keeps one set of
                // converters per path.
                if entry.routes[0].converters != route.converters {
                    return Err(format!(
                        "routes at {} declare different path converters",
                        route.path
                    ));
                }
                if entry
                    .routes
                    .iter()
                    .any(|existing| existing.method == route.method)
                {
                    return Err(format!(
                        "invalid or conflicting route: {} {}",
                        route.method, route.path
                    ));
                }
                let mut allow = entry.allow.to_str().unwrap_or("").to_owned();
                allow.push(',');
                allow.push_str(&own);
                entry.allow = HeaderValue::from_str(&allow).map_err(|e| e.to_string())?;
                entry.routes.push(route);
                continue;
            }
            let index = entries.len();
            paths
                .insert(
                    route.path.clone(),
                    Target {
                        entry: index,
                        empty_tail: false,
                    },
                )
                .map_err(|_| format!("invalid or conflicting route: {}", route.path))?;
            by_template.insert(route.path.clone(), index);
            let checks = route
                .converters
                .iter()
                .filter(|(_, converter)| *converter != Converter::Path)
                .map(|(name, converter)| (name.clone().into_boxed_str(), *converter))
                .collect();
            let tail = route
                .converters
                .iter()
                .find(|(_, converter)| *converter == Converter::Path)
                .map(|(name, _)| name.clone().into_boxed_str());
            entries.push(PathEntry {
                template: route.path.clone().into_boxed_str(),
                names: template_names(&route.path).into(),
                checks,
                tail,
                allow: HeaderValue::from_str(&own).map_err(|e| e.to_string())?,
                routes: vec![route],
            });
        }
        // Starlette's `{name:path}` matches an empty remainder, which a
        // `matchit` catch-all does not: `/files/{*rest}` also registers
        // `/files/`. An explicit route at that path keeps it.
        for (index, entry) in entries.iter().enumerate() {
            let Some(name) = &entry.tail else { continue };
            let Some(bare) = entry.template.strip_suffix(&format!("{{*{name}}}")) else {
                return Err(format!("invalid route path: {}", entry.template));
            };
            if by_template.contains_key(bare) {
                continue;
            }
            paths
                .insert(
                    bare,
                    Target {
                        entry: index,
                        empty_tail: true,
                    },
                )
                .map_err(|_| format!("invalid or conflicting route: {}", entry.template))?;
        }
        Ok(Self { paths, entries })
    }

    /// The path entry and its decoded parameters, when the path matches.
    fn lookup(&self, path: &str) -> Option<(&PathEntry, PathParams)> {
        let matched = self.paths.at(path).ok()?;
        let target = *matched.value;
        let entry = &self.entries[target.entry];
        let mut params = if matched.params.is_empty() {
            Ok(PathValues::default())
        } else {
            decode_params(&matched.params, &entry.names)
        };
        if target.empty_tail
            && let (Ok(values), Some(name)) = (&mut params, &entry.tail)
        {
            values.0.push((Arc::from(&**name), String::new()));
        }
        // A converter that does not match means the route does not match,
        // as in Starlette. Invalid UTF-8 is left to the handler's 400.
        if !entry.checks.is_empty()
            && let Ok(values) = &params
            && !entry.checks.iter().all(|(name, converter)| {
                values
                    .get(name)
                    .is_some_and(|value| converter.matches(value))
            })
        {
            return None;
        }
        Some((entry, params))
    }

    /// When `path` has no route, check whether toggling a trailing slash
    /// reaches a Python HTTP route with `redirect_slashes` enabled.
    fn redirect_slash(&self, uri: &axum::http::Uri, method: &Method) -> Option<Response> {
        let path = uri.path();
        // A Location starting `//` is a protocol-relative URL, which a
        // browser would follow to another host: never redirect such a path.
        if path == "/" || !path.starts_with('/') || crate::static_files::protocol_relative(path) {
            return None;
        }
        let alternate = if let Some(stripped) = path.strip_suffix('/') {
            if stripped.is_empty() || stripped.ends_with('/') {
                return None;
            }
            stripped.to_owned()
        } else {
            format!("{path}/")
        };
        let matched = self.paths.at(&alternate).ok()?;
        let target = *matched.value;
        if target.empty_tail {
            return None;
        }
        let entry = &self.entries[target.entry];
        if entry.tail.is_some() {
            return None;
        }
        let params = if matched.params.is_empty() {
            Ok(PathValues::default())
        } else {
            decode_params(&matched.params, &entry.names)
        };
        if !entry.checks.is_empty()
            && let Ok(values) = &params
            && !entry.checks.iter().all(|(name, converter)| {
                values
                    .get(name)
                    .is_some_and(|value| converter.matches(value))
            })
        {
            return None;
        }
        match select(&entry.routes, method) {
            Selected::Route(route) if route.redirect_slashes && !route.websocket => {
                let mut location = if route.root_path.is_empty() {
                    alternate
                } else {
                    let mut location =
                        String::with_capacity(route.root_path.len() + alternate.len());
                    location.push_str(&route.root_path);
                    location.push_str(&alternate);
                    location
                };
                if !location.starts_with('/') || crate::static_files::protocol_relative(&location) {
                    return None;
                }
                if let Some(query) = uri.query() {
                    location.push('?');
                    location.push_str(query);
                }
                let mut response = Response::new(Body::empty());
                *response.status_mut() = StatusCode::TEMPORARY_REDIRECT;
                if let Ok(value) = HeaderValue::from_str(&location) {
                    response.headers_mut().insert(header::LOCATION, value);
                }
                Some(response)
            }
            _ => None,
        }
    }
}

impl Dispatcher {
    pub(crate) fn new(
        routes: Vec<Route>,
        state: Arc<ServerState>,
        controls: Arc<controls::Controls>,
    ) -> Result<Self, String> {
        Ok(Self {
            table: Table::new(routes)?,
            state,
            controls,
        })
    }

    pub(crate) fn set_shutting_down(&self) {
        self.state.native.set_shutting_down();
    }

    /// Serve one request. `direct` is given by the HTTP/1 writer, which then
    /// writes the headers it collects itself (see `controls::DirectHeaders`).
    ///
    /// The request is borrowed from the caller, which holds it anyway: by
    /// value it would be copied into this future and into the handler's.
    pub(crate) async fn call(
        &self,
        request: &mut Request,
        peer: Option<SocketAddr>,
        mut direct: Option<&mut controls::DirectHeaders>,
    ) -> Response {
        let received = direct
            .as_deref()
            .and_then(|direct| direct.received)
            .unwrap_or_else(Instant::now);
        let method = request.method().clone();
        let (entry, params) = match self.table.lookup(request.uri().path()) {
            Some((entry, params)) => (Some(entry), params),
            None => (None, Ok(PathValues::default())),
        };
        let selected = match entry {
            None => Selected::NotFound,
            Some(entry) => select(&entry.routes, &method),
        };
        let template = entry.map_or("<unmatched>", |entry| &*entry.template);
        // With compression on, `If-None-Match` tells which representation a
        // `304` revalidates; it is read now, before the handler has the request.
        let (coding, if_none_match) = match self.controls.compression() {
            Some(compression) => (
                compression.negotiate(request.headers()),
                request.headers().get(header::IF_NONE_MATCH).cloned(),
            ),
            None => (None, None),
        };
        let peer = peer.or_else(|| {
            request
                .extensions()
                .get::<ConnectInfo<SocketAddr>>()
                .map(|value| value.0)
        });
        let controls::Begin { context, response } = self
            .controls
            .begin(
                request.method(),
                request.uri(),
                request.headers(),
                peer,
                received,
            )
            .await;
        // The handler's view of the request carries the id (ours replaces a
        // client's unusable one). Only a route that reads headers can see
        // it, so the others are spared the insertion.
        if let Selected::Route(route) = &selected
            && (route.plan.reads_headers || route.websocket)
            && let Some(request_id) = context.request_id_header()
        {
            request
                .headers_mut()
                .insert(controls::X_REQUEST_ID, request_id.clone());
        }
        let secure = request.extensions().get::<crate::transport::Secure>();
        let info = RequestInfo {
            request_id: context.request_id_header().cloned(),
            client: context.client_ip,
            claims: context.claims.clone(),
            secure: secure.is_some(),
            client_certificate: secure.and_then(|secure| secure.client_certificate.clone()),
            trace: context.trace_parent(),
            received,
        };
        let mut response = match response {
            // A success would read as an open tunnel to an extended CONNECT.
            Some(response) if response.status().is_success() && opens_websocket(request) => {
                not_a_websocket_route()
            }
            Some(response) => *response,
            None => match selected {
                Selected::Route(route) => {
                    if route.websocket && !self.controls.websocket_origin_allowed(request.headers())
                    {
                        error(StatusCode::FORBIDDEN, "WebSocket origin is not allowed")
                    } else if !route.websocket && opens_websocket(request) {
                        // Refused before the handler runs: its response
                        // would read as an accepted handshake.
                        not_a_websocket_route()
                    } else {
                        // Not boxed: borrowing the request and its info, the
                        // handler's future is a few hundred bytes.
                        crate::handle(
                            &self.state,
                            route,
                            params,
                            &info,
                            request,
                            self.controls
                                .compression()
                                .and_then(|compression| compression.file_preview(coding)),
                            // Only a plain response may skip the controls'
                            // map: they add nothing to its headers.
                            direct
                                .as_deref_mut()
                                .filter(|_| self.controls.plain_responses()),
                        )
                        .await
                    }
                }
                // Only the router's own 405 names the path's methods: a
                // control's rejection (401, 403, 429...) comes first and must
                // not tell an unauthenticated client which methods exist.
                Selected::MethodNotAllowed => {
                    let mut response = error(StatusCode::METHOD_NOT_ALLOWED, "Method Not Allowed");
                    if let Some(entry) = entry {
                        response
                            .headers_mut()
                            .insert(header::ALLOW, entry.allow.clone());
                    }
                    response
                }
                Selected::NotFound => match self.table.redirect_slash(request.uri(), &method) {
                    Some(redirect) => redirect,
                    None => error(StatusCode::NOT_FOUND, "Not Found"),
                },
            },
        };
        // The rare asynchronous steps are boxed so their futures do not
        // enlarge (and get copied with) every request's future.
        if controls::Controls::needs_resolution(&response) {
            response = Box::pin(self.controls.resolve_response(response)).await;
        }
        let omit_head_length = if let Some(compression) = self.controls.compression() {
            // A file's 304 or 206 says what its 200 would have been.
            if response
                .extensions()
                .get::<crate::compression::Representation>()
                .is_some()
            {
                response = Box::pin(compression.complete(
                    coding,
                    if_none_match.as_ref(),
                    response,
                    &self.state.response_bytes,
                ))
                .await;
            }
            if method == Method::HEAD {
                if let Some(coding) = coding
                    && response
                        .extensions()
                        .get::<crate::static_files::FileProbe>()
                        .is_some()
                {
                    let (completed, omit) = Box::pin(compression.prepare_file_head(
                        coding,
                        response,
                        &self.state.response_bytes,
                    ))
                    .await;
                    response = completed;
                    omit
                } else {
                    compression.prepare_head(coding, &mut response)
                }
            } else {
                response =
                    Box::pin(compression.apply(coding, response, &self.state.response_bytes)).await;
                false
            }
        } else {
            false
        };
        self.controls
            .finish(&context, &mut response, template, direct);
        finish(&method, &mut response, omit_head_length);
        response
    }
}

fn select<'a>(routes: &'a [Route], method: &Method) -> Selected<'a> {
    if let Some(route) = routes.iter().find(|route| route.method == *method) {
        return Selected::Route(route);
    }
    if *method == Method::HEAD
        && let Some(route) = routes.iter().find(|route| route.method == Method::GET)
    {
        return Selected::Route(route);
    }
    Selected::MethodNotAllowed
}

fn decode_params(params: &matchit::Params<'_, '_>, names: &[Arc<str>]) -> PathParams {
    let mut decoded = Vec::with_capacity(params.len());
    // `matchit` reports parameters in template order, which `names` follows;
    // a mismatch (never seen) falls back to copying the name.
    let aligned = names.len() == params.len();
    for (index, (name, value)) in params.iter().enumerate() {
        let value = percent_encoding::percent_decode_str(value)
            .decode_utf8()
            .map_err(|_| ())?;
        let name = match names.get(index) {
            Some(shared) if aligned && **shared == *name => shared.clone(),
            _ => Arc::from(name),
        };
        decoded.push((name, value.into_owned()));
    }
    Ok(PathValues(decoded))
}

/// Drop HEAD bodies, retaining known lengths and omitting unknown encoded lengths.
fn finish(method: &Method, response: &mut Response, omit_head_length: bool) {
    if *method != Method::HEAD {
        return;
    }
    if !omit_head_length
        && !response.headers().contains_key(header::CONTENT_LENGTH)
        && let Some(size) = response.body().size_hint().exact()
    {
        let value = if size == 0 {
            HeaderValue::from_static("0")
        } else {
            HeaderValue::from(size)
        };
        response.headers_mut().insert(header::CONTENT_LENGTH, value);
    }
    *response.body_mut() = Body::empty();
}

#[cfg(test)]
mod tests {
    use super::*;

    fn route(id: usize, method: Method, path: &str) -> Route {
        Route {
            id,
            path: path.to_owned(),
            root_path: String::new(),
            method,
            health: false,
            static_body: None,
            files: None,
            needs_request: false,
            needs_principal: false,
            websocket: false,
            redirect_slashes: true,
            strict_content_type: true,
            status: 200,
            timeout: None,
            parameters: Vec::new(),
            converters: Vec::new(),
            plan: Default::default(),
        }
    }

    fn selected_id(table: &Table, method: Method, path: &str) -> Option<usize> {
        let (entry, _) = table.lookup(path)?;
        match select(&entry.routes, &method) {
            Selected::Route(route) => Some(route.id),
            _ => None,
        }
    }

    #[test]
    fn methods_select_routes_and_get_answers_head() {
        let table = Table::new(vec![
            route(0, Method::GET, "/items"),
            route(1, Method::POST, "/items"),
            route(2, Method::HEAD, "/only-head"),
        ])
        .unwrap();
        assert_eq!(selected_id(&table, Method::GET, "/items"), Some(0));
        assert_eq!(selected_id(&table, Method::HEAD, "/items"), Some(0));
        assert_eq!(selected_id(&table, Method::POST, "/items"), Some(1));
        assert_eq!(selected_id(&table, Method::PUT, "/items"), None);
        assert_eq!(selected_id(&table, Method::GET, "/only-head"), None);
        assert!(table.lookup("/missing").is_none());
        // Each route adds its methods; a GET route also allows HEAD.
        let (entry, _) = table.lookup("/items").unwrap();
        assert_eq!(entry.allow, "GET,HEAD,POST");
    }

    #[test]
    fn slash_redirects_stay_on_this_host() {
        let table = Table::new(vec![
            route(0, Method::GET, "/items/"),
            route(1, Method::GET, "/{a}/{b}/"),
        ])
        .unwrap();
        let redirect = |path: &str| {
            let uri: axum::http::Uri = path.parse().unwrap();
            table.redirect_slash(&uri, &Method::GET).map(|response| {
                (
                    response.status(),
                    response.headers()[header::LOCATION]
                        .to_str()
                        .unwrap()
                        .to_owned(),
                )
            })
        };
        assert_eq!(
            redirect("/items?q=1"),
            Some((StatusCode::TEMPORARY_REDIRECT, "/items/?q=1".to_owned()))
        );
        // `//evil.example/x` would become a protocol-relative Location.
        assert_eq!(redirect("//evil.example/x"), None);
        assert_eq!(redirect("//evil.example"), None);
        // Browsers read a backslash after the first slash as another slash.
        if "/\\evil.example/x".parse::<axum::http::Uri>().is_ok() {
            assert_eq!(redirect("/\\evil.example/x"), None);
        }

        let mut rooted = route(0, Method::GET, "/items/");
        rooted.root_path = "/api/v1".to_owned();
        let rooted_table = Table::new(vec![rooted]).unwrap();
        let rooted_redirect = |path: &str| {
            let uri: axum::http::Uri = path.parse().unwrap();
            rooted_table
                .redirect_slash(&uri, &Method::GET)
                .map(|response| {
                    (
                        response.status(),
                        response.headers()[header::LOCATION]
                            .to_str()
                            .unwrap()
                            .to_owned(),
                    )
                })
        };
        assert_eq!(
            rooted_redirect("/items?q=1"),
            Some((
                StatusCode::TEMPORARY_REDIRECT,
                "/api/v1/items/?q=1".to_owned()
            ))
        );
        assert_eq!(rooted_redirect("//evil.example"), None);
    }

    #[test]
    fn an_explicit_head_route_wins_over_get() {
        let table = Table::new(vec![
            route(0, Method::GET, "/a"),
            route(1, Method::HEAD, "/a"),
        ])
        .unwrap();
        assert_eq!(selected_id(&table, Method::HEAD, "/a"), Some(1));
        assert_eq!(table.lookup("/a").unwrap().0.allow, "GET,HEAD,HEAD");
    }

    #[test]
    fn parameters_are_percent_decoded_and_must_be_utf8() {
        let table = Table::new(vec![
            route(0, Method::GET, "/items/{item_id}"),
            route(1, Method::GET, "/files/{*rest}"),
        ])
        .unwrap();
        let (_, params) = table.lookup("/items/a%20b").unwrap();
        assert_eq!(params.unwrap()["item_id"], "a b");
        let (_, params) = table.lookup("/files/x/y%2Fz").unwrap();
        assert_eq!(params.unwrap()["rest"], "x/y/z");
        let (_, params) = table.lookup("/items/%FF").unwrap();
        assert!(params.is_err());
        assert!(table.lookup("/items/").is_none());
    }

    fn converted(id: usize, method: Method, path: &str, converters: &[(&str, &str)]) -> Route {
        let mut route = route(id, method, path);
        route.converters = converters
            .iter()
            .map(|(name, converter)| ((*name).to_owned(), Converter::parse(converter).unwrap()))
            .collect();
        route
    }

    #[test]
    fn converters_gate_the_match() {
        let table = Table::new(vec![
            converted(0, Method::GET, "/i/{id}", &[("id", "int")]),
            converted(1, Method::GET, "/f/{x}", &[("x", "float")]),
            converted(2, Method::GET, "/u/{u}", &[("u", "uuid")]),
            route(3, Method::GET, "/s/{s}"),
        ])
        .unwrap();
        assert_eq!(selected_id(&table, Method::GET, "/i/42"), Some(0));
        assert!(table.lookup("/i/-1").is_none());
        assert!(table.lookup("/i/4x").is_none());
        assert_eq!(selected_id(&table, Method::GET, "/f/1.5"), Some(1));
        assert_eq!(selected_id(&table, Method::GET, "/f/3"), Some(1));
        assert!(table.lookup("/f/1.").is_none());
        assert!(table.lookup("/f/.5").is_none());
        assert!(table.lookup("/f/1e3").is_none());
        let uuid = "/u/0b5e3c9a-2a1f-4b7e-9c3d-1e2f3a4b5c6d";
        assert_eq!(selected_id(&table, Method::GET, uuid), Some(2));
        assert!(
            table
                .lookup(&uuid.to_uppercase().replace("/U/", "/u/"))
                .is_none()
        );
        assert!(table.lookup("/u/not-a-uuid").is_none());
        assert_eq!(selected_id(&table, Method::GET, "/s/anything"), Some(3));
    }

    #[test]
    fn a_path_converter_matches_slashes_and_an_empty_remainder() {
        let table = Table::new(vec![converted(
            0,
            Method::GET,
            "/files/{*rest}",
            &[("rest", "path")],
        )])
        .unwrap();
        let (_, params) = table.lookup("/files/a/b%20c").unwrap();
        assert_eq!(params.unwrap()["rest"], "a/b c");
        let (_, params) = table.lookup("/files/").unwrap();
        assert_eq!(params.unwrap()["rest"], "");
        assert!(table.lookup("/files").is_none());
        // An explicit route at the bare path keeps it.
        let table = Table::new(vec![
            converted(0, Method::GET, "/files/{*rest}", &[("rest", "path")]),
            route(1, Method::GET, "/files/"),
        ])
        .unwrap();
        assert_eq!(selected_id(&table, Method::GET, "/files/"), Some(1));
        assert_eq!(selected_id(&table, Method::GET, "/files/x"), Some(0));
    }

    #[test]
    fn routes_sharing_a_path_must_share_converters() {
        assert!(
            Table::new(vec![
                converted(0, Method::GET, "/i/{id}", &[("id", "int")]),
                route(1, Method::POST, "/i/{id}"),
            ])
            .is_err()
        );
        assert!(
            Table::new(vec![
                converted(0, Method::GET, "/i/{id}", &[("id", "int")]),
                converted(1, Method::POST, "/i/{id}", &[("id", "int")]),
            ])
            .is_ok()
        );
    }

    #[test]
    fn duplicate_methods_and_invalid_paths_are_rejected() {
        assert!(
            Table::new(vec![
                route(0, Method::GET, "/a"),
                route(1, Method::GET, "/a"),
            ])
            .is_err()
        );
        assert!(
            Table::new(vec![
                route(0, Method::GET, "/{a}"),
                route(1, Method::GET, "/{b}"),
            ])
            .is_err()
        );
        assert!(Table::new(vec![route(0, Method::GET, "a")]).is_err());
        assert!(Table::new(vec![route(0, Method::GET, "/:a")]).is_err());
    }

    #[test]
    fn content_length_is_set_before_a_head_body_is_removed() {
        let mut response = Response::new(Body::from("hello"));
        finish(&Method::HEAD, &mut response, false);
        assert_eq!(response.headers()[header::CONTENT_LENGTH], "5");
        assert_eq!(response.body().size_hint().exact(), Some(0));
        let mut response = Response::new(Body::empty());
        finish(&Method::HEAD, &mut response, false);
        assert_eq!(response.headers()[header::CONTENT_LENGTH], "0");
        // Other methods leave the length to the server, which writes it from
        // the body's exact size.
        let mut response = Response::new(Body::from("hello"));
        finish(&Method::GET, &mut response, false);
        assert!(!response.headers().contains_key(header::CONTENT_LENGTH));
        assert_eq!(response.body().size_hint().exact(), Some(5));
    }

    #[test]
    fn an_unknown_head_length_is_not_replaced_with_zero() {
        let mut response = Response::new(Body::empty());
        finish(&Method::HEAD, &mut response, true);
        assert!(!response.headers().contains_key(header::CONTENT_LENGTH));
        assert!(response.body().is_end_stream());
    }

    fn test_state() -> Arc<crate::ServerState> {
        Arc::new(pyo3::Python::attach(|py| crate::ServerState {
            dispatch: py.None(),
            native: crate::bridge::Lanes::new(Vec::new()),
            capacity: Arc::new(tokio::sync::Semaphore::new(1)),
            max_body_size: 8,
            max_response_size: 64,
            request_bytes: crate::budget::ByteBudget::new(8),
            response_bytes: crate::budget::ByteBudget::new(64),
            stream_spill_bytes: crate::streaming::SpillBudget::new(64),
            body_waits: crate::budget::BodyWaits::new(1),
            request_timeout: std::time::Duration::from_secs(1),
            deadlines: crate::deadline::Deadlines::default(),
            websocket_compression: false,
            websocket_sessions: Arc::new(tokio::sync::Semaphore::new(1)),
            uploads: None,
        }))
    }

    /// `Allow` belongs to the router's own 405. A control's rejection of a
    /// request whose method the path lacks must look the same as its
    /// rejection of an unknown path, or it lists the methods to anyone.
    #[test]
    fn only_the_routers_own_405_names_the_methods() {
        let controls =
            controls::Controls::from_json(&serde_json::json!({"allowed_hosts": ["good.test"]}))
                .unwrap();
        let dispatcher = Dispatcher::new(
            vec![
                route(0, Method::GET, "/private"),
                route(1, Method::POST, "/private"),
            ],
            test_state(),
            Arc::new(controls),
        )
        .unwrap();
        let runtime = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        let send = |method: Method, path: &str, host: Option<&'static str>| {
            let mut request = axum::http::Request::builder()
                .method(method)
                .uri(path)
                .body(Body::empty())
                .unwrap();
            if let Some(host) = host {
                request
                    .headers_mut()
                    .insert(header::HOST, HeaderValue::from_static(host));
            }
            let response = runtime.block_on(dispatcher.call(&mut request, None, None));
            (
                response.status(),
                response.headers().get(header::ALLOW).cloned(),
            )
        };
        assert_eq!(
            send(Method::PUT, "/private", Some("good.test")),
            (
                StatusCode::METHOD_NOT_ALLOWED,
                Some(HeaderValue::from_static("GET,HEAD,POST"))
            )
        );
        for path in ["/private", "/nonexistent"] {
            assert_eq!(
                send(Method::PUT, path, Some("evil.test")),
                (StatusCode::BAD_REQUEST, None),
                "{path}"
            );
        }
        assert_eq!(
            send(Method::PUT, "/nonexistent", Some("good.test")),
            (StatusCode::NOT_FOUND, None)
        );
    }

    fn size_of<F>(_: &F) -> usize {
        std::mem::size_of::<F>()
    }

    /// The futures a request holds, sized so a regression that makes them
    /// (and the copies made when they are boxed or moved) larger is caught.
    #[test]
    fn request_futures_stay_small() {
        let capacity = Arc::new(tokio::sync::Semaphore::new(1));
        let state = pyo3::Python::attach(|py| crate::ServerState {
            dispatch: py.None(),
            native: crate::bridge::Lanes::new(Vec::new()),
            capacity,
            max_body_size: 8,
            max_response_size: 64,
            request_bytes: crate::budget::ByteBudget::new(8),
            response_bytes: crate::budget::ByteBudget::new(64),
            stream_spill_bytes: crate::streaming::SpillBudget::new(64),
            body_waits: crate::budget::BodyWaits::new(1),
            request_timeout: std::time::Duration::from_secs(1),
            deadlines: crate::deadline::Deadlines::default(),
            websocket_compression: false,
            websocket_sessions: Arc::new(tokio::sync::Semaphore::new(1)),
            uploads: None,
        });
        let state = Arc::new(state);
        let controls = Arc::new(controls::Controls::from_json(&serde_json::Value::Null).unwrap());
        let dispatcher = Arc::new(Dispatcher::new(vec![], state.clone(), controls).unwrap());
        let request = || axum::http::Request::new(Body::empty());
        let (mut first, mut second) = (request(), request());
        let call = dispatcher.call(&mut first, None, None);
        let route = route(0, Method::GET, "/");
        let info = RequestInfo {
            request_id: None,
            client: None,
            claims: None,
            secure: false,
            client_certificate: None,
            trace: None,
            received: std::time::Instant::now(),
        };
        let handle = crate::handle(
            &state,
            &route,
            Ok(PathValues::default()),
            &info,
            &mut second,
            None,
            None,
        );
        let checked = crate::transport::ProtocolChecked {
            app: crate::transport::Application::Native(dispatcher.clone()),
            target_limit: 0,
            tls: None,
        };
        let outer = checked.call(request(), None, None);
        // Measured: 1272, 304 and 1816 bytes. The handler's future is part of
        // the dispatcher's, and the outermost is held in the HTTP/1
        // connection's future, so all three also count per connection.
        assert!(
            size_of(&call) <= 1400,
            "Dispatcher::call is {}",
            size_of(&call)
        );
        assert!(size_of(&handle) <= 400, "handle is {}", size_of(&handle));
        assert!(
            size_of(&outer) <= 1950,
            "ProtocolChecked::call is {}",
            size_of(&outer)
        );
        assert!(std::mem::size_of::<Request>() <= 256);
    }
}
