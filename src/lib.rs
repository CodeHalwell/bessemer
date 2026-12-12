#![forbid(unsafe_code)]

/// Write one diagnostic line to stderr in a single write. Worker processes
/// share stderr with each other and with their access logs, and `eprintln!`
/// writes each formatted piece separately, which lets another process's
/// record land in the middle of the line (and tear both).
macro_rules! diagnostic {
    ($($argument:tt)*) => {
        $crate::telemetry::write_diagnostic(&format!($($argument)*))
    };
}

#[cfg(target_os = "linux")]
mod accept_balance;
mod adaptive;
mod bridge;
mod invoker;
mod sync_pool;

// The native side allocates per request (HTTP parsing, headers, JSON values,
// queue entries). mimalloc's thread-local free lists are markedly cheaper
// than glibc malloc for this pattern. Python's own allocations are unaffected.
//
// A sanitizer cannot see inside mimalloc's memory, so the sanitizer jobs build
// with `--cfg bessemer_system_allocator` and test on the system allocator.
#[cfg(not(bessemer_system_allocator))]
#[global_allocator]
static GLOBAL: mimalloc::MiMalloc = mimalloc::MiMalloc;

mod budget;
mod compression;
mod controls;
mod conversion;
mod cookies;
mod deadline;
mod forms;
mod gc_allowance;
mod http1;
mod jwks;
mod jwt;
mod otel;

mod deferred;
mod permessage_deflate;
mod platform;
mod redis;
mod router;
mod static_files;
mod streaming;
mod telemetry;
mod tls;
mod transport;
mod uploads;
mod websocket;

use conversion::{Argument, encode_json_limited, parse_integer, python_to_json};

use axum::{
    Json,
    body::{Body, Bytes},
    extract::Request,
    http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, header},
    response::{IntoResponse, Response},
};
use pyo3::{
    exceptions::{PyTypeError, PyValueError},
    prelude::*,
    pybacked::PyBackedBytes,
    types::{PyBytes, PyCFunction, PyDict, PyList, PyTuple},
};
use serde_json::{Value, json};
use std::{
    borrow::Cow,
    collections::{HashMap, HashSet},
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::{
    sync::{OwnedSemaphorePermit, Semaphore, oneshot},
    time::Instant,
};

/// Where a parameter's value comes from, resolved once when routes load.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Source {
    Path,
    Query,
    Header,
    Cookie,
    Form,
    Body,
    File,
}

impl Source {
    fn parse(source: &str) -> Option<Self> {
        Some(match source {
            "path" => Self::Path,
            "query" => Self::Query,
            "header" => Self::Header,
            "cookie" => Self::Cookie,
            "form" => Self::Form,
            "body" => Self::Body,
            "file" => Self::File,
            _ => return None,
        })
    }

    /// The error location, as FastAPI reports it: form fields and files are
    /// under `body`.
    fn location(self) -> &'static str {
        match self {
            Self::Path => "path",
            Self::Query => "query",
            Self::Header => "header",
            Self::Cookie => "cookie",
            Self::Form | Self::File | Self::Body => "body",
        }
    }
}

/// A parameter's declared type, resolved once when routes load.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Kind {
    Str,
    Int,
    Float,
    Bool,
    Json,
    Upload,
    Bytes,
}

impl Kind {
    fn parse(kind: &str) -> Option<Self> {
        Some(match kind {
            "str" => Self::Str,
            "int" => Self::Int,
            "float" => Self::Float,
            "bool" => Self::Bool,
            "json" => Self::Json,
            "upload" => Self::Upload,
            "bytes" => Self::Bytes,
            _ => return None,
        })
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::Str => "str",
            Self::Int => "int",
            Self::Float => "float",
            Self::Bool => "bool",
            Self::Json => "json",
            Self::Upload => "upload",
            Self::Bytes => "bytes",
        }
    }
}

#[derive(Clone)]
struct Parameter {
    /// Shared with each request's arguments, so binding it never copies.
    name: Arc<str>,
    alias: String,
    /// The alias as a header name, for header parameters with a valid one.
    header: Option<HeaderName>,
    source: Source,
    kind: Kind,
    required: bool,
    default: Value,
    /// Form or file parameters that bind every matching part as a list.
    many: bool,
    /// Leave an absent optional input out of the arguments, so Python can
    /// tell it from an explicit JSON null (which runs functional validators).
    omit_absent: bool,
}

#[derive(Clone)]
struct Route {
    id: usize,
    path: String,
    root_path: String,
    method: Method,
    health: bool,
    static_body: Option<(Arc<[u8]>, HeaderValue)>,
    files: Option<Arc<static_files::StaticDir>>,
    needs_request: bool,
    needs_principal: bool,
    websocket: bool,
    redirect_slashes: bool,
    /// Refuse a JSON body sent without a Content-Type.
    strict_content_type: bool,
    limits: forms::Limits,
    status: u16,
    timeout: Option<Duration>,
    parameters: Vec<Parameter>,
    /// Starlette-style converters on path parameters (`{id:int}`), checked by
    /// the router. Empty for most routes.
    converters: Vec<(String, router::Converter)>,
    /// What the request path needs from the parameters, worked out once.
    plan: RoutePlan,
}

/// Per-route facts the request path would otherwise recompute from the
/// parameter list on every request.
#[derive(Clone, Copy, Default)]
struct RoutePlan {
    /// Parse the `Cookie` header: a cookie parameter, or the full request.
    reads_cookies: bool,
    /// The handler can see request headers: a header parameter, or the full
    /// request. No other route can tell what the request's header map holds.
    reads_headers: bool,
    /// A file parameter: multipart bodies may be spooled.
    has_files: bool,
    /// A form or file parameter: the body is parsed as a form.
    reads_form: bool,
    /// Parameters bound to the JSON body.
    body_count: usize,
}

impl RoutePlan {
    fn new(parameters: &[Parameter], needs_request: bool) -> Self {
        let has = |source| {
            parameters
                .iter()
                .any(|parameter| parameter.source == source)
        };
        Self {
            reads_cookies: needs_request || has(Source::Cookie),
            reads_headers: needs_request || has(Source::Header),
            has_files: has(Source::File),
            reads_form: has(Source::Form) || has(Source::File),
            body_count: parameters
                .iter()
                .filter(|parameter| parameter.source == Source::Body)
                .count(),
        }
    }
}

struct ServerState {
    dispatch: Py<PyAny>,
    /// The native handoff queues, one per worker event loop; when present,
    /// `dispatch` is not called.
    native: bridge::Lanes,
    capacity: Arc<Semaphore>,
    max_body_size: usize,
    max_response_size: usize,
    request_bytes: budget::ByteBudget,
    response_bytes: budget::ByteBudget,
    stream_spill_bytes: streaming::SpillBudget,
    /// The shared places of HTTP/2 streams waiting for more of their bodies,
    /// which hold no admission slot: `max_connections` of them, beyond each
    /// connection's own (see `budget::BodyWaits`).
    body_waits: budget::BodyWaits,
    request_timeout: Duration,
    /// Request deadlines, swept by one task instead of a timer per request.
    deadlines: deadline::Deadlines,
    /// Accept `permessage-deflate` when a WebSocket client offers it.
    websocket_compression: bool,
    /// WebSocket sessions, at most `max_connections` however they arrive:
    /// one HTTP/2 connection can carry many.
    websocket_sessions: Arc<Semaphore>,
    /// Disk spooling for multipart bodies over `max_body_size`, when enabled.
    uploads: Option<uploads::Settings>,
}

fn duration(value: f64, name: &str) -> PyResult<Duration> {
    if !value.is_finite() || value <= 0.0 || value > 86_400.0 {
        return Err(PyValueError::new_err(format!(
            "{name} must be finite and between 0 and 86400 seconds"
        )));
    }
    let duration = Duration::from_secs_f64(value);
    if duration.is_zero() {
        return Err(PyValueError::new_err(format!(
            "{name} must be at least one nanosecond"
        )));
    }
    Ok(duration)
}

fn field<'py>(item: &Bound<'py, PyAny>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    item.get_item(name)
}

fn routes_from_python(routes: &Bound<'_, PyAny>, max_connections: usize) -> PyResult<Vec<Route>> {
    // Static mounts and `FileResponse` bodies hold at most this many
    // distinct files open at once.
    static_files::limit_open_files(max_connections);
    let mut output = Vec::new();
    let mut seen = HashSet::new();
    let mut route_ids = HashSet::new();
    for item in routes.try_iter()? {
        let item = item?;
        let path: String = field(&item, "path")?.extract()?;
        let converters = match item.get_item("converters") {
            Ok(value) if !value.is_none() => {
                // `[name, converter]` pairs.
                let pairs: Vec<Vec<String>> = value.extract()?;
                pairs
                    .into_iter()
                    .map(|pair| match <[String; 2]>::try_from(pair) {
                        Ok([name, converter]) => router::Converter::parse(&converter)
                            .map(|converter| (name, converter))
                            .ok_or_else(|| {
                                PyValueError::new_err(format!(
                                    "unknown path converter: {converter}"
                                ))
                            }),
                        Err(_) => Err(PyValueError::new_err(
                            "path converters must be [name, converter] pairs",
                        )),
                    })
                    .collect::<PyResult<Vec<_>>>()?
            }
            _ => Vec::new(),
        };
        // A static-files mount, a mounted ASGI app (a Python route) and a
        // `{name:path}` parameter end in a catch-all segment; nothing else
        // may use one.
        let tail = converters
            .iter()
            .find(|(_, converter)| *converter == router::Converter::Path)
            .map(|(name, _)| format!("/{{*{name}}}"));
        let kind = field(&item, "kind")?.extract::<String>()?;
        let literal = if let Some(tail) = &tail {
            path.strip_suffix(tail.as_str()).ok_or_else(|| {
                PyValueError::new_err("a {name:path} parameter must be the last segment")
            })?
        } else if kind == "files" || kind == "python" {
            path.strip_suffix("/{*path}").unwrap_or(&path)
        } else {
            &path
        };
        if !path.starts_with('/') || literal.contains(['?', '#', '*']) {
            return Err(PyValueError::new_err(
                "route paths must start with / and cannot contain ?, # or *",
            ));
        }
        for (name, _) in &converters {
            if !path.contains(&format!("{{{name}}}")) && !path.contains(&format!("{{*{name}}}")) {
                return Err(PyValueError::new_err(format!(
                    "path converter for an undeclared parameter: {name}"
                )));
            }
        }
        let method: String = field(&item, "method")?.extract()?;
        let method = Method::from_bytes(method.as_bytes())
            .map_err(|_| PyValueError::new_err("invalid HTTP method"))?;
        if router::allowed(&method).is_empty() {
            return Err(PyValueError::new_err("unsupported HTTP method"));
        }
        let canonical = path
            .split('/')
            .map(|part| {
                if part.starts_with('{') && part.ends_with('}') {
                    "{}"
                } else {
                    part
                }
            })
            .collect::<Vec<_>>()
            .join("/");
        if !seen.insert((method.clone(), canonical)) {
            return Err(PyValueError::new_err(format!(
                "duplicate or ambiguous route: {method} {path}"
            )));
        }
        let status: u16 = field(&item, "status_code")?.extract()?;
        if !(200..=599).contains(&status) {
            return Err(PyValueError::new_err(
                "response status must be between 200 and 599",
            ));
        }
        let id: usize = field(&item, "id")?.extract()?;
        if !route_ids.insert(id) {
            return Err(PyValueError::new_err("route ids must be unique"));
        }
        let kind: String = field(&item, "kind")?.extract()?;
        if !["health", "python", "static", "websocket", "files"].contains(&kind.as_str()) {
            return Err(PyValueError::new_err("unsupported route kind"));
        }
        let timeout = match item.get_item("timeout") {
            Ok(value) if !value.is_none() => Some(duration(value.extract()?, "route timeout")?),
            _ => None,
        };
        let mut parameters = Vec::new();
        for parameter in field(&item, "parameters")?.try_iter()? {
            let parameter = parameter?;
            let source: String = field(&parameter, "source")?.extract()?;
            let kind: String = field(&parameter, "type")?.extract()?;
            let (Some(source), Some(kind)) = (Source::parse(&source), Kind::parse(&kind)) else {
                return Err(PyValueError::new_err(
                    "unsupported parameter source or type",
                ));
            };
            let valid = match source {
                Source::Path | Source::Query | Source::Header | Source::Cookie | Source::Form => {
                    matches!(kind, Kind::Str | Kind::Int | Kind::Float | Kind::Bool)
                }
                Source::Body => !matches!(kind, Kind::Upload | Kind::Bytes),
                Source::File => matches!(kind, Kind::Upload | Kind::Bytes),
            };
            if !valid {
                return Err(PyValueError::new_err(
                    "unsupported parameter source or type",
                ));
            }
            let alias: String = parameter
                .get_item("alias")
                .or_else(|_| parameter.get_item("name"))?
                .extract()?;
            // An alias that is not a valid header name never matches one.
            let header = (source == Source::Header)
                .then(|| HeaderName::from_bytes(alias.as_bytes()).ok())
                .flatten();
            parameters.push(Parameter {
                name: field(&parameter, "name")?.extract::<String>()?.into(),
                alias,
                header,
                source,
                kind,
                required: field(&parameter, "required")?.extract()?,
                default: parameter
                    .get_item("default")
                    .map_or(Ok(Value::Null), |v| python_to_json(&v, 0))?,
                many: parameter
                    .get_item("many")
                    .map_or(Ok(false), |v| v.extract())?,
                omit_absent: parameter
                    .get_item("omit_absent")
                    .map_or(Ok(false), |v| v.extract())?,
            });
        }
        let root_path = item
            .get_item("root_path")
            .map_or(Ok(String::new()), |v| v.extract())?;
        let (fields, files, part) = item
            .get_item("form_limits")
            .map_or(Ok((None, None, None)), |v| v.extract())?;
        output.push(Route {
            limits: forms::Limits {
                body: item
                    .get_item("max_body_size")
                    .map_or(Ok(None), |v| v.extract())?,
                fields,
                files,
                part,
            },
            id,
            path,
            root_path: root_path.clone(),
            method,
            health: kind == "health",
            static_body: if kind == "static" {
                let body: Vec<u8> = field(&item, "content")?
                    .cast::<PyBytes>()?
                    .as_bytes()
                    .to_vec();
                let content_type: String = field(&item, "content_type")?.extract()?;
                Some((
                    body.into(),
                    HeaderValue::from_str(&content_type).map_err(|_| {
                        PyValueError::new_err("invalid static response content type")
                    })?,
                ))
            } else {
                None
            },
            files: if kind == "files" {
                let directory: String = field(&item, "directory")?.extract()?;
                let html: bool = field(&item, "html")?.extract()?;
                let cache_control: Option<String> = field(&item, "cache_control")?.extract()?;
                Some(Arc::new(
                    static_files::StaticDir::new(
                        &directory,
                        html,
                        cache_control.as_deref(),
                        &root_path,
                    )
                    .map_err(PyValueError::new_err)?,
                ))
            } else {
                None
            },
            needs_request: item
                .get_item("needs_request")
                .map_or(Ok(false), |v| v.extract())?,
            websocket: kind == "websocket",
            redirect_slashes: kind == "python"
                && item
                    .get_item("redirect_slashes")
                    .map_or(Ok(true), |v| v.extract())?,
            needs_principal: item
                .get_item("needs_principal")
                .map_or(Ok(false), |v| v.extract())?,
            strict_content_type: item
                .get_item("strict_content_type")
                .map_or(Ok(true), |v| v.extract())?,
            status,
            timeout,
            plan: RoutePlan::default(),
            parameters,
            converters,
        });
        let route = output.last_mut().expect("just pushed");
        route.plan = RoutePlan::new(&route.parameters, route.needs_request);
    }
    Ok(output)
}

fn error(status: StatusCode, detail: &str) -> Response {
    (status, Json(json!({"detail": detail}))).into_response()
}

fn invalid(parameter: &Parameter, kind: &str, message: &str, _input: Value) -> Response {
    // Written by hand rather than with `json!`, whose map sorts keys: FastAPI
    // orders each error's members type, loc, msg.
    let quoted = |text: &str| Value::String(text.to_owned()).to_string();
    let body = format!(
        r#"{{"detail":[{{"type":{},"loc":[{},{}],"msg":{}}}]}}"#,
        quoted(kind),
        quoted(location(parameter)),
        quoted(&parameter.alias),
        quoted(message),
    );
    json_body(StatusCode::UNPROCESSABLE_ENTITY, body)
}

/// A response with a JSON body that is already encoded.
pub(crate) fn json_body(status: StatusCode, body: impl Into<axum::body::Body>) -> Response {
    (
        status,
        [(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        )],
        body.into(),
    )
        .into_response()
}

/// Form fields and files are reported under `body`, as FastAPI does.
fn location(parameter: &Parameter) -> &str {
    parameter.source.location()
}

fn scalar(parameter: &Parameter, value: &str) -> Result<Argument, Box<Response>> {
    let parsed = match parameter.kind {
        Kind::Str => Some(Argument::Json(Value::String(value.to_owned()))),
        Kind::Int => parse_integer(value),
        Kind::Float => value
            .parse::<f64>()
            .ok()
            .filter(|number| number.is_finite())
            .map(Argument::Float),
        Kind::Bool => {
            let is = |word: &str| value.eq_ignore_ascii_case(word);
            if ["true", "1", "yes", "on", "t", "y"].into_iter().any(is) {
                Some(Argument::Bool(true))
            } else if ["false", "0", "no", "off", "f", "n"].into_iter().any(is) {
                Some(Argument::Bool(false))
            } else {
                None
            }
        }
        _ => None,
    };
    parsed.ok_or_else(|| {
        Box::new(invalid(
            parameter,
            &format!("{}_parsing", parameter.kind.as_str()),
            &format!("Input should be a valid {}", parameter.kind.as_str()),
            Value::String(value.to_owned()),
        ))
    })
}

pub(crate) enum CancelTarget {
    Python(Py<PyAny>),
    /// A job on the native queue; cancelling it never takes the GIL.
    Native(Arc<bridge::Shared>, u64),
}

pub(crate) struct CancelOnDrop {
    pub(crate) target: CancelTarget,
    pub(crate) armed: bool,
}

impl CancelOnDrop {
    pub(crate) fn cancel(&mut self) {
        if !self.armed {
            return;
        }
        self.armed = false;
        match &self.target {
            CancelTarget::Python(future) => Python::attach(|py| {
                let _ = future.bind(py).call_method0("cancel");
            }),
            CancelTarget::Native(shared, id) => shared.cancel(*id),
        }
    }
}

impl Drop for CancelOnDrop {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        self.armed = false;
        match &self.target {
            CancelTarget::Python(future) => Python::attach(|py| {
                let bound = future.bind(py);
                if bound.hasattr("_disconnect").unwrap_or(false) {
                    let _ = bound.call_method0("_disconnect");
                } else {
                    let _ = bound.call_method0("cancel");
                }
            }),
            CancelTarget::Native(shared, id) => shared.disconnect(*id),
        }
    }
}

pub(crate) struct Admission {
    _request: OwnedSemaphorePermit,
    _input: budget::BytePermit,
    /// Disk budget of a spooled upload, released with the request.
    _spool: budget::BytePermit,
    /// The event loop's share of admitted requests, for picking a loop.
    _lane: bridge::LaneLoad,
}

#[derive(Debug)]
enum DispatchError {
    Invalid,
    Expired,
}

impl From<bridge::ArgumentsError> for DispatchError {
    fn from(_: bridge::ArgumentsError) -> Self {
        Self::Invalid
    }
}

impl From<PyErr> for DispatchError {
    fn from(_: PyErr) -> Self {
        Self::Invalid
    }
}

/// The absolute processing deadline of a request, carried on its response so
/// later native work such as buffered compression stays inside the budget.
#[derive(Clone, Copy, Debug)]
struct ProcessingDeadline(Instant);

#[cfg(test)]
fn finish_before_deadline(
    result: Result<Response, deadline::Elapsed>,
    deadline: Instant,
) -> Response {
    // The request is polled before its deadline. After reactor starvation,
    // an already-ready response must not become a successful late response.
    match result {
        Ok(response) if Instant::now() < deadline => response,
        _ => error(StatusCode::GATEWAY_TIMEOUT, "Request timed out"),
    }
}

pub(crate) fn capacity_response(detail: &str, close: bool) -> Response {
    let mut response = error(StatusCode::SERVICE_UNAVAILABLE, detail);
    response
        .headers_mut()
        .insert(header::RETRY_AFTER, HeaderValue::from_static("1"));
    if close {
        response
            .headers_mut()
            .insert(header::CONNECTION, HeaderValue::from_static("close"));
    }
    response
}

#[derive(Debug)]
enum ResponseError {
    Invalid,
    Full,
}

impl From<PyErr> for ResponseError {
    fn from(_: PyErr) -> Self {
        Self::Invalid
    }
}

fn response_headers(headers: &Bound<'_, PyAny>) -> PyResult<HeaderMap> {
    let mut output = HeaderMap::new();
    let mut bytes = 0usize;
    let entries: Vec<(String, String)> = if let Ok(dict) = headers.cast::<PyDict>() {
        if dict.len() > 64 {
            return Err(PyValueError::new_err(
                "response cannot contain more than 64 headers",
            ));
        }
        dict.iter()
            .map(|(key, value)| Ok((key.extract()?, value.extract()?)))
            .collect::<PyResult<_>>()?
    } else {
        if !headers.is_instance_of::<PyList>() && !headers.is_instance_of::<PyTuple>() {
            return Err(PyTypeError::new_err(
                "response headers must be a dict or list of pairs",
            ));
        }
        if headers.len()? > 64 {
            return Err(PyValueError::new_err(
                "response cannot contain more than 64 headers",
            ));
        }
        headers.extract()?
    };
    for (name, value) in entries {
        bytes = bytes.saturating_add(name.len()).saturating_add(value.len());
        if bytes > 16_384 {
            return Err(PyValueError::new_err("response headers exceed 16 KiB"));
        }
        let name = HeaderName::from_bytes(name.as_bytes())
            .map_err(|_| PyValueError::new_err("invalid response header name"))?;
        if matches!(
            name.as_str(),
            "connection"
                | "content-length"
                | "transfer-encoding"
                | "keep-alive"
                | "proxy-authenticate"
                | "proxy-authorization"
                | "te"
                | "trailer"
                | "upgrade"
        ) {
            return Err(PyValueError::new_err(
                "hop-by-hop and framing response headers are managed by the server",
            ));
        }
        let value = HeaderValue::from_str(&value)
            .map_err(|_| PyValueError::new_err("invalid response header value"))?;
        output.append(name, value);
    }
    Ok(output)
}

/// HEAD usually needs only the length. Retain a budgeted body only when
/// compression must inspect it to decide which representation GET would send.
#[derive(Clone, Copy)]
pub(crate) enum ResponseMode {
    Full,
    Head(Option<compression::Preview>),
}

impl ResponseMode {
    fn omit_body(self, headers: &HeaderMap, length: usize) -> bool {
        match self {
            Self::Full => false,
            Self::Head(preview) => {
                preview.is_none_or(|preview| !preview.needs_body(headers, length))
            }
        }
    }
}

fn decode_response(
    result: &Bound<'_, PyAny>,
    max_bytes: usize,
    budget: &budget::ByteBudget,
    mode: ResponseMode,
    admission: &mut Option<Admission>,
) -> Result<Response, ResponseError> {
    let result = result
        .cast::<PyTuple>()
        .map_err(|_| PyTypeError::new_err("invalid internal response envelope"))?;
    if result.len() != 2 && result.len() != 4 {
        return Err(PyValueError::new_err("invalid internal response envelope").into());
    }
    let status: u16 = result.get_item(0)?.extract()?;
    if !(200..=599).contains(&status) {
        return Err(PyValueError::new_err("invalid handler response status").into());
    }
    let mut headers = if result.len() == 4 {
        response_headers(&result.get_item(2)?)?
    } else {
        // Room for content-type plus the request id, security headers and
        // content-length added later, so none of them reallocates the map.
        HeaderMap::with_capacity(8)
    };
    let kind: String = if result.len() == 4 {
        result.get_item(3)?.extract()?
    } else {
        "json".to_owned()
    };
    if kind == "head" && matches!(mode, ResponseMode::Head(_)) {
        let length: Option<u64> = result.get_item(1)?.extract()?;
        let mut response = Response::new(empty_unknown_length());
        if matches!(status, 204 | 205 | 304) {
            headers.remove(header::CONTENT_TYPE);
        } else if let Some(length) = length {
            headers.insert(header::CONTENT_LENGTH, HeaderValue::from(length));
        }
        *response.status_mut() = StatusCode::from_u16(status).unwrap();
        *response.headers_mut() = headers;
        return Ok(response);
    }
    if kind == "stream" {
        // The Tokio request task starts (or, for HEAD, closes) the stream; the
        // admission travels with it until the Python iterator is finished.
        let handle = result.get_item(1)?;
        if let Some(length) = handle.getattr_opt(pyo3::intern!(handle.py(), "_asgi_length"))?
            && let Some(length) = length.extract::<Option<u64>>()?
        {
            // The ASGI iterator checks each chunk against the declared length.
            headers.insert(header::CONTENT_LENGTH, HeaderValue::from(length));
        }
        let handle = handle.unbind();
        let admission = admission
            .take()
            .ok_or_else(|| PyValueError::new_err("stream admission already released"))?;
        let mut response = Response::new(Body::empty());
        *response.status_mut() = StatusCode::from_u16(status).unwrap();
        *response.headers_mut() = headers;
        response
            .extensions_mut()
            .insert(streaming::StreamStart::new(handle, admission));
        return Ok(response);
    }
    if kind == "file" {
        let payload = result.get_item(1)?;
        let pending: static_files::PendingFile = payload
            .extract()
            .map_err(|_| PyTypeError::new_err("file responses must contain a _ResponseFile"))?;
        let mut response = Response::new(Body::empty());
        *response.status_mut() = StatusCode::from_u16(status).unwrap();
        *response.headers_mut() = headers;
        response.extensions_mut().insert(pending);
        return Ok(response);
    }
    if kind != "json" && kind != "bytes" && kind != "json_bytes" {
        return Err(PyValueError::new_err("unsupported internal response kind").into());
    }
    let body = if matches!(status, 204 | 205 | 304) {
        headers.remove(header::CONTENT_TYPE);
        Bytes::new()
    } else if kind == "bytes" || kind == "json_bytes" {
        let payload = result.get_item(1)?;
        let bytes = payload
            .cast::<PyBytes>()
            .map_err(|_| PyTypeError::new_err("raw responses must contain bytes"))?;
        if bytes.as_bytes().len() > max_bytes {
            return Err(PyValueError::new_err("response exceeds the configured size limit").into());
        }
        if kind == "json_bytes" {
            // Already encoded by _encode_plain_json from exact JSON values.
            headers
                .entry(header::CONTENT_TYPE)
                .or_insert(HeaderValue::from_static("application/json"));
        }
        if mode.omit_body(&headers, bytes.as_bytes().len()) {
            set_head_length(&mut headers, bytes.as_bytes().len());
            Bytes::new()
        } else {
            budget
                .own(PyBackedBytes::from(bytes.clone()))
                .map_err(|_| ResponseError::Full)?
        }
    } else {
        let body = encode_json_limited(&result.get_item(1)?, max_bytes)?;
        if body.len() > max_bytes {
            return Err(PyValueError::new_err("response exceeds the configured size limit").into());
        }
        headers
            .entry(header::CONTENT_TYPE)
            .or_insert(HeaderValue::from_static("application/json"));
        if mode.omit_body(&headers, body.len()) {
            set_head_length(&mut headers, body.len());
            Bytes::new()
        } else {
            budget.own(body).map_err(|_| ResponseError::Full)?
        }
    };
    let mut response = Response::new(Body::from(body));
    *response.status_mut() = StatusCode::from_u16(status).unwrap();
    *response.headers_mut() = headers;
    Ok(response)
}

/// A `HEAD` response carries no body, but its `Content-Length` must still be
/// the length the `GET` response would have had (RFC 9110, section 9.3.2).
/// The body is dropped before the writer sees it, so the length is set here
/// unless the handler already gave one.
pub(crate) fn set_head_length(headers: &mut HeaderMap, length: usize) {
    headers
        .entry(header::CONTENT_LENGTH)
        .or_insert_with(|| HeaderValue::from(length));
}

fn empty_unknown_length() -> Body {
    Body::new(http_body_util::StreamBody::new(
        http_body_util::BodyStream::new(Body::empty()),
    ))
}

/// What a `needs_request` route's Python `Request` is built from. Python
/// receives it as a `RequestHead` and converts each part on first use.
struct RequestMetadata {
    method: String,
    version: axum::http::Version,
    path: String,
    query_string: String,
    headers: HeaderMap,
    client: Option<std::net::IpAddr>,
    body: bytes::Bytes,
    request_id: Option<String>,
    path_params: HashMap<String, String>,
    cookies: HashMap<String, String>,
    secure: bool,
    client_certificate: Option<Arc<[u8]>>,
    /// The body went to a spool file, so it is not available as bytes.
    spooled: bool,
}

#[derive(Clone)]
struct RequestInfo {
    /// Header-safe ASCII; converted to text only for handlers that read it.
    request_id: Option<HeaderValue>,
    client: Option<std::net::IpAddr>,
    claims: Option<Arc<Value>>,
    /// The connection is TLS terminated by this server.
    secure: bool,
    /// The verified TLS client certificate (leaf, DER), when one was presented.
    client_certificate: Option<Arc<[u8]>>,
    /// The `traceparent` and `tracestate` handlers run under, when tracing.
    trace: Option<(String, Option<String>)>,
    /// When the request's head was received: the one clock reading that its
    /// deadline and its telemetry start from.
    received: std::time::Instant,
}

fn asgi_http_version(version: axum::http::Version) -> &'static str {
    match version {
        axum::http::Version::HTTP_10 => "1.0",
        axum::http::Version::HTTP_2 => "2",
        _ => "1.1",
    }
}

fn header_text(value: &HeaderValue) -> Cow<'_, str> {
    match value.to_str() {
        Ok(value) => Cow::Borrowed(value),
        Err(_) => Cow::Owned(
            value
                .as_bytes()
                .iter()
                .map(|value| char::from(*value))
                .collect(),
        ),
    }
}

#[allow(clippy::too_many_arguments)]
fn dispatch(
    state: &ServerState,
    route_id: usize,
    argument_values: &bridge::Arguments,
    uploads: Vec<forms::Upload>,
    admission: Admission,
    metadata: Option<Box<RequestMetadata>>,
    mode: ResponseMode,
    deadline: Instant,
) -> Result<(oneshot::Receiver<bridge::Reply>, CancelOnDrop), DispatchError> {
    Python::attach(|py| {
        // Construct arguments directly without an intermediate cloned JSON tree.
        let arguments =
            bridge::python_arguments(py, argument_values, None, None, uploads, metadata, None)?;
        if Instant::now() >= deadline {
            return Err(DispatchError::Expired);
        }
        let future = state.dispatch.bind(py).call1((route_id, arguments))?;
        let guard = CancelOnDrop {
            target: CancelTarget::Python(future.clone().unbind()),
            armed: true,
        };
        let (sender, receiver) = oneshot::channel();
        // The permit lives until the Python task actually completes, including cancellation
        // cleanup. The Python bridge deliberately does not mark a cancellation request done.
        let pending: Mutex<Option<bridge::Pending>> = Mutex::new(Some(bridge::Pending {
            sender,
            admission,
            mode,
            route_id,
            max_response_size: state.max_response_size,
            response_bytes: state.response_bytes.clone(),
        }));
        let callback = PyCFunction::new_closure(
            py,
            None,
            None,
            move |args: &Bound<'_, PyTuple>, _kwargs: Option<&Bound<'_, PyDict>>| -> PyResult<()> {
                if let Some(pending) = pending.lock().unwrap().take() {
                    pending.finish(
                        args.get_item(0)
                            .and_then(|future| future.call_method0("result")),
                    );
                }
                Ok(())
            },
        )?;
        future.call_method1("add_done_callback", (callback,))?;
        Ok((receiver, guard))
    })
}

/// Queue a request for the asyncio worker without taking the GIL.
#[allow(clippy::too_many_arguments)]
fn submit_native(
    state: &ServerState,
    shared: &Arc<bridge::Shared>,
    route_id: usize,
    arguments: bridge::Arguments,
    raw_body: Option<bytes::Bytes>,
    uploads: Vec<forms::Upload>,
    mut admission: Admission,
    metadata: Option<Box<RequestMetadata>>,
    mode: ResponseMode,
    deadline: Instant,
) -> Result<(oneshot::Receiver<bridge::Reply>, CancelOnDrop), DispatchError> {
    shared.enter(&mut admission);
    let (sender, receiver) = oneshot::channel();
    let pending = bridge::Pending {
        sender,
        admission,
        mode,
        route_id,
        max_response_size: state.max_response_size,
        response_bytes: state.response_bytes.clone(),
    };
    let id = shared
        .submit(
            route_id, arguments, raw_body, uploads, metadata, deadline, pending,
        )
        .map_err(|error| match error {
            bridge::SubmitError::Expired(pending) => {
                drop(pending);
                DispatchError::Expired
            }
            bridge::SubmitError::Closed(pending) => {
                // Closed queues reject before reading any clocks. Preserve
                // timeout precedence on this exceptional path only.
                let expired = Instant::now() >= deadline;
                drop(pending);
                if expired {
                    DispatchError::Expired
                } else {
                    DispatchError::Invalid
                }
            }
        })?;
    Ok((
        receiver,
        CancelOnDrop {
            target: CancelTarget::Native(shared.clone(), id),
            armed: true,
        },
    ))
}

/// Most times a request refused admission yields to the Rust loop on its
/// thread before it is answered 503 (see `admit_after_local_loop`). Each
/// yield lets the loop take its queued jobs at least once; a burst of a
/// thousand requests at a limit of 16 needed at most seven.
const LOCAL_LOOP_YIELDS: usize = 32;

/// A permit for a request that found none, if the Rust loop on this thread
/// frees one.
///
/// Connection tasks share their thread with that loop, and Tokio runs them in
/// turn, polling the loop only every `event_interval` (61) tasks. With many
/// ready connections the requests queued for the loop, which it has not
/// started yet, can hold every permit, and a request refused then would have
/// been admitted had the loop had its turn. So while the loop has such a
/// backlog the request yields (to the end of the run queue, after the loop
/// has been polled) and tries again. When the permits are held by requests
/// the loop has started, or no loop runs here, it is refused at once.
async fn admit_after_local_loop(state: &ServerState) -> Option<tokio::sync::OwnedSemaphorePermit> {
    for _ in 0..LOCAL_LOOP_YIELDS {
        if !state.native.hurry_local_backlog() {
            return None;
        }
        tokio::task::yield_now().await;
        if let Ok(permit) = state.capacity.clone().try_acquire_owned() {
            return Some(permit);
        }
    }
    None
}

/// A `max_in_flight` slot, or `None` for a request that is to be refused.
async fn admit(state: &ServerState) -> Option<tokio::sync::OwnedSemaphorePermit> {
    match state.capacity.clone().try_acquire_owned() {
        Ok(permit) => Some(permit),
        Err(_) => admit_after_local_loop(state).await,
    }
}

/// Reserve a slot while waiting for a briefly congested loop. The caller has
/// not started reading the body, and dropping this future returns the slot.
#[cold]
async fn admit_after_loop_recovery(
    state: &ServerState,
    deadline: Instant,
) -> Option<tokio::sync::OwnedSemaphorePermit> {
    let permit = state.capacity.clone().try_acquire_owned().ok()?;
    state
        .native
        .recover_before(deadline)
        .await
        .then_some(permit)
}

/// Serve a matched route. The request and its `info` stay with the caller
/// and are borrowed: passed by value they would be copied into this future
/// and again into the boxed one below, which made both larger than the
/// allocator's small sizes.
async fn handle(
    state: &ServerState,
    route: &Route,
    path: router::PathParams,
    info: &RequestInfo,
    request: &mut Request,
    preview: Option<compression::Preview>,
    mut direct: Option<&mut controls::DirectHeaders>,
) -> Response {
    let head = request.method() == Method::HEAD;
    let mode = if head {
        ResponseMode::Head(preview)
    } else {
        ResponseMode::Full
    };
    if route.health {
        return (
            StatusCode::from_u16(route.status).unwrap(),
            Json(json!({"ok": true})),
        )
            .into_response();
    }
    if let Some((body, content_type)) = &route.static_body {
        let mut response = Response::new(Body::empty());
        *response.status_mut() = StatusCode::from_u16(route.status).unwrap();
        response
            .headers_mut()
            .insert(header::CONTENT_TYPE, content_type.clone());
        if !matches!(route.status, 204 | 205 | 304) {
            if mode.omit_body(response.headers(), body.len()) {
                set_head_length(response.headers_mut(), body.len());
            } else {
                *response.body_mut() = match state.response_bytes.own(body.clone()) {
                    Ok(body) => Body::from(body),
                    Err(_) => return capacity_response("Response byte capacity is full", false),
                };
            }
        }
        return response;
    }
    if let Some(files) = &route.files {
        // A catch-all segment that is not percent-encoded UTF-8 names no file.
        // Only the bare mount prefix, which has no such segment, redirects.
        let Ok(mut path) = path else {
            return error(StatusCode::NOT_FOUND, "Not Found");
        };
        let relative = path.take("path");
        let Some(relative) = relative.or_else(|| {
            // The bare mount prefix (`/site`) has no catch-all segment.
            request.uri().path().ends_with('/').then(String::new)
        }) else {
            return static_files::redirect_to_directory(request.uri(), &route.root_path);
        };
        let mut response = Box::pin(
            files.serve(
                &relative,
                request.uri(),
                static_files::FileRequest::new(
                    request.headers(),
                    request.method(),
                    request.extensions().get::<budget::FileChunks>(),
                )
                .with_preview(preview),
            ),
        )
        .await;
        if response
            .extensions()
            .get::<static_files::FileProbe>()
            .is_some()
        {
            let deadline =
                Instant::from_std(info.received) + route.timeout.unwrap_or(state.request_timeout);
            response
                .extensions_mut()
                .insert(ProcessingDeadline(deadline));
        }
        return response;
    }
    if route.websocket {
        return Box::pin(handle_websocket(
            state,
            route,
            path,
            info.clone(),
            std::mem::take(request),
        ))
        .await;
    }
    let timeout = route.timeout.unwrap_or(state.request_timeout);
    let deadline = Instant::from_std(info.received) + timeout;
    let overloaded = state.native.overloaded();
    // Reserve a slot before reading any of the body. A request gives it up
    // while it waits for its body and takes one again when the body is in (see
    // `budget::buffer_body` and `uploads::spool`), so a client that declares a
    // body and does not send it holds none. On HTTP/2 it holds a place to
    // wait instead (`budget::BodyWaits`), or is refused.
    let permit = if overloaded {
        Box::pin(admit_after_loop_recovery(state, deadline)).await
    } else {
        admit(state).await
    };
    let Some(permit) = permit else {
        let detail = if overloaded {
            "Server event loop is overloaded"
        } else {
            "Server is at capacity"
        };
        return capacity_response(detail, true);
    };
    let mut body_complete = false;
    // Admission and byte budgets move into each blocking spool operation, so
    // a cancelled upload keeps them until the thread has finished.
    let mut held = uploads::Held {
        admission: Some(permit),
        ..uploads::Held::default()
    };
    let mut guard: Option<CancelOnDrop> = None;
    // Boxed: the request's own future is over a kilobyte, and the deadline
    // wrapper would otherwise be copied with it into this future.
    let result = state.deadlines.within(timeout, deadline, Box::pin(async {
        let path = match path {
            Ok(value) => value,
            Err(_) => return error(StatusCode::BAD_REQUEST, "Invalid path parameters"),
        };
        // Only the body is taken: the head is borrowed while the body is
        // buffered, so nothing is cloned for routes that only read their
        // declared inputs.
        let body = std::mem::take(request.body_mut());
        let raw_query = request.uri().query().unwrap_or("");
        // Decoded pairs borrow the target unless they needed decoding. A
        // repeated key keeps its last value, so lookups search from the end.
        // Decoding is lossy, as it was through serde_urlencoded.
        let query: Vec<(Cow<'_, str>, Cow<'_, str>)> =
            form_urlencoded::parse(raw_query.as_bytes()).collect();
        let headers = request.headers();
        let secure = info.secure;
        let client_certificate = info.client_certificate.clone();
        let request_info = Some(info);
        let cookies = if route.plan.reads_cookies {
            cookies::parse(headers)
        } else {
            HashMap::new()
        };
        let content_type = headers
            .get(header::CONTENT_TYPE)
            .map(|value| value.to_str().unwrap_or(""));
        // A file route spools a multipart body to disk unless it declares a
        // length that fits the in-memory limit.
        // The media type is parsed at most once; plain `application/json`,
        // by far the commonest, is recognised without parsing.
        let plain_json =
            content_type.is_some_and(|value| value.eq_ignore_ascii_case("application/json"));
        let media_type = match content_type {
            Some(value) if !plain_json => value.parse::<mime::Mime>().ok(),
            _ => None,
        };
        let form_kind = media_type.as_ref().and_then(forms::form_kind_of);
        let declared_length = || {
            headers
                .get(header::CONTENT_LENGTH)
                .and_then(|value| value.to_str().ok())
                .and_then(|value| value.parse::<usize>().ok())
        };
        let body_limit = route.limits.body_limit(state.max_body_size);
        let spool_boundary = match (&state.uploads, &form_kind) {
            (Some(_), Some(forms::FormKind::Multipart(boundary)))
                if route.plan.has_files
                    && declared_length().is_none_or(|length| length > state.max_body_size) =>
            {
                Some(boundary.clone())
            }
            _ => None,
        };
        // A declared length over the limit is refused before any of the body
        // is read, so a client that asked first (`Expect: 100-continue`) is
        // not invited to send what would be rejected. Only a request that
        // frames a body can declare one; the others skip the header lookup.
        // A spooled upload is held to `max_upload_size` the same way, before
        // a spool slot or any disk is taken.
        let refused = match (&spool_boundary, &state.uploads) {
            (Some(_), Some(settings)) => declared_length()
                .is_some_and(|length| length as u64 > route.limits.upload_limit(settings.max_upload_size))
                .then_some("Request body exceeds the configured upload limit"),
            _ => (!http_body::Body::is_end_stream(&body)
                && declared_length().is_some_and(|length| length > body_limit))
            .then_some("Request body exceeds the configured limit"),
        };
        if let Some(detail) = refused {
            let mut response = error(StatusCode::PAYLOAD_TOO_LARGE, detail);
            response
                .headers_mut()
                .insert(header::CONNECTION, HeaderValue::from_static("close"));
            return response;
        }
        let mut spool_file: Option<Arc<uploads::SpoolFile>> = None;
        let mut form_pairs = Vec::new();
        let mut spooled_files = Vec::new();
        let read = match (&spool_boundary, &state.uploads) {
            (Some(boundary), Some(settings)) => {
                match Box::pin(uploads::spool(
                    body,
                    boundary,
                    settings,
                    route.limits,
                    body_limit,
                    &state.request_bytes,
                    &mut held,
                ))
                .await
                {
                    Ok(spooled) => {
                        spool_file = spooled.file;
                        form_pairs = spooled.fields;
                        spooled_files = spooled.files;
                        Ok((bytes::Bytes::new(), budget::BytePermit::default()))
                    }
                    Err(uploads::Error::Full) => {
                        // Capacity may be held by readers Python has let go
                        // of and not yet collected.
                        uploads::reclaim_dropped_readers();
                        return capacity_response("Upload capacity is full", true);
                    }
                    Err(spool_error) => {
                        let (status, detail) = match spool_error {
                            uploads::Error::TooLarge => (
                                StatusCode::PAYLOAD_TOO_LARGE,
                                "Request body exceeds the configured upload limit",
                            ),
                            uploads::Error::FieldsTooLarge => (
                                StatusCode::PAYLOAD_TOO_LARGE,
                                "Form fields exceed the configured body limit",
                            ),
                            uploads::Error::Malformed(detail) => (StatusCode::BAD_REQUEST, detail),
                            uploads::Error::Io => {
                                diagnostic!("bessemer: could not write an upload spool file");
                                (
                                    StatusCode::INTERNAL_SERVER_ERROR,
                                    "Could not store the upload",
                                )
                            }
                            _ => (StatusCode::BAD_REQUEST, "Invalid request body"),
                        };
                        let mut response = error(status, detail);
                        response
                            .headers_mut()
                            .insert(header::CONNECTION, HeaderValue::from_static("close"));
                        return response;
                    }
                }
            }
            _ => {
                budget::buffer_body(
                    body,
                    body_limit,
                    &state.request_bytes,
                    &state.body_waits,
                    request.extensions(),
                    &mut held.admission,
                )
                .await
            }
        };
        let (body, input_permit) = match read {
            Ok(value) => value,
            Err(budget::ReadError::Full) => {
                return capacity_response("Request byte capacity is full", true);
            }
            // Refused as admission refuses. Only an HTTP/2 stream is: only
            // it is answered (and reset, its body unread), not the connection.
            Err(budget::ReadError::Waiting) => {
                return capacity_response("Server is at capacity", true);
            }
            Err(read_error) => {
                let mut response = match read_error {
                    budget::ReadError::TooLarge => error(
                        StatusCode::PAYLOAD_TOO_LARGE,
                        "Request body exceeds the configured limit",
                    ),
                    _ => error(StatusCode::BAD_REQUEST, "Invalid request body"),
                };
                response
                    .headers_mut()
                    .insert(header::CONNECTION, HeaderValue::from_static("close"));
                return response;
            }
        };
        body_complete = true;
        if held.admission.is_none() {
            // The body had to be waited for, without a slot. Its bytes stay
            // charged to the request byte budget either way.
            match admit(state).await {
                Some(permit) => held.admission = Some(permit),
                None => return capacity_response("Server is at capacity", true),
            }
        }
        let mut body = body;
        let needs_form = route.plan.reads_form;
        let mut form_files: HashMap<String, Vec<forms::Part>> = HashMap::new();
        let mut shared_body: Option<bytes::Bytes> = None;
        // A spooled body was parsed as it arrived.
        for part in spooled_files {
            if part.filename.as_deref() == Some("") && part.data.is_empty() {
                continue;
            }
            form_files.entry(part.name.clone()).or_default().push(part);
        }
        if needs_form && !body.is_empty() {
            let parsed = match &form_kind {
                Some(forms::FormKind::UrlEncoded) => {
                    route.limits.urlencoded(&body).map(|fields| (fields, Vec::new()))
                }
                Some(forms::FormKind::Multipart(boundary)) => {
                    forms::parse_multipart(&body, boundary).and_then(|parts| {
                        let mut fields = Vec::new();
                        let mut files = Vec::new();
                        for part in parts {
                            if part.filename.is_some() {
                                route.limits.counts(fields.len(),files.len()+1)?;
                                files.push(part);
                            } else {
                                route.limits.counts(fields.len()+1,files.len())?;
                                route.limits.field_size(part.data.len())?;
                                let value = std::str::from_utf8(&body[part.data.clone()])
                                    .map_err(|_| "Form fields must be UTF-8")?;
                                fields.push((part.name, value.to_owned()));
                            }
                        }
                        Ok((fields, files))
                    })
                }
                None => {
                    return error(
                        StatusCode::UNSUPPORTED_MEDIA_TYPE,
                        "Expected an application/x-www-form-urlencoded or multipart/form-data body",
                    );
                }
            };
            let (fields, files) = match parsed {
                Ok(value) => value,
                Err(detail) => return error(StatusCode::BAD_REQUEST, detail),
            };
            form_pairs = fields;
            for part in files {
                // A browser submits an empty, unnamed part for "no file chosen".
                if part.filename.as_deref() == Some("") && part.data.is_empty() {
                    continue;
                }
                form_files.entry(part.name.clone()).or_default().push(part);
            }
            if !form_files.is_empty() {
                // Uploads borrow the body without copying it.
                shared_body = Some(std::mem::take(&mut body));
            }
        }
        // Group only after parsing and checking limits on every part. A
        // sequence consumes all occurrences, a scalar consumes the last.
        let mut form_fields: HashMap<String, Vec<Value>> = HashMap::new();
        for (name, value) in form_pairs {
            form_fields.entry(name).or_default().push(Value::String(value));
        }
        let body_count = route.plan.body_count;
        let needs_body = body_count > 0;
        let lane = state.native.choose();
        // A single body bound to a model with a native plan travels to the
        // loop as bytes and is parsed straight into the model there. Here it
        // is only checked, so invalid JSON is still refused before any other
        // parameter, with the same 422.
        let raw_body = body_count == 1
            && !route.needs_request
            && !body.is_empty()
            && lane.is_some_and(|lane| lane.has_body_plan(route.id));
        // The raw path sends its single body separately from the bound values.
        let argument_capacity = route.parameters.len() - usize::from(raw_body);
        // With nothing else to bind, nothing can be refused before the body
        // is parsed, so the loop's single parse can also report invalid JSON.
        let single_pass = raw_body && argument_capacity == 0;
        let mut body_value = if needs_body && !body.is_empty() {
            // A body is read as JSON only when the request says it is. One
            // sent with no Content-Type is refused too unless the application
            // opted out: a browser can post such a body to another site
            // without a CORS preflight.
            let declared_json = match content_type {
                None => !route.strict_content_type,
                Some(_) => {
                    plain_json
                        || media_type.as_ref().is_some_and(|value| {
                            value.type_() == mime::APPLICATION
                                && (value.subtype() == mime::JSON
                                    || value.suffix() == Some(mime::JSON))
                                && value.get_param(mime::CHARSET).is_none_or(|charset| {
                                    charset.as_str().eq_ignore_ascii_case("utf-8")
                                        || charset.as_str().eq_ignore_ascii_case("utf8")
                                })
                        })
                }
            };
            if !declared_json {
                return error(
                    StatusCode::UNSUPPORTED_MEDIA_TYPE,
                    "Expected an application/json body",
                );
            }
            let parsed = if raw_body && single_pass {
                // Parsed once on the loop, which answers invalid JSON itself.
                Ok(None)
            } else if raw_body {
                bessemer_codec::validate_json(&body).map(|()| None)
            } else {
                bessemer_codec::parse_value(&body).map(Some)
            };
            match parsed {
                Ok(value) => value,
                Err(_) => return bridge::invalid_json_response(),
            }
        } else {
            None
        };
        let mut arguments = bridge::Arguments::with_capacity(argument_capacity);
        let mut body_bindings = body_count;
        let mut uploads = Vec::new();
        // Spooled parts bound to `bytes` are read into memory, so they share
        // the field values' body limit and request byte budget.
        let mut spooled_bytes = 0usize;
        for parameter in &route.parameters {
            if parameter.source == Source::File {
                // Read without consuming: a dependency and its handler may
                // both bind the same file field.
                let parts = form_files
                    .get(&parameter.alias)
                    .cloned()
                    .unwrap_or_default();
                if parts.is_empty() {
                    if parameter.required {
                        return invalid(parameter, "missing", "Field required", Value::Null);
                    }
                    arguments.insert(parameter.name.clone(), parameter.default.clone());
                    continue;
                }
                if !parameter.many && parts.len() > 1 {
                    return invalid(
                        parameter,
                        "too_many_files",
                        "Expected a single file; declare a list to accept several",
                        Value::Null,
                    );
                }
                for part in parts {
                    if spool_boundary.is_some() && parameter.kind == Kind::Bytes {
                        spooled_bytes = spooled_bytes.saturating_add(part.data.len());
                        if spooled_bytes > state.max_body_size {
                            return error(
                                StatusCode::PAYLOAD_TOO_LARGE,
                                "A bytes file parameter exceeds the configured body limit; \
                                 use UploadFile for large files",
                            );
                        }
                        if held
                            .memory
                            .extend(&state.request_bytes, part.data.len())
                            .is_err()
                        {
                            return capacity_response("Request byte capacity is full", true);
                        }
                    }
                    let data = match (&spool_file, &shared_body) {
                        (Some(file), _) => forms::UploadData::Spooled {
                            file: file.clone(),
                            range: part.data,
                        },
                        (None, Some(body)) => forms::UploadData::Memory(body.slice(part.data)),
                        // A spooled body whose file parts were all empty.
                        (None, None) => forms::UploadData::Memory(bytes::Bytes::new()),
                    };
                    uploads.push(forms::Upload {
                        key: parameter.name.to_string(),
                        many: parameter.many,
                        raw: parameter.kind == Kind::Bytes,
                        filename: part.filename.unwrap_or_default(),
                        content_type: part.content_type,
                        headers: part.headers,
                        data,
                    });
                }
                continue;
            }
            if raw_body && parameter.source == Source::Body {
                continue;
            }
            let value = if parameter.source == Source::Body {
                body_bindings -= 1;
                if body_bindings == 0 {
                    body_value.take()
                } else {
                    body_value.clone()
                }
                .map(Argument::Json)
            } else if parameter.source == Source::Form && parameter.many {
                if form_files.contains_key(&parameter.alias) {
                    return invalid(parameter, "string_type", "Expected text", Value::Null);
                }
                form_fields
                    .get(&parameter.alias)
                    .map(|values| Argument::Json(Value::Array(values.clone())))
            } else {
                let header_value = match (&parameter.header, parameter.source) {
                    (Some(name), Source::Header) => headers.get(name).map(header_text),
                    _ => None,
                };
                let input = if parameter.source == Source::Path {
                    path.get(&parameter.alias)
                } else if parameter.source == Source::Header {
                    if parameter
                        .header
                        .as_ref()
                        .is_some_and(|name| headers.get_all(name).iter().nth(1).is_some())
                    {
                        return invalid(
                            parameter,
                            "multiple_header_values",
                            "A scalar header parameter must have exactly one value",
                            Value::Null,
                        );
                    }
                    header_value.as_deref()
                } else if parameter.source == Source::Cookie {
                    cookies.get(&parameter.alias).map(String::as_str)
                } else if parameter.source == Source::Form {
                    form_fields
                        .get(&parameter.alias)
                        .and_then(|values| values.last())
                        .and_then(Value::as_str)
                        .filter(|value| !value.is_empty())
                } else {
                    query
                        .iter()
                        .rev()
                        .find(|(key, _)| *key == parameter.alias)
                        .map(|(_, value)| &**value)
                };
                match input {
                    Some(value) => match scalar(parameter, value) {
                        Ok(v) => Some(v),
                        Err(response) => return *response,
                    },
                    None => None,
                }
            };
            match value {
                Some(value) => {
                    arguments.insert(parameter.name.clone(), value);
                }
                None if parameter.required => {
                    return invalid(parameter, "missing", "Field required", Value::Null);
                }
                None if parameter.omit_absent => {}
                None => {
                    arguments.insert(parameter.name.clone(), parameter.default.clone());
                }
            }
        }
        if uploads
            .iter()
            .any(|upload| upload.raw && matches!(upload.data, forms::UploadData::Spooled { .. }))
        {
            match Box::pin(uploads::materialize(
                std::mem::take(&mut uploads),
                &mut held,
            ))
            .await
            {
                Ok(read) => uploads = read,
                Err(_) => {
                    diagnostic!("bessemer: could not read an upload spool file");
                    return error(
                        StatusCode::INTERNAL_SERVER_ERROR,
                        "Could not read the upload",
                    );
                }
            }
        }
        if let Some((parent, state)) = request_info.as_ref().and_then(|info| info.trace.clone()) {
            // The worker attaches it as the OpenTelemetry context and removes it.
            arguments.insert(
                "__bessemer_trace__".into(),
                json!({"traceparent": parent, "tracestate": state}),
            );
        }
        if route.needs_principal {
            // Verified natively by the JWT control; absent on excluded paths.
            // Shared, not copied: Python builds its own objects from them.
            let claims = request_info.as_ref().and_then(|info| info.claims.clone());
            match claims {
                Some(claims) => {
                    arguments.insert("__bessemer_principal__".into(), Argument::Shared(claims))
                }
                None => arguments.insert("__bessemer_principal__".into(), Value::Null),
            }
        }
        // `needs_request` routes never take the raw path, so they keep the body.
        let raw_body = raw_body.then(|| std::mem::take(&mut body));
        // Boxed: few routes take the request, and inline its 360 bytes were
        // copied with every job on its way to the loop.
        let metadata = if route.needs_request {
            Some(Box::new(RequestMetadata {
                method: request.method().to_string(),
                version: request.version(),
                path: request.uri().path().to_owned(),
                query_string: raw_query.to_owned(),
                headers: headers.clone(),
                client: request_info.as_ref().and_then(|info| info.client),
                request_id: request_info
                    .and_then(|info| info.request_id.as_ref())
                    .and_then(|value| value.to_str().ok().map(str::to_owned)),
                body: match &shared_body {
                    Some(shared) => shared.clone(),
                    None => body,
                },
                path_params: path.into_map(),
                cookies,
                secure,
                client_certificate,
                spooled: spool_boundary.is_some(),
            }))
        } else {
            drop(body);
            None
        };
        held.memory.absorb(input_permit);
        let admission = Admission {
            _request: held
                .admission
                .take()
                .expect("blocking spool operations return the admission permit"),
            _input: std::mem::take(&mut held.memory),
            _spool: std::mem::take(&mut held.disk),
            _lane: bridge::LaneLoad::default(),
        };
        let dispatched = match lane {
            Some(shared) => submit_native(
                state, shared, route.id, arguments, raw_body, uploads, admission, metadata, mode,
                deadline,
            ),
            None => {
                let result = dispatch(
                    state, route.id, &arguments, uploads, admission, metadata, mode, deadline,
                );
                drop(arguments);
                result
            }
        };
        let (receiver, cancel_guard) = match dispatched {
            Ok(value) => value,
            Err(DispatchError::Expired) => {
                return error(StatusCode::GATEWAY_TIMEOUT, "Request timed out");
            }
            Err(DispatchError::Invalid) => {
                return error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error");
            }
        };
        let guard = guard.insert(cancel_guard);
        drop(body_value);
        // No clock reading here: `dispatch` and `submit_native` checked the
        // deadline just before submitting. A submit that overran it is still
        // answered 504, by the deadline queue or the deadline check after the reply,
        // and the guard cancels the work when this future is dropped.
        let reply = receiver.await;
        guard.armed = false;
        let mut response = match reply {
            Ok(bridge::Reply::Full(response)) => response,
            Ok(bridge::Reply::Json(json)) => match direct.as_deref_mut() {
                // The HTTP/1 writer sends it from here; the response only
                // carries the status for the controls that follow.
                Some(direct) => {
                    let mut response = Response::new(Body::empty());
                    *response.status_mut() = json.status;
                    direct.fast = Some(json);
                    response
                }
                None => json.into_response(),
            },
            Err(_) => error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error"),
        };
        if !response.extensions().is_empty() {
            if let Some(start) = response.extensions_mut().remove::<streaming::StreamStart>()
                && let Some(stream) = start.take()
                && !matches!(response.status().as_u16(), 204 | 205 | 304)
            {
                *response.body_mut() = if head {
                    // Closed unread: a HEAD states no length the GET has not.
                    drop(stream);
                    empty_unknown_length()
                } else {
                    // Each chunk must arrive within the route timeout of the previous one.
                    Body::new(streaming::start(
                        stream,
                        state.response_bytes.clone(),
                        state.stream_spill_bytes.clone(),
                        timeout,
                    ))
                };
            }
            if let Some(pending) = response
                .extensions_mut()
                .remove::<static_files::PendingFile>()
                && let Some((file, metadata)) = pending.take()
            {
                response = Box::pin(static_files::serve_response_file(
                    file,
                    metadata,
                    response,
                    static_files::FileRequest::new(
                        headers,
                        request.method(),
                        request.extensions().get::<budget::FileChunks>(),
                    )
                    .with_preview(preview),
                ))
                .await;
            }
        }
        response
    }))
    .await;
    let mut response = match result {
        Ok(response) if Instant::now() < deadline => response,
        _ => {
            if let Some(mut cancel_guard) = guard.take() {
                cancel_guard.cancel();
            }
            if let Some(direct) = direct {
                direct.fast = None;
            }
            error(StatusCode::GATEWAY_TIMEOUT, "Request timed out")
        }
    };
    // Only buffered compression and file previews read the deadline; inserting it otherwise
    // would build an extensions map for every response.
    if preview.is_some() {
        response
            .extensions_mut()
            .insert(ProcessingDeadline(deadline));
    }
    if !body_complete && response.status() == StatusCode::GATEWAY_TIMEOUT {
        response
            .headers_mut()
            .insert(header::CONNECTION, HeaderValue::from_static("close"));
    }
    // The router drops HEAD bodies after compression and length selection.
    response
}

/// WebSocket sessions are bounded by the connection limit rather than request
/// capacity; the handler reads its inputs from the WebSocket's request view.
async fn handle_websocket(
    state: &ServerState,
    route: &Route,
    path: router::PathParams,
    info: RequestInfo,
    mut request: Request,
) -> Response {
    let Ok(path_params) = path else {
        return error(StatusCode::BAD_REQUEST, "Invalid path parameters");
    };
    // An HTTP/1.1 session already holds a connection, but one HTTP/2
    // connection carries up to 100: the worker admits `max_connections`
    // sessions in all. The permit joins the connection context, which the
    // session keeps until its handler and the handler's cleanup are done.
    let Ok(session) = state.websocket_sessions.clone().try_acquire_owned() else {
        return error(
            StatusCode::SERVICE_UNAVAILABLE,
            "Too many WebSocket sessions",
        );
    };
    if let Some(context) = request
        .extensions_mut()
        .get_mut::<websocket::ConnectionContext>()
    {
        let stream = context._stream.take();
        context._stream = Some(Arc::new((stream, session)));
    }
    let headers = request.headers();
    let secure = info.secure;
    let info = Some(info);
    let header_pairs: Vec<(String, String)> = headers
        .iter()
        .map(|(name, value)| (name.to_string(), header_text(value).into_owned()))
        .collect();
    let cookies = cookies::parse(headers);
    let request_path = request.uri().path().to_owned();
    let query_string = request.uri().query().unwrap_or("").to_owned();
    let http_version = asgi_http_version(request.version());
    let timeout = route.timeout.unwrap_or(state.request_timeout);
    let metadata = move |py: Python<'_>| -> PyResult<Py<PyDict>> {
        let data = PyDict::new(py);
        data.set_item("method", "GET")?;
        data.set_item("http_version", http_version)?;
        data.set_item("path", request_path)?;
        data.set_item("query_string", query_string)?;
        data.set_item("headers", header_pairs)?;
        data.set_item(
            "client",
            info.as_ref()
                .and_then(|info| info.client.map(|ip| ip.to_string())),
        )?;
        data.set_item("scheme", if secure { "wss" } else { "ws" })?;
        if let Some(certificate) = info
            .as_ref()
            .and_then(|info| info.client_certificate.as_deref())
        {
            data.set_item("client_certificate", PyBytes::new(py, certificate))?;
        }
        data.set_item(
            "request_id",
            info.as_ref()
                .and_then(|info| info.request_id.as_ref())
                .and_then(|value| value.to_str().ok().map(str::to_owned)),
        )?;
        data.set_item("path_params", path_params.into_map())?;
        data.set_item("cookies", cookies)?;
        if let Some(claims) = info.as_ref().and_then(|info| info.claims.as_deref()) {
            data.set_item("claims", conversion::json_to_python(py, claims)?)?;
        }
        Ok(data.unbind())
    };
    websocket::handle(
        state,
        route.id,
        request,
        metadata,
        timeout,
        state.max_body_size,
        state.websocket_compression,
    )
    .await
}

/// The spool settings for `File()` uploads streamed to disk, or None when
/// `max_upload_size` is 0 and uploads are off.
fn upload_settings(
    max_upload_size: u64,
    max_upload_bytes_in_flight: u64,
    upload_dir: Option<String>,
    max_body_size: usize,
    max_in_flight: usize,
) -> PyResult<Option<uploads::Settings>> {
    Ok(if max_upload_size == 0 {
        if upload_dir.is_some() {
            return Err(PyValueError::new_err("upload_dir needs max_upload_size"));
        }
        None
    } else {
        // 64 GiB per body, 1 TiB of spool files across the server.
        if max_upload_size > 68_719_476_736 || (max_upload_size as usize) < max_body_size {
            return Err(PyValueError::new_err(
                "max_upload_size must be 0 or between max_body_size and 68719476736",
            ));
        }
        if !(max_upload_size..=1_099_511_627_776).contains(&max_upload_bytes_in_flight) {
            return Err(PyValueError::new_err(
                "max_upload_bytes_in_flight must be between max_upload_size and 1099511627776",
            ));
        }
        let directory = match upload_dir {
            Some(path) => std::path::PathBuf::from(path),
            None => std::env::temp_dir(),
        };
        if !directory.is_dir() {
            return Err(PyValueError::new_err(format!(
                "upload_dir {} is not a directory",
                directory.display()
            )));
        }
        Some(uploads::Settings {
            max_upload_size,
            directory,
            budget: budget::ByteBudget::new(max_upload_bytes_in_flight as usize),
            slots: Arc::new(Semaphore::new(max_in_flight)),
        })
    })
}

/// The server's TLS configuration, or None to serve plaintext.
#[allow(clippy::too_many_arguments)]
fn tls_settings(
    tls_cert: Option<String>,
    tls_key: Option<String>,
    tls_min: &str,
    http2: bool,
    tls_client_ca: Option<String>,
    tls_client_crl: Option<String>,
    tls_ocsp_response: Option<String>,
    tls_client_auth: &str,
    tls_reload_interval: f64,
) -> PyResult<Option<Arc<tls::Reloadable>>> {
    if !tls_reload_interval.is_finite() || !(0.0..=86_400.0).contains(&tls_reload_interval) {
        return Err(PyValueError::new_err(
            "tls_reload_interval must be between 0 and 86400 seconds",
        ));
    }
    let client_required = match tls_client_auth {
        "required" => true,
        "optional" => false,
        _ => {
            return Err(PyValueError::new_err(
                "tls_client_auth must be 'required' or 'optional'",
            ));
        }
    };
    if tls_client_crl.is_some() && tls_client_ca.is_none() {
        return Err(PyValueError::new_err("tls_client_crl needs tls_client_ca"));
    }
    Ok(match (tls_cert, tls_key) {
        (None, None) => {
            if tls_client_ca.is_some() || tls_ocsp_response.is_some() {
                return Err(PyValueError::new_err(
                    "tls_client_ca and tls_ocsp_response need tls_cert and tls_key",
                ));
            }
            None
        }
        (Some(cert), Some(key)) => Some(
            tls::Reloadable::new(tls::Settings {
                cert,
                key,
                minimum: tls_min.to_owned(),
                http2,
                client_ca: tls_client_ca,
                client_crl: tls_client_crl,
                ocsp: tls_ocsp_response,
                client_required,
                reload_interval: Duration::from_secs_f64(tls_reload_interval),
            })
            .map_err(PyValueError::new_err)?,
        ),
        _ => {
            return Err(PyValueError::new_err(
                "tls_cert and tls_key must be given together",
            ));
        }
    })
}

/// The native request queues `serve` feeds, and the callable that paths
/// holding a Python future (WebSocket sessions) submit through. `dispatch`
/// is one native Bridge, a list of them (one per event loop), or a plain
/// callable with no queues.
fn native_lanes(py: Python<'_>, dispatch: Py<PyAny>) -> PyResult<(bridge::Lanes, Py<PyAny>)> {
    // A worker running several event loops passes one Bridge per loop.
    let bridges: Option<Vec<Bound<'_, bridge::Bridge>>> = match dispatch
        .bind(py)
        .cast::<pyo3::types::PyList>()
    {
        Ok(list) => Some(
            list.iter()
                .map(|item| item.cast_into::<bridge::Bridge>().map_err(PyErr::from))
                .collect::<PyResult<_>>()
                .map_err(|_| PyTypeError::new_err("dispatch lists may hold only native Bridges"))?,
        ),
        Err(_) => match dispatch.bind(py).cast::<bridge::Bridge>() {
            Ok(bridge) => Some(vec![bridge.clone()]),
            Err(_) if dispatch.bind(py).is_callable() => None,
            Err(_) => {
                return Err(PyTypeError::new_err(
                    "dispatch must be callable, a native Bridge or a list of Bridges",
                ));
            }
        },
    };
    if bridges.as_ref().is_some_and(Vec::is_empty) {
        return Err(PyValueError::new_err("dispatch needs at least one Bridge"));
    }
    Ok(match bridges {
        // Requests use the queues. Paths that hold a Python future (WebSocket
        // sessions) use the first bridge's submit, which runs on the loop that
        // owns the application lifespan.
        Some(bridges) => {
            let submit = match &bridges[0].get().submit {
                Some(submit) => submit.clone_ref(py),
                None => dispatch.clone_ref(py),
            };
            let lanes = bridges
                .iter()
                .map(|bridge| bridge.get().shared.clone())
                .collect();
            (bridge::Lanes::new(lanes), submit)
        }
        None => (bridge::Lanes::new(Vec::new()), dispatch),
    })
}

#[pyfunction]
#[pyo3(signature = (routes, dispatch, host, port, *, max_body_size=1_048_576, max_in_flight=None, request_timeout=30.0, graceful_timeout=30.0, max_response_size=4_194_304, max_request_bytes_in_flight=33_554_432, max_response_bytes_in_flight=33_554_432, max_connections=1024, header_timeout=10.0, max_headers=64, max_header_size=32768, max_request_target_size=8192, min_send_rate=240, listener_fd=None, ready_fd=None, max_requests=0, controls=None, shutdown_fd=None, tls_cert=None, tls_key=None, tls_min="1.3", http="auto", tls_client_ca=None, tls_client_crl=None, tls_ocsp_response=None, tls_client_auth="required", tls_reload_interval=60.0, websocket_compression="none", max_upload_size=0, max_upload_bytes_in_flight=4_294_967_296, upload_dir=None, event_loop=None, io_backend="epoll", own_listener=false, accept_balance=None))]
#[allow(clippy::too_many_arguments)]
fn serve(
    py: Python<'_>,
    routes: &Bound<'_, PyAny>,
    dispatch: Py<PyAny>,
    host: String,
    port: u16,
    max_body_size: usize,
    max_in_flight: Option<Bound<'_, PyAny>>,
    request_timeout: f64,
    graceful_timeout: f64,
    max_response_size: usize,
    max_request_bytes_in_flight: usize,
    max_response_bytes_in_flight: usize,
    max_connections: usize,
    header_timeout: f64,
    max_headers: usize,
    max_header_size: usize,
    max_request_target_size: usize,
    min_send_rate: u64,
    listener_fd: Option<i64>,
    ready_fd: Option<i64>,
    max_requests: u64,
    controls: Option<Bound<'_, PyAny>>,
    shutdown_fd: Option<i64>,
    tls_cert: Option<String>,
    tls_key: Option<String>,
    tls_min: &str,
    http: &str,
    tls_client_ca: Option<String>,
    tls_client_crl: Option<String>,
    tls_ocsp_response: Option<String>,
    tls_client_auth: &str,
    tls_reload_interval: f64,
    websocket_compression: &str,
    max_upload_size: u64,
    max_upload_bytes_in_flight: u64,
    upload_dir: Option<String>,
    event_loop: Option<Bound<'_, PyAny>>,
    io_backend: &str,
    own_listener: bool,
    accept_balance: Option<(i64, usize)>,
) -> PyResult<()> {
    #[cfg(target_os = "linux")]
    let balance = accept_balance
        .map(|(fd, slot)| {
            if listener_fd.is_none() || !own_listener || ready_fd.is_none() {
                return Err(PyValueError::new_err(
                    "connection balancing needs a supervised listener",
                ));
            }
            accept_balance::Worker::inherited(fd, slot).map_err(PyErr::from)
        })
        .transpose()?;
    #[cfg(not(target_os = "linux"))]
    if accept_balance.is_some() {
        return Err(PyValueError::new_err(
            "connection balancing is only available on Linux",
        ));
    }
    if io_backend != "epoll" && io_backend != "io_uring" {
        return Err(PyValueError::new_err(
            "io_backend must be 'epoll' or 'io_uring'",
        ));
    }
    // io_uring only drives connections served on the Rust loop's thread.
    let io_uring = io_backend == "io_uring" && event_loop.is_some();
    if io_backend == "io_uring" && !io_uring {
        diagnostic!("Bessemer: io_backend 'io_uring' needs the Rust event loop; serving on epoll");
    }
    // With the Rust event loop, connections are served on its own thread by
    // its embedded runtime instead of by a separate Tokio runtime.
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    let embedded = match &event_loop {
        Some(event_loop) => {
            let core = event_loop
                .cast::<bessemer_loop::LoopCore>()
                .map_err(|_| PyTypeError::new_err("event_loop must be a bessemer._loop.Loop"))?;
            Some((core.get().runtime()?, core.clone().unbind()))
        }
        None => None,
    };
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    if event_loop.is_some() {
        return Err(PyValueError::new_err(
            "event_loop is only supported on Linux and macOS",
        ));
    }
    let http2 = match http {
        "auto" => true,
        "1.1" => false,
        _ => return Err(PyValueError::new_err("http must be 'auto' or '1.1'")),
    };
    let automatic = max_in_flight.as_ref().is_none_or(|value| {
        value
            .cast::<pyo3::types::PyString>()
            .is_ok_and(|text| text.to_str().ok() == Some("auto"))
    });
    let max_in_flight = if automatic {
        adaptive::CEILING
    } else {
        max_in_flight.as_ref().unwrap().extract::<usize>()?
    };
    for (name, value, maximum) in [
        ("max_body_size", max_body_size, 1_073_741_824usize),
        ("max_response_size", max_response_size, 67_108_864),
        (
            "max_request_bytes_in_flight",
            max_request_bytes_in_flight,
            1_073_741_824,
        ),
        (
            "max_response_bytes_in_flight",
            max_response_bytes_in_flight,
            1_073_741_824,
        ),
        ("max_in_flight", max_in_flight, 1_000_000),
        ("max_connections", max_connections, 100_000),
        ("max_headers", max_headers, 1024),
        (
            "max_request_target_size",
            max_request_target_size,
            1_048_576,
        ),
    ] {
        if value == 0 || value > maximum {
            return Err(PyValueError::new_err(format!(
                "{name} must be between 1 and {maximum}"
            )));
        }
    }
    if min_send_rate > 1_073_741_824 {
        return Err(PyValueError::new_err(
            "min_send_rate must be between 0 and 1073741824",
        ));
    }
    let uploads = upload_settings(
        max_upload_size,
        max_upload_bytes_in_flight,
        upload_dir,
        max_body_size,
        max_in_flight,
    )?;
    if max_request_bytes_in_flight < max_body_size {
        return Err(PyValueError::new_err(
            "max_request_bytes_in_flight must be at least max_body_size",
        ));
    }
    if max_response_bytes_in_flight < max_response_size {
        return Err(PyValueError::new_err(
            "max_response_bytes_in_flight must be at least max_response_size",
        ));
    }
    if !(8192..=1_048_576).contains(&max_header_size) {
        return Err(PyValueError::new_err(
            "max_header_size must be between 8192 and 1048576",
        ));
    }
    if listener_fd.is_some_and(|fd| fd < 0)
        || ready_fd.is_some_and(|fd| fd < 0)
        || shutdown_fd.is_some_and(|fd| fd < 0)
    {
        return Err(PyValueError::new_err(
            "inherited descriptors must be nonnegative",
        ));
    }
    let routes = routes_from_python(routes, max_connections)?;
    if routes.len() > 10_000 {
        return Err(PyValueError::new_err(
            "at most 10000 compiled routes are supported",
        ));
    }
    for route in &routes {
        if route
            .static_body
            .as_ref()
            .is_some_and(|(body, _)| body.len() > max_response_size)
        {
            return Err(PyValueError::new_err(
                "static response exceeds max_response_size",
            ));
        }
    }
    let websocket_compression = match websocket_compression {
        "none" => false,
        "deflate" => true,
        _ => {
            return Err(PyValueError::new_err(
                "websocket_compression must be 'none' or 'deflate'",
            ));
        }
    };
    let tls = tls_settings(
        tls_cert,
        tls_key,
        tls_min,
        http2,
        tls_client_ca,
        tls_client_crl,
        tls_ocsp_response,
        tls_client_auth,
        tls_reload_interval,
    )?;
    let request_timeout = duration(request_timeout, "request_timeout")?;
    let graceful_timeout = duration(graceful_timeout, "graceful_timeout")?;
    let header_timeout = duration(header_timeout, "header_timeout")?;
    let (native, dispatch) = native_lanes(py, dispatch)?;
    native.set_capacity(max_in_flight);
    if automatic {
        native.enable_adaptive(request_timeout);
    }
    let config = controls.map_or(Ok(Value::Null), |value| python_to_json(&value, 0))?;
    let controls = Arc::new(controls::Controls::from_json(&config).map_err(PyValueError::new_err)?);
    controls
        .register_routes(
            &routes
                .iter()
                .map(|route| route.path.clone())
                .collect::<Vec<_>>(),
        )
        .map_err(PyValueError::new_err)?;
    let state = Arc::new(ServerState {
        dispatch,
        native,
        capacity: Arc::new(Semaphore::new(max_in_flight)),
        max_body_size,
        max_response_size,
        request_bytes: budget::ByteBudget::new(max_request_bytes_in_flight),
        response_bytes: budget::ByteBudget::new(max_response_bytes_in_flight),
        stream_spill_bytes: streaming::SpillBudget::new(max_response_bytes_in_flight),
        body_waits: budget::BodyWaits::new(max_connections),
        request_timeout,
        deadlines: deadline::Deadlines::default(),
        websocket_compression,
        websocket_sessions: Arc::new(Semaphore::new(max_connections)),
        uploads,
    });
    let tracer = controls.tracer();
    // A response write that makes no progress for as long as the longest
    // request may take closes its connection: a peer that stops reading
    // cannot hold a connection slot or response bytes for ever. Beyond that
    // time a peer must take what it is behind on at `min_send_rate`.
    let send_timeout = routes
        .iter()
        .filter_map(|route| route.timeout)
        .fold(request_timeout, Duration::max);
    let app =
        Arc::new(router::Dispatcher::new(routes, state, controls).map_err(PyValueError::new_err)?);
    let limits = transport::Limits {
        max_connections,
        header_timeout,
        max_headers,
        max_header_size,
        max_request_target_size,
        graceful_timeout,
        send_timeout,
        min_send_rate,
        max_requests,
        http2,
    };
    py.detach(move || -> std::io::Result<()> {
        let server = async move {
            let listener = if let Some(fd) = listener_fd {
                let listener = bessemer_ffi::inherited_listener(fd)?;
                if own_listener {
                    // A supervised worker's inherited descriptor has no other
                    // owner here. Left open it would keep the listening
                    // socket alive through the drain, with the kernel still
                    // completing handshakes nobody will accept.
                    bessemer_ffi::close_inherited(fd)?;
                }
                tokio::net::TcpListener::from_std(listener)?
            } else {
                tokio::net::TcpListener::bind((host.as_str(), port)).await?
            };
            // An embedded server (the test client) is stopped through its
            // shutdown socket and leaves the process's signals alone.
            let stop = match shutdown_fd {
                Some(fd) => transport::Stop::Socket(bessemer_ffi::inherited_stream(fd)?),
                None => {
                    diagnostic!("Bessemer listening on {}", listener.local_addr()?);
                    transport::Stop::Signals
                }
            };
            transport::run(
                transport::Listener::new(listener, io_uring)?,
                transport::Application::Native(app),
                limits,
                ready_fd,
                stop,
                tls,
                #[cfg(target_os = "linux")]
                balance,
            )
            .await
        };
        #[cfg(any(target_os = "linux", target_os = "macos"))]
        let served = match embedded {
            Some((handle, core)) => {
                // The loop's thread drives the server; this thread only waits
                // for it to finish, or for the loop to close first.
                let (sender, receiver) = std::sync::mpsc::channel();
                handle.spawn(async move {
                    let _ = sender.send(server.await);
                });
                loop {
                    match receiver.recv_timeout(std::time::Duration::from_millis(100)) {
                        Ok(served) => break served,
                        Err(std::sync::mpsc::RecvTimeoutError::Timeout)
                            if !core.get().is_closed() =>
                        {
                            continue;
                        }
                        Err(_) => {
                            break Err(std::io::Error::other(
                                "the event loop closed before the server stopped",
                            ));
                        }
                    }
                }
            }
            None => multi_thread_runtime()?.block_on(server),
        };
        #[cfg(not(any(target_os = "linux", target_os = "macos")))]
        let served = multi_thread_runtime()?.block_on(server);
        // Send the final spans of a normal exit within the shutdown budget.
        if let Some(tracer) = tracer {
            tracer.flush(graceful_timeout.min(std::time::Duration::from_secs(10)));
        }
        served
    })
    .map_err(PyErr::from)
}

/// The server's own runtime: I/O threads beside the event loop's thread.
///
/// Two on Linux and macOS. One on Windows, where a hand-off between threads
/// costs far more: with two, two workers on four cores served half the
/// requests of one, and one worker spent 60% more CPU per request.
/// Workers, not I/O threads, are how a server uses more cores.
fn multi_thread_runtime() -> std::io::Result<tokio::runtime::Runtime> {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(if cfg!(windows) { 1 } else { 2 })
        .on_thread_start(bessemer_ffi::python_thread::pin_python_thread_state)
        .on_thread_stop(bessemer_ffi::python_thread::unpin_python_thread_state)
        .enable_all()
        .build()
}

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    #[cfg(target_os = "linux")]
    module.add_class::<accept_balance::AcceptBalance>()?;
    module.add_function(wrap_pyfunction!(serve, module)?)?;
    module.add_function(wrap_pyfunction!(_set_parent_death_signal, module)?)?;
    module.add_function(wrap_pyfunction!(_parse_json, module)?)?;
    module.add_function(wrap_pyfunction!(_encode_plain_json, module)?)?;
    module.add_function(wrap_pyfunction!(_encode_model_json, module)?)?;
    module.add_function(wrap_pyfunction!(_encode_model_list_json, module)?)?;
    module.add_function(wrap_pyfunction!(_encode_model_response_json, module)?)?;
    module.add_function(wrap_pyfunction!(_build_model, module)?)?;
    module.add_function(wrap_pyfunction!(_parse_model, module)?)?;
    module.add_function(wrap_pyfunction!(_set_gc_allowance, module)?)?;
    module.add_function(wrap_pyfunction!(_gc_allowance, module)?)?;
    module.add_class::<ModelPlan>()?;
    module.add_class::<bridge::Bridge>()?;
    module.add_class::<bridge::Ticket>()?;
    module.add_class::<bridge::RequestHead>()?;
    module.add_class::<invoker::Invoker>()?;
    module.add_class::<sync_pool::SyncPool>()?;
    module.add_class::<invoker::Invocation>()?;
    module.add_class::<invoker::Call>()?;
    module.add_class::<invoker::Switch>()?;
    module.add_class::<static_files::PendingFile>()?;
    // The Rust asyncio event loop's classes; `bessemer._loop` builds the loop.
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    bessemer_loop::register(module)?;
    Ok(())
}

/// Encode a handler result made only of exact built-in JSON values.
///
/// Returns None when the value needs the general normalizing path, so callers
/// keep one behaviour for subclasses, conversions and limit errors.
#[pyfunction]
fn _encode_plain_json<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    max_bytes: usize,
) -> PyResult<Option<Bound<'py, PyBytes>>> {
    Ok(bessemer_codec::encode_plain(value, max_bytes, |body| {
        PyBytes::new(py, body)
    }))
}

/// A compiled plain Pydantic model; see `bessemer._model_plan`. A plan built
/// from a `("list", ...)` spec describes a ``list[Model]`` response annotation
/// and encodes Python lists of dicts or instances natively.
#[pyclass(frozen, module = "bessemer._native")]
pub(crate) struct ModelPlan(pub(crate) Arc<bessemer_codec::ModelPlan>);

#[pymethods]
impl ModelPlan {
    #[new]
    fn new(spec: &Bound<'_, PyAny>) -> PyResult<Self> {
        bessemer_codec::ModelPlan::from_spec(spec).map(Self)
    }

    /// The model class this plan describes.
    #[getter]
    fn model<'py>(&self, py: Python<'py>) -> Bound<'py, pyo3::types::PyType> {
        self.0.model_class(py).clone()
    }

    /// Whether the plan describes a ``list[...]`` response annotation.
    #[getter]
    fn is_list(&self) -> bool {
        self.0.is_list()
    }

    /// Whether the plan describes an ``... | None`` response annotation.
    #[getter]
    fn is_optional(&self) -> bool {
        self.0.is_optional()
    }
}

/// Encode an instance of exactly the plan's model as JSON, or return None
/// when it needs Pydantic's serializer.
#[pyfunction]
fn _encode_model_json<'py>(
    py: Python<'py>,
    plan: &ModelPlan,
    value: &Bound<'py, PyAny>,
    max_bytes: usize,
) -> Option<Bound<'py, PyBytes>> {
    bessemer_codec::encode_model(value, &plan.0, max_bytes, |body| PyBytes::new(py, body))
}

/// Encode a Python list of plain model values (dicts or instances of exactly
/// the plan's model) as JSON in one pass, or return None when it needs
/// Pydantic's validate-then-dump pipeline. The plan's root carries the shape:
/// this also encodes string-keyed dicts and ``... | None`` (None as `null`).
#[pyfunction]
fn _encode_model_list_json<'py>(
    py: Python<'py>,
    plan: &ModelPlan,
    value: &Bound<'py, PyAny>,
    max_bytes: usize,
) -> Option<Bound<'py, PyBytes>> {
    // A plain body plan keeps its pre-wrapped shape: the value is a list of
    // that body's dicts or instances. A list-rooted plan handles the shape in
    // its own root, like any wrapped response plan.
    let encoded = match plan.0.body() {
        Some(body) => bessemer_codec::encode_body_list_vec(value, body, max_bytes),
        None => bessemer_codec::encode_response_vec(value, &plan.0, max_bytes),
    };
    encoded.map(|body| PyBytes::new(py, &body))
}

/// Encode any response-model value of the plan's root shape (an instance or
/// exact dict of the model, its list or string-keyed dict, with ``... | None``
/// writing `null`), or return None when it needs Pydantic's pipeline.
#[pyfunction]
fn _encode_model_response_json<'py>(
    py: Python<'py>,
    plan: &ModelPlan,
    value: &Bound<'py, PyAny>,
    max_bytes: usize,
) -> Option<Bound<'py, PyBytes>> {
    bessemer_codec::encode_response_vec(value, &plan.0, max_bytes)
        .map(|body| PyBytes::new(py, &body))
}

/// Build a model from JSON bytes the way the request path does, or return
/// None when Pydantic must validate it. For tests.
#[pyfunction]
fn _build_model<'py>(
    py: Python<'py>,
    plan: &ModelPlan,
    data: &Bound<'py, PyBytes>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let value = bessemer_codec::parse_value(data.as_bytes())
        .map_err(|_| PyValueError::new_err("Invalid JSON"))?;
    Ok(bessemer_codec::build_model(py, &plan.0, &value))
}

/// Switch the request-body collector allowance on or off for this process
/// (see `gc_allowance`). The worker sets it from its `gc_allowance` setting.
///
/// Returns nothing, or the reason no allowance will be made although one was
/// asked for, when that reason is not a documented one.
#[pyfunction]
fn _set_gc_allowance(py: Python<'_>, enabled: bool) -> Option<&'static str> {
    gc_allowance::set_enabled(py, enabled)
}

/// `(measured, granted)`: whether request bodies are measured in this
/// process, and the sum of the allowances now added to the collector's young
/// threshold. The first is false with the setting off, and with it on where
/// no allowance can be made. For tests.
#[pyfunction]
fn _gc_allowance(py: Python<'_>) -> (bool, i64) {
    gc_allowance::status(py)
}

/// Parse JSON bytes straight into a model, as the request path first tries
/// to, or return None when it falls back to [`_build_model`]'s route. Raises
/// `ValueError` for input the request path refuses as invalid JSON. For tests.
#[pyfunction]
fn _parse_model<'py>(
    py: Python<'py>,
    plan: &ModelPlan,
    data: &Bound<'py, PyBytes>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let data = data.as_bytes();
    match bessemer_codec::parse_model(py, &plan.0, data) {
        Ok(Some(model)) => Ok(Some(model)),
        // A mismatch stops the parse early; the rest is still checked here.
        Ok(None) => bessemer_codec::validate_json(data)
            .map(|()| None)
            .map_err(|_| PyValueError::new_err("Invalid JSON")),
        Err(_) => Err(PyValueError::new_err("Invalid JSON")),
    }
}

#[pyfunction]
fn _set_parent_death_signal(expected_parent_pid: u32) -> PyResult<()> {
    bessemer_ffi::set_parent_death_signal(expected_parent_pid).map_err(PyErr::from)
}

#[pyfunction]
fn _parse_json<'py>(py: Python<'py>, data: &Bound<'py, PyBytes>) -> PyResult<Bound<'py, PyAny>> {
    bessemer_codec::parse_python(py, data.as_bytes())
        .map_err(|_| PyValueError::new_err("Invalid JSON request body"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parameter(source: Source, kind: Kind) -> Parameter {
        Parameter {
            name: "p".into(),
            alias: "p".into(),
            header: None,
            source,
            kind,
            required: false,
            default: Value::Null,
            many: false,
            omit_absent: false,
        }
    }

    #[test]
    fn short_boolean_spellings_match_typed_inputs() {
        let flag = parameter(Source::Query, Kind::Bool);
        for input in ["t", "T", "y", "Y"] {
            assert!(matches!(scalar(&flag, input), Ok(Argument::Bool(true))));
        }
        for input in ["f", "F", "n", "N"] {
            assert!(matches!(scalar(&flag, input), Ok(Argument::Bool(false))));
        }
        assert!(scalar(&flag, "not a boolean").is_err());
    }

    #[test]
    fn route_plans_summarise_the_parameters_once() {
        let plain = RoutePlan::new(&[parameter(Source::Query, Kind::Int)], false);
        assert!(!plain.reads_cookies && !plain.has_files && !plain.reads_form);
        assert!(!plain.reads_headers);
        assert_eq!(plain.body_count, 0);
        // The full request reads cookies and headers without a parameter for
        // either.
        assert!(RoutePlan::new(&[], true).reads_cookies);
        assert!(RoutePlan::new(&[], true).reads_headers);
        assert!(RoutePlan::new(&[parameter(Source::Header, Kind::Str)], false).reads_headers);
        let mixed = RoutePlan::new(
            &[
                parameter(Source::Cookie, Kind::Str),
                parameter(Source::File, Kind::Upload),
                parameter(Source::Body, Kind::Json),
                parameter(Source::Body, Kind::Int),
            ],
            false,
        );
        assert!(mixed.reads_cookies && mixed.has_files && mixed.reads_form);
        assert!(!mixed.reads_headers);
        assert_eq!(mixed.body_count, 2);
        assert!(RoutePlan::new(&[parameter(Source::Form, Kind::Str)], false).reads_form);
    }

    #[test]
    fn sources_and_kinds_round_trip_and_report_fastapi_locations() {
        for (name, source, location) in [
            ("path", Source::Path, "path"),
            ("query", Source::Query, "query"),
            ("header", Source::Header, "header"),
            ("cookie", Source::Cookie, "cookie"),
            ("form", Source::Form, "body"),
            ("body", Source::Body, "body"),
            ("file", Source::File, "body"),
        ] {
            assert_eq!(Source::parse(name), Some(source));
            assert_eq!(source.location(), location);
        }
        assert_eq!(Source::parse("other"), None);
        for name in ["str", "int", "float", "bool", "json", "upload", "bytes"] {
            assert_eq!(Kind::parse(name).map(Kind::as_str), Some(name));
        }
        assert_eq!(Kind::parse("list"), None);
    }

    #[test]
    fn json_conversion_rejects_cycles_and_invalid_values() {
        Python::attach(|py| {
            for expression in [c"float('nan')", c"{1: 'wrong key'}"] {
                assert!(python_to_json(&py.eval(expression, None, None).unwrap(), 0).is_err());
            }
            let list = PyList::empty(py);
            list.append(&list).unwrap();
            assert!(python_to_json(list.as_any(), 0).is_err());
            list.call_method0("clear").unwrap();
            let value = py
                .eval(
                    c"{'bool': True, 'items': [None, -2, 1.5, 'text']}",
                    None,
                    None,
                )
                .unwrap();
            assert_eq!(
                python_to_json(&value, 0).unwrap(),
                json!({"bool":true,"items":[null,-2,1.5,"text"]})
            );
        });
    }

    #[test]
    fn limits_reject_invalid_durations() {
        for value in [0.0, -1.0, f64::NAN, f64::INFINITY, 86_401.0] {
            assert!(duration(value, "test").is_err());
        }
    }

    #[test]
    fn pinned_native_threads_keep_one_python_thread_state() {
        // CPython thread-local data lives in the thread state, so it survives
        // between GIL acquisitions only when the state is not recreated.
        let local = Python::attach(|py| {
            py.import("threading")
                .unwrap()
                .call_method0("local")
                .unwrap()
                .unbind()
        });
        let retained = |pin: bool| {
            let local = Python::attach(|py| local.clone_ref(py));
            std::thread::spawn(move || {
                if pin {
                    bessemer_ffi::python_thread::pin_python_thread_state();
                }
                Python::attach(|py| local.bind(py).setattr("value", 1).unwrap());
                let retained = Python::attach(|py| local.bind(py).hasattr("value").unwrap());
                bessemer_ffi::python_thread::unpin_python_thread_state();
                retained
            })
            .join()
            .unwrap()
        };
        Python::attach(|py| {
            py.detach(|| {
                assert!(!retained(false));
                assert!(retained(true));
            })
        });
    }

    #[test]
    fn encoded_plain_json_keeps_the_json_content_type_and_limits() {
        Python::attach(|py| {
            let budget = budget::ByteBudget::new(64);
            let envelope = |body: &[u8]| {
                PyTuple::new(
                    py,
                    [
                        200u16.into_pyobject(py).unwrap().into_any(),
                        PyBytes::new(py, body).into_any(),
                        PyTuple::empty(py).into_any(),
                        "json_bytes".into_pyobject(py).unwrap().into_any(),
                    ],
                )
                .unwrap()
            };
            let response = decode_response(
                envelope(b"{\"a\":1}").as_any(),
                16,
                &budget,
                ResponseMode::Full,
                &mut None,
            )
            .unwrap();
            assert_eq!(
                response.headers().get(header::CONTENT_TYPE).unwrap(),
                "application/json"
            );
            assert!(matches!(
                decode_response(
                    envelope(&[b'1'; 17]).as_any(),
                    16,
                    &budget,
                    ResponseMode::Full,
                    &mut None
                ),
                Err(ResponseError::Invalid)
            ));
            let plain = py
                .eval(c"{'b': [1, 2.5, None], 'a': True}", None, None)
                .unwrap();
            let encoded = _encode_plain_json(py, &plain, 64).unwrap().unwrap();
            assert_eq!(encoded.as_bytes(), br#"{"b":[1,2.5,null],"a":true}"#);
            assert!(_encode_plain_json(py, &plain, 8).unwrap().is_none());
            let tuple = py.eval(c"(1, 2)", None, None).unwrap();
            assert!(_encode_plain_json(py, &tuple, 64).unwrap().is_none());
        });
    }

    #[tokio::test]
    async fn completion_releases_input_and_admission_before_publishing_output() {
        for output_capacity in [64, 1] {
            let request_bytes = budget::ByteBudget::new(8);
            let response_bytes = budget::ByteBudget::new(output_capacity);
            let (body, input_permit) = budget::buffer_body(
                Body::from("12345678"),
                8,
                &request_bytes,
                &budget::BodyWaits::new(0),
                &axum::http::Extensions::new(),
                &mut None,
            )
            .await
            .unwrap();
            drop(body);
            let capacity = Arc::new(Semaphore::new(1));
            let permit = capacity.clone().try_acquire_owned().unwrap();
            let (receiver, mut guard) = Python::attach(|py| {
                let module = PyModule::from_code(
                    py,
                    c"from concurrent.futures import Future\ndef dispatch(route_id, arguments):\n    future = Future()\n    future.set_result((200, {'ok': True}))\n    return future\n",
                    c"budget_test.py",
                    c"budget_test",
                )
                .unwrap();
                let state = ServerState {
                    dispatch: module.getattr("dispatch").unwrap().unbind(),
                    native: bridge::Lanes::new(Vec::new()),
                    capacity: capacity.clone(),
                    max_body_size: 8,
                    max_response_size: 64,
                    request_bytes: request_bytes.clone(),
                    response_bytes: response_bytes.clone(),
                    stream_spill_bytes: crate::streaming::SpillBudget::new(64),
                    body_waits: budget::BodyWaits::new(1),
                    request_timeout: Duration::from_secs(1),
                    deadlines: deadline::Deadlines::default(),
                    websocket_compression: false,
                    websocket_sessions: Arc::new(Semaphore::new(1)),
                    uploads: None,
                };
                dispatch(
                    &state,
                    0,
                    &bridge::Arguments::default(),
                    Vec::new(),
                    Admission {
                        _request: permit,
                        _input: input_permit,
                        _spool: budget::BytePermit::default(),
                        _lane: bridge::LaneLoad::default(),
                    },
                    None,
                    ResponseMode::Full,
                    Instant::now() + Duration::from_secs(60),
                )
                .unwrap()
            });
            // The ready response is still in its oneshot queue at this point.
            assert_eq!(capacity.available_permits(), 1);
            assert_eq!(request_bytes.available(), 8);
            let response = receiver.await.unwrap().into_response();
            guard.armed = false;
            if output_capacity == 1 {
                assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
                assert_eq!(response.headers()[header::RETRY_AFTER], "1");
                assert_eq!(response_bytes.available(), 1);
            } else {
                assert_eq!(response.status(), StatusCode::OK);
                let bytes = axum::body::to_bytes(response.into_body(), 64)
                    .await
                    .unwrap();
                assert_eq!(&bytes[..], br#"{"ok":true}"#);
                assert_eq!(response_bytes.available(), output_capacity - bytes.len());
                drop(bytes);
                assert_eq!(response_bytes.available(), output_capacity);
            }
        }
    }

    #[test]
    fn head_responses_do_not_reserve_unsent_payload_bytes() {
        let budget = budget::ByteBudget::new(1);
        let held = budget.own(vec![0u8]).unwrap();
        Python::attach(|py| {
            for envelope in [
                c"(200, {'ok': True})",
                c"(200, b'{\"ok\":true}', (), 'json_bytes')",
                c"(200, b'raw', (), 'bytes')",
            ] {
                let result = py.eval(envelope, None, None).unwrap();
                assert!(matches!(
                    decode_response(&result, 64, &budget, ResponseMode::Full, &mut None),
                    Err(ResponseError::Full)
                ));
                let head =
                    decode_response(&result, 64, &budget, ResponseMode::Head(None), &mut None)
                        .unwrap();
                assert_eq!(head.status(), StatusCode::OK);
            }
        });
        assert_eq!(budget.available(), 0);
        drop(held);
        assert_eq!(budget.available(), 1);
    }

    #[tokio::test]
    async fn head_only_reserves_buffered_compression_candidates() {
        use compression::{Coding, Compression};

        let budget = budget::ByteBudget::new(1024);
        let compression = Compression::parse(&json!({"min_size": 64})).unwrap();
        let mode = ResponseMode::Head(compression.preview(Some(Coding::Gzip(6))));
        let response = Python::attach(|py| {
            for envelope in [
                c"(200, b'{}', (), 'json_bytes')",
                c"(200, b'x' * 1024, [('content-type', 'image/png')], 'bytes')",
                c"(200, b'x' * 1024, [('cache-control', 'no-transform')], 'json_bytes')",
            ] {
                let result = py.eval(envelope, None, None).unwrap();
                let head = decode_response(&result, 1024, &budget, mode, &mut None).unwrap();
                assert!(head.headers().contains_key(header::CONTENT_LENGTH));
                assert_eq!(budget.available(), 1024);
            }
            let result = py
                .eval(
                    c"(200, b'x' * 1024, [('content-type', 'text/plain')], 'bytes')",
                    None,
                    None,
                )
                .unwrap();
            decode_response(&result, 1024, &budget, mode, &mut None).unwrap()
        });
        assert_eq!(budget.available(), 0);
        let (head, omit) = compression
            .prepare_encoded_head(Coding::Gzip(6), response, &budget)
            .await;
        assert!(omit);
        assert_eq!(head.headers()[header::CONTENT_ENCODING], "gzip");
        assert_eq!(budget.available(), 0);
        drop(head);
        assert_eq!(budget.available(), 1024);
    }

    #[tokio::test]
    async fn raw_response_storage_and_budget_survive_the_python_envelope() {
        for kind in ["bytes", "json_bytes"] {
            let budget = budget::ByteBudget::new(64);
            let (response, address) = Python::attach(|py| {
                let payload = PyBytes::new(py, b"{\"ok\":true}");
                let address = payload.as_bytes().as_ptr() as usize;
                let envelope = PyTuple::new(
                    py,
                    [
                        200u16.into_pyobject(py).unwrap().into_any(),
                        payload.into_any(),
                        PyTuple::empty(py).into_any(),
                        kind.into_pyobject(py).unwrap().into_any(),
                    ],
                )
                .unwrap();
                (
                    decode_response(
                        envelope.as_any(),
                        64,
                        &budget,
                        ResponseMode::Full,
                        &mut None,
                    )
                    .unwrap(),
                    address,
                )
            });
            let bytes = axum::body::to_bytes(response.into_body(), 64)
                .await
                .unwrap();
            assert_eq!(bytes.as_ptr() as usize, address);
            assert_eq!(&bytes[..], b"{\"ok\":true}");
            let retained = bytes.clone();
            drop(bytes);
            assert_eq!(budget.available(), 64 - retained.len());
            drop(retained);
            assert_eq!(budget.available(), 64);
        }
    }

    #[tokio::test]
    async fn ready_responses_after_absolute_deadline_are_timeouts() {
        let deadlines = deadline::Deadlines::default();
        let timeout = Duration::from_secs(60);
        let deadline = Instant::now() - Duration::from_millis(1);
        let result = deadlines
            .within(
                timeout,
                deadline,
                std::future::ready(Response::new(Body::empty())),
            )
            .await;
        // The request is polled before its deadline, without scheduling or sleeps.
        assert!(result.is_ok());
        assert_eq!(
            finish_before_deadline(result, deadline).status(),
            StatusCode::GATEWAY_TIMEOUT
        );
        let deadline = Instant::now() + timeout;
        let result = deadlines
            .within(
                timeout,
                deadline,
                std::future::ready(Response::new(Body::empty())),
            )
            .await;
        assert_eq!(
            finish_before_deadline(result, deadline).status(),
            StatusCode::OK
        );
    }

    #[tokio::test]
    async fn expired_requests_do_not_submit_python_work_and_release_input() {
        let request_bytes = budget::ByteBudget::new(8);
        let (_, input_permit) = budget::buffer_body(
            Body::from("12345678"),
            8,
            &request_bytes,
            &budget::BodyWaits::new(0),
            &axum::http::Extensions::new(),
            &mut None,
        )
        .await
        .unwrap();
        let capacity = Arc::new(Semaphore::new(1));
        let admission = Admission {
            _request: capacity.clone().try_acquire_owned().unwrap(),
            _input: input_permit,
            _spool: budget::BytePermit::default(),
            _lane: bridge::LaneLoad::default(),
        };
        Python::attach(|py| {
            let state = ServerState {
                dispatch: py
                    .eval(
                        c"lambda *args: (_ for _ in ()).throw(AssertionError('must not submit'))",
                        None,
                        None,
                    )
                    .unwrap()
                    .unbind(),
                native: bridge::Lanes::new(Vec::new()),
                capacity: capacity.clone(),
                max_body_size: 8,
                max_response_size: 64,
                request_bytes: request_bytes.clone(),
                response_bytes: budget::ByteBudget::new(64),
                stream_spill_bytes: crate::streaming::SpillBudget::new(64),
                body_waits: budget::BodyWaits::new(1),
                request_timeout: Duration::from_secs(1),
                deadlines: deadline::Deadlines::default(),
                websocket_compression: false,
                websocket_sessions: Arc::new(Semaphore::new(1)),
                uploads: None,
            };
            let result = dispatch(
                &state,
                0,
                &bridge::Arguments::default(),
                Vec::new(),
                admission,
                None,
                ResponseMode::Full,
                Instant::now() - Duration::from_millis(1),
            );
            assert!(matches!(result, Err(DispatchError::Expired)));
        });
        assert_eq!(capacity.available_permits(), 1);
        assert_eq!(request_bytes.available(), 8);
    }

    #[tokio::test]
    async fn native_rejections_preserve_expiry_precedence_and_release_input() {
        for (closed, expired) in [(false, true), (true, true), (true, false)] {
            let request_bytes = budget::ByteBudget::new(8);
            let (_, input_permit) = budget::buffer_body(
                Body::from("12345678"),
                8,
                &request_bytes,
                &budget::BodyWaits::new(0),
                &axum::http::Extensions::new(),
                &mut None,
            )
            .await
            .unwrap();
            let capacity = Arc::new(Semaphore::new(1));
            let admission = Admission {
                _request: capacity.clone().try_acquire_owned().unwrap(),
                _input: input_permit,
                _spool: budget::BytePermit::default(),
                _lane: bridge::LaneLoad::default(),
            };
            Python::attach(|py| {
                let native_bridge = py
                    .get_type::<bridge::Bridge>()
                    .call0()
                    .unwrap()
                    .cast_into::<bridge::Bridge>()
                    .unwrap();
                let shared = native_bridge.get().shared.clone();
                if closed {
                    native_bridge.call_method0("close").unwrap();
                }
                let state = ServerState {
                    dispatch: py.None(),
                    native: bridge::Lanes::new(Vec::new()),
                    capacity: capacity.clone(),
                    max_body_size: 8,
                    max_response_size: 64,
                    request_bytes: request_bytes.clone(),
                    response_bytes: budget::ByteBudget::new(64),
                    stream_spill_bytes: crate::streaming::SpillBudget::new(64),
                    body_waits: budget::BodyWaits::new(1),
                    request_timeout: Duration::from_secs(1),
                    deadlines: deadline::Deadlines::default(),
                    websocket_compression: false,
                    websocket_sessions: Arc::new(Semaphore::new(1)),
                    uploads: None,
                };
                let deadline = if expired {
                    Instant::now() - Duration::from_millis(1)
                } else {
                    Instant::now() + Duration::from_secs(30)
                };
                let result = submit_native(
                    &state,
                    &shared,
                    0,
                    bridge::Arguments::default(),
                    None,
                    Vec::new(),
                    admission,
                    None,
                    ResponseMode::Full,
                    deadline,
                );
                if expired {
                    assert!(matches!(result, Err(DispatchError::Expired)));
                } else {
                    assert!(matches!(result, Err(DispatchError::Invalid)));
                }
                assert!(shared.take().0.is_empty());
            });
            assert_eq!(capacity.available_permits(), 1);
            assert_eq!(request_bytes.available(), 8);
        }
    }

    #[tokio::test]
    async fn input_and_admission_survive_client_cancellation_until_actual_completion() {
        let request_bytes = budget::ByteBudget::new(8);
        let response_bytes = budget::ByteBudget::new(64);
        let (_, input_permit) = budget::buffer_body(
            Body::from("12345678"),
            8,
            &request_bytes,
            &budget::BodyWaits::new(0),
            &axum::http::Extensions::new(),
            &mut None,
        )
        .await
        .unwrap();
        let capacity = Arc::new(Semaphore::new(1));
        let admission = Admission {
            _request: capacity.clone().try_acquire_owned().unwrap(),
            _input: input_permit,
            _spool: budget::BytePermit::default(),
            _lane: bridge::LaneLoad::default(),
        };
        let module = Python::attach(|py| {
            PyModule::from_code(
            py,
            c"from concurrent.futures import Future\nclass Running(Future):\n    def cancel(self):\n        self.cancel_requested = True\n        return False\nfuture = Running()\ndef dispatch(route_id, arguments):\n    return future\ndef complete():\n    future.set_result((200, {'ok': True}))\n",
            c"running_budget_test.py", c"running_budget_test",
        ).unwrap().unbind()
        });
        let (receiver, guard) = Python::attach(|py| {
            let state = ServerState {
                dispatch: module.bind(py).getattr("dispatch").unwrap().unbind(),
                native: bridge::Lanes::new(Vec::new()),
                capacity: capacity.clone(),
                max_body_size: 8,
                max_response_size: 64,
                request_bytes: request_bytes.clone(),
                response_bytes: response_bytes.clone(),
                stream_spill_bytes: crate::streaming::SpillBudget::new(64),
                body_waits: budget::BodyWaits::new(1),
                request_timeout: Duration::from_secs(1),
                deadlines: deadline::Deadlines::default(),
                websocket_compression: false,
                websocket_sessions: Arc::new(Semaphore::new(1)),
                uploads: None,
            };
            dispatch(
                &state,
                0,
                &bridge::Arguments::default(),
                Vec::new(),
                admission,
                None,
                ResponseMode::Full,
                Instant::now() + Duration::from_secs(60),
            )
            .unwrap()
        });
        drop(receiver);
        drop(guard);
        assert_eq!(capacity.available_permits(), 0);
        assert_eq!(request_bytes.available(), 0);
        Python::attach(|py| {
            assert!(
                module
                    .bind(py)
                    .getattr("future")
                    .unwrap()
                    .getattr("cancel_requested")
                    .unwrap()
                    .extract::<bool>()
                    .unwrap()
            );
            module
                .bind(py)
                .getattr("complete")
                .unwrap()
                .call0()
                .unwrap();
        });
        assert_eq!(capacity.available_permits(), 1);
        assert_eq!(request_bytes.available(), 8);
        assert_eq!(response_bytes.available(), 64);
    }
}
