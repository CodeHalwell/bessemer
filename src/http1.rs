//! Purpose-built HTTP/1.1 server connection.
//!
//! Hyper's general-purpose connection machinery (dispatcher, buffered I/O,
//! per-request header timers, boxed service futures, encoder state) cost several
//! times more CPU per request than parsing and writing the bytes themselves.
//! This module owns the connection loop directly: `httparse` parses each request
//! head out of one reusable buffer, request bodies are framed here and streamed
//! to the application only when it reads them, and the response head and an
//! in-memory body leave in a single write.
//!
//! Wire behaviour follows hyper's server role, which it replaces: the same parse
//! error statuses (400, 414, 431), header-section limits and header read
//! deadline, Content-Length and chunked request framing rules, `Expect:
//! 100-continue`, HTTP/1.0 keep-alive negotiation, automatic `date`,
//! `content-length` and `transfer-encoding: chunked` headers, HEAD/204/304 body
//! rules, and `connection: close` on the last response of a connection. Requests
//! that ask for a protocol upgrade (including CONNECT) are handed, with every
//! byte already read, to hyper, which keeps supporting upgrades unchanged.
//!
//! One deliberate difference: a request carrying both `Transfer-Encoding` and
//! `Content-Length` is refused with 400 instead of being read as chunked.

use crate::{bridge::JSON_REPLY_COPY_LIMIT, controls::DirectHeaders};
use axum::{
    body::{Body, Bytes},
    http::{HeaderName, HeaderValue, Method, Request, Response, StatusCode, Uri, Version, header},
};
use bytes::{Buf, BytesMut};
use http_body::{Body as _, Frame, SizeHint};
use http_body_util::BodyExt;
use std::{
    cell::{Cell, RefCell},
    future::Future,
    io,
    mem::MaybeUninit,
    net::SocketAddr,
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    task::{Context, Poll},
    time::{Duration, SystemTime},
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf},
    sync::{mpsc, watch},
    time::{Instant, Sleep},
};

/// Connection limits, mirroring the hyper builder settings they replace.
#[derive(Clone, Copy)]
pub(crate) struct Config {
    pub header_timeout: Duration,
    pub max_headers: usize,
    pub max_header_size: usize,
}

/// Longest chunk-size line (size, extensions and CRLF) accepted in a chunked body.
const MAX_CHUNK_LINE: usize = 4096;
/// Largest response body copied next to its head for a single plain write.
const INLINE_BODY: usize = 16 * 1024;
/// Largest exact-length body gathered before writing. Exact length does not
/// mean in memory (files stream from disk), so longer bodies are written frame
/// by frame and per-connection memory stays bounded.
const GATHER_LIMIT: u64 = 256 * 1024;
/// Keep small-request idle connections compact.
const READ_INITIAL_CAPACITY: usize = 2048;
/// How long, and for how many bytes, a connection refused with an error
/// keeps reading what its client is still sending (see [`linger`]).
const LINGER: Duration = Duration::from_millis(500);
const LINGER_BYTES: usize = 64 * 1024;
/// How long in all a connection answered before its request body was read
/// goes on reading that body (see [`linger_body`]).
const LINGER_BODY: Duration = Duration::from_secs(5);
/// Keep large-header/body reads amortised once a connection needs more space.
const READ_GROWTH: usize = 8192;
const READ_MIN_SPARE: usize = 1024;
/// Initial capacity of a connection's reused response buffer.
const OUTPUT_CAPACITY: usize = 512;
/// A response buffer larger than this is released after its response.
const OUTPUT_RETAINED: usize = 20 * 1024;

/// What the connection task should do after a request/response exchange.
enum Next {
    KeepAlive,
    Close,
}

/// The result of reading one request head.
enum Head {
    Request(Box<Parsed>),
    /// The peer closed an idle connection.
    Closed,
    /// A protocol error that has already been answered (or needs no answer).
    Failed,
    /// Shutdown was requested while the connection was idle.
    Stopped,
}

struct Parsed {
    /// Built with an empty body, replaced when the head frames one, so the
    /// request is not split and rebuilt on the way to the application.
    request: Request<Body>,
    framing: Framing,
    keep_alive: bool,
    expect_continue: bool,
    /// The parser already established what `transport::protocol_rejection`
    /// checks in the headers (see `build`), so the transport skips them.
    head_checked: bool,
    /// The raw head of a request that asks for a protocol upgrade, kept so it
    /// can be replayed to hyper.
    upgrade: Option<Bytes>,
    /// When the head was parsed: the one clock reading the request's
    /// deadline and telemetry start from.
    received: std::time::Instant,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Framing {
    Empty,
    Length(u64),
    Chunked,
}

/// Reclaim consumed heads before growing a keep-alive buffer.
fn ensure_read_space(buffer: &mut BytesMut) {
    if buffer.capacity() - buffer.len() < READ_MIN_SPARE && !buffer.try_reclaim(READ_MIN_SPARE) {
        buffer.reserve(READ_GROWTH);
    }
}

/// Serve requests on one connection until it closes, fails, or must stop.
///
/// `on_response` runs once per response written, for request-count recycling.
pub(crate) async fn serve<S, F>(
    mut stream: SendDeadline<S>,
    peer: SocketAddr,
    app: crate::transport::ProtocolChecked,
    config: Config,
    stop: watch::Receiver<bool>,
    on_response: F,
    upgrade: impl AsyncFnOnce(Rewind<SendDeadline<S>>, crate::transport::ProtocolChecked),
) where
    S: AsyncRead + AsyncWrite + Unpin,
    F: Fn(),
{
    let mut buffer = BytesMut::with_capacity(READ_INITIAL_CAPACITY);
    // Response heads (and small bodies) are formatted here, reused per request.
    let mut out = Vec::with_capacity(OUTPUT_CAPACITY);
    // A Tokio `Sleep` has no timer entry until it is polled or reset, and
    // `read_head` polls input first and skips small moves (`reset_coarse`), so
    // it could stay unarmed while the socket is always readable. An explicit
    // `reset` registers it once here; later renewals only move it.
    let mut deadline = Box::pin(tokio::time::sleep(config.header_timeout));
    deadline
        .as_mut()
        .reset(Instant::now() + config.header_timeout);
    let mut waiting_since = None;
    let mut host = CheckedHost::default();
    // One wait for the stop signal serves the whole connection. Made for
    // each head, it joined the channel's waiters when the connection went
    // idle and left them when the next request arrived; this one stays
    // registered, so an idle poll only finds it has not been woken.
    let mut stopping = std::pin::pin!(stopped(stop.clone()));
    loop {
        let mut parsed = match read_head(
            &mut stream,
            &mut buffer,
            &config,
            &mut deadline,
            stopping.as_mut(),
            waiting_since.take(),
            &mut host,
        )
        .await
        {
            Head::Request(parsed) => parsed,
            Head::Closed | Head::Failed | Head::Stopped => return,
        };
        if let Some(head) = parsed.upgrade.take() {
            // Hand the whole connection to hyper: rewind the parsed head and any
            // bytes after it so hyper reads the request exactly as sent.
            drop(parsed);
            let mut prefix = BytesMut::with_capacity(head.len() + buffer.len());
            prefix.extend_from_slice(&head);
            prefix.extend_from_slice(&buffer);
            let rewind = Rewind {
                prefix: prefix.freeze(),
                stream,
            };
            upgrade(rewind, app).await;
            return;
        }
        let keep_alive = parsed.keep_alive && !*stop.borrow();
        let next = exchange(
            &mut stream,
            &mut buffer,
            &app,
            peer,
            parsed,
            keep_alive,
            config.max_header_size,
            &mut out,
        )
        .await;
        if out.capacity() > OUTPUT_RETAINED {
            // A large inline body grew the buffer; idle connections keep
            // only a small one.
            out = Vec::with_capacity(OUTPUT_CAPACITY);
        }
        // Set only by a response that went out without ever waiting, so this
        // is the moment the connection began waiting for its next head.
        waiting_since = WRITTEN_AT.take();
        on_response();
        match next {
            Ok(Next::KeepAlive) if !*stop.borrow() => continue,
            Ok(_) => {
                let _ = stream.shutdown().await;
                return;
            }
            // The exchange failed: the peer left, stopped reading or ran
            // out of time. A graceful close (a TLS close_notify) would wait
            // on that same peer under a fresh deadline, so the connection
            // is dropped instead and its slot released at once.
            Err(_) => return,
        }
    }
}

/// Completes when the stop signal changes, or its sender is gone.
async fn stopped(mut stop: watch::Receiver<bool>) {
    let _ = stop.changed().await;
}

/// Tokio's timer wheel works in milliseconds.
const TIMER_RESOLUTION: Duration = Duration::from_millis(1);

/// Move `sleep` to `target`, unless it already fires within the timer's
/// resolution of it. Back-to-back requests on a connection renew the same
/// deadline every few microseconds, and each reset takes the timer's lock and
/// rewrites its wheel. The comparison is with the deadline the timer holds, so
/// skipped renewals never add up: it fires at most one resolution early.
fn reset_coarse(sleep: Pin<&mut Sleep>, target: Instant) {
    if sleep.is_elapsed() || target.saturating_duration_since(sleep.deadline()) >= TIMER_RESOLUTION
    {
        sleep.reset(target);
    }
}

/// Read and parse the next request head, enforcing the header deadline.
async fn read_head(
    stream: &mut (impl AsyncRead + AsyncWrite + Unpin),
    buffer: &mut BytesMut,
    config: &Config,
    deadline: &mut Pin<Box<Sleep>>,
    mut stopping: Pin<&mut impl Future<Output = ()>>,
    waiting_since: Option<std::time::Instant>,
    host: &mut CheckedHost,
) -> Head {
    // Restore room for the next small head before it owns shared header bytes.
    if buffer.is_empty() && buffer.capacity() < READ_INITIAL_CAPACITY {
        let _ = buffer.try_reclaim(READ_INITIAL_CAPACITY);
    }
    // Like hyper, the header deadline runs from when the server starts waiting
    // for a head, which includes idle keep-alive time. `waiting_since` is that
    // moment when the caller already holds a reading of it.
    let since = waiting_since.map_or_else(Instant::now, Instant::from_std);
    reset_coarse(deadline.as_mut(), since + config.header_timeout);
    loop {
        // The deadline bounds the whole head, so check it before accepting any
        // more input: a peer that keeps the socket readable (for example with
        // endless blank lines) must not outrun it.
        if deadline.is_elapsed() {
            return Head::Failed;
        }
        // Tolerate empty lines before a request line (RFC 9112 section 2.2).
        while buffer.starts_with(b"\r\n") {
            buffer.advance(2);
        }
        if buffer.first() == Some(&b'\n') {
            buffer.advance(1);
            continue;
        }
        if !buffer.is_empty() {
            let unparsed = buffer.len();
            match parse_head(buffer, config, host) {
                Ok(Some(parsed)) => return Head::Request(parsed),
                Ok(None) => {
                    if buffer.len() >= config.max_header_size {
                        let _ =
                            write_error(stream, StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE).await;
                        return Head::Failed;
                    }
                }
                Err(status) => {
                    // Bytes whose request line names no HTTP version are
                    // another protocol (such as a bad HTTP/2 preface on an
                    // auto-detecting port): an HTTP answer would only be
                    // misread, so the connection is closed instead. A head
                    // refused after it was scanned is already off the buffer:
                    // its request line was HTTP, and what remains is its body.
                    if buffer.len() < unparsed || names_http_version(buffer) {
                        let _ = write_error(stream, status).await;
                    }
                    return Head::Failed;
                }
            }
        }
        let idle = buffer.is_empty();
        ensure_read_space(buffer);
        // Input is polled before the deadline, so a connection with a request
        // ready never polls its timer. That is safe because the timer was
        // armed (registered) in `serve`, so it fires and is observed by the
        // `is_elapsed` check at the top of the loop on the next pass: a peer
        // that keeps the socket readable is cut off within the header timeout
        // plus the timer's one millisecond resolution. This order only
        // decides a tie between the deadline firing and bytes arriving in the
        // same wakeup.
        tokio::select! {
            biased;
            read = stream.read_buf(buffer) => match read {
                Ok(0) => return if idle { Head::Closed } else {
                    // EOF in the middle of a head is a parse failure.
                    let _ = write_error(stream, StatusCode::BAD_REQUEST).await;
                    Head::Failed
                },
                Ok(_) => {}
                Err(_) => return Head::Failed,
            },
            _ = deadline.as_mut() => {
                // Hyper closes without a response when the header deadline passes.
                return Head::Failed;
            }
            _ = stopping.as_mut(), if idle => return Head::Stopped,
        }
    }
}

/// Parse a complete head from the front of `buffer`, consuming it.
///
/// Returns `Ok(None)` when more bytes are needed, or the status of the
/// automatic error response hyper sends for the same failure.
fn parse_head(
    buffer: &mut BytesMut,
    config: &Config,
    host: &mut CheckedHost,
) -> Result<Option<Box<Parsed>>, StatusCode> {
    // Header slots live on the stack for the usual limit; larger limits spill.
    const STACK_HEADERS: usize = 128;
    let mut offsets = Offsets::new();
    if config.max_headers <= STACK_HEADERS {
        let scanned = {
            let mut slots =
                [const { MaybeUninit::<httparse::Header<'_>>::uninit() }; STACK_HEADERS];
            scan(
                &buffer[..],
                config,
                &mut slots[..config.max_headers],
                &mut offsets,
            )?
        };
        scanned
            .map(|scanned| build(buffer, scanned, &offsets, host))
            .transpose()
    } else {
        let scanned = {
            let mut slots: Vec<MaybeUninit<httparse::Header<'_>>> = (0..config.max_headers)
                .map(|_| MaybeUninit::uninit())
                .collect();
            scan(&buffer[..], config, &mut slots, &mut offsets)?
        };
        scanned
            .map(|scanned| build(buffer, scanned, &offsets, host))
            .transpose()
    }
}

/// Whether a request line that failed to parse still names an HTTP version
/// (or is too short to say), so an HTTP error response is meaningful.
fn names_http_version(buffer: &[u8]) -> bool {
    let line = buffer.split(|&byte| byte == b'\n').next().unwrap_or(buffer);
    let line = line.strip_suffix(b"\r").unwrap_or(line);
    let mut tokens = line
        .split(|&byte| byte == b' ')
        .filter(|token| !token.is_empty());
    match (tokens.next(), tokens.next(), tokens.next()) {
        (Some(_), Some(_), Some(version)) => version.starts_with(b"HTTP/"),
        _ => true,
    }
}

/// The last `Host` value of a connection that `transport::host_valid`
/// accepted. A client repeats the header on every request of a connection, so
/// the next one is usually accepted by comparing it with this copy, which is
/// the verdict a fresh check gives the same bytes. It is a copy because the
/// header's own bytes would keep the head they came with shared.
pub(crate) struct CheckedHost {
    bytes: [u8; Self::CAPACITY],
    /// Zero until a value is kept; an empty value is never valid.
    length: u8,
}

impl Default for CheckedHost {
    fn default() -> Self {
        Self {
            bytes: [0; Self::CAPACITY],
            length: 0,
        }
    }
}

impl CheckedHost {
    /// A longer value is checked every time.
    const CAPACITY: usize = 63;

    /// Whether `value` is a valid `Host` value (`transport::host_valid`).
    fn accepts(&mut self, value: &HeaderValue) -> bool {
        let bytes = value.as_bytes();
        if self.length != 0 && bytes == &self.bytes[..usize::from(self.length)] {
            return true;
        }
        let valid = crate::transport::host_valid(value);
        if valid && bytes.len() <= Self::CAPACITY {
            self.bytes[..bytes.len()].copy_from_slice(bytes);
            self.length = bytes.len() as u8;
        }
        valid
    }
}

/// Byte offsets of a parsed head, so it can be split off the buffer zero-copy.
struct Scanned {
    length: usize,
    method: Method,
    path: (usize, usize),
    version: Version,
}

/// Where each header of a scanned head lies in it: the start and end of its
/// name, then of its value. The first few are kept in place, so a head with
/// the usual number of headers allocates nothing for them.
struct Offsets {
    inline: [[usize; 4]; Self::INLINE],
    /// The headers after the inline ones.
    more: Vec<[usize; 4]>,
    length: usize,
}

impl Offsets {
    const INLINE: usize = 16;

    fn new() -> Self {
        Self {
            inline: [[0; 4]; Self::INLINE],
            more: Vec::new(),
            length: 0,
        }
    }

    fn push(&mut self, header: [usize; 4]) {
        match self.inline.get_mut(self.length) {
            Some(slot) => *slot = header,
            None => self.more.push(header),
        }
        self.length += 1;
    }

    fn len(&self) -> usize {
        self.length
    }

    /// The headers, in the order they were pushed.
    fn iter(&self) -> impl Iterator<Item = [usize; 4]> + '_ {
        self.inline[..self.length.min(Self::INLINE)]
            .iter()
            .chain(&self.more)
            .copied()
    }
}

fn scan<'b>(
    bytes: &'b [u8],
    config: &Config,
    slots: &mut [MaybeUninit<httparse::Header<'b>>],
    offsets: &mut Offsets,
) -> Result<Option<Scanned>, StatusCode> {
    let (length, method, path, version) = {
        let mut request = httparse::Request::new(&mut []);
        let length = match request.parse_with_uninit_headers(bytes, slots) {
            Ok(httparse::Status::Complete(length)) => length,
            Ok(httparse::Status::Partial) => return Ok(None),
            Err(httparse::Error::TooManyHeaders) => {
                return Err(StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE);
            }
            Err(_) => return Err(StatusCode::BAD_REQUEST),
        };
        if length > config.max_header_size {
            return Err(StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE);
        }
        offsets
            .more
            .reserve(request.headers.len().saturating_sub(Offsets::INLINE));
        let base = bytes.as_ptr() as usize;
        let offset = |slice: &[u8]| slice.as_ptr() as usize - base;
        for item in request.headers.iter() {
            let name = offset(item.name.as_bytes());
            let value = offset(item.value);
            offsets.push([
                name,
                name + item.name.len(),
                value,
                value + item.value.len(),
            ]);
        }
        let method = Method::from_bytes(request.method.unwrap_or("").as_bytes())
            .map_err(|_| StatusCode::BAD_REQUEST)?;
        let path = request.path.unwrap_or("");
        let path = (
            offset(path.as_bytes()),
            offset(path.as_bytes()) + path.len(),
        );
        let version = if request.version == Some(1) {
            Version::HTTP_11
        } else {
            Version::HTTP_10
        };
        (length, method, path, version)
    };
    Ok(Some(Scanned {
        length,
        method,
        path,
        version,
    }))
}

fn build(
    buffer: &mut BytesMut,
    scanned: Scanned,
    offsets: &Offsets,
    host: &mut CheckedHost,
) -> Result<Box<Parsed>, StatusCode> {
    let Scanned {
        length,
        method,
        path,
        version,
    } = scanned;
    let head = buffer.split_to(length).freeze();
    if path.1 - path.0 > MAX_URI_LENGTH {
        return Err(StatusCode::URI_TOO_LONG);
    }
    let uri =
        Uri::from_maybe_shared(head.slice(path.0..path.1)).map_err(|_| StatusCode::BAD_REQUEST)?;
    let http11 = version == Version::HTTP_11;
    let mut keep_alive = http11;
    let mut saw_close = false;
    let mut framing = Framing::Empty;
    let mut content_length: Option<u64> = None;
    let mut has_length = false;
    let mut has_transfer_encoding = false;
    let mut chunked = false;
    let mut expect_continue = false;
    let mut upgrade = method == Method::CONNECT;
    // What the transport's header checks would find, counted in this pass:
    // `head_checked` is set only when all of them would pass, so any other
    // head still reaches `protocol_rejection` in full and is answered as before.
    let mut hosts = 0usize;
    let mut host_valid = false;
    let mut transfers = 0usize;
    let mut transfer_plain = false;
    let mut content_types = 0usize;
    let mut content_type_valid = false;
    // The map is filled in place: built separately, it would be moved into
    // the request and the request's empty map dropped. One spare slot: the
    // router adds `x-request-id`, and a full map would reallocate for it.
    let mut request = Request::new(Body::empty());
    let headers = request.headers_mut();
    headers.reserve(offsets.len() + 1);
    for [name_start, name_end, value_start, value_end] in offsets.iter() {
        let name = &head[name_start..name_end];
        let name = match common_name(name) {
            Some(name) => name,
            None => HeaderName::from_bytes(name).map_err(|_| StatusCode::BAD_REQUEST)?,
        };
        let value = HeaderValue::from_maybe_shared(head.slice(value_start..value_end))
            .map_err(|_| StatusCode::BAD_REQUEST)?;
        match name {
            header::TRANSFER_ENCODING => {
                if !http11 {
                    return Err(StatusCode::BAD_REQUEST);
                }
                // A message with both framings is a request-smuggling vector;
                // refuse it outright rather than pick one.
                if has_length {
                    return Err(StatusCode::BAD_REQUEST);
                }
                has_transfer_encoding = true;
                transfers += 1;
                transfer_plain = value
                    .to_str()
                    .is_ok_and(|value| value.trim().eq_ignore_ascii_case("chunked"));
                chunked = is_chunked(&value);
                framing = if chunked {
                    Framing::Chunked
                } else {
                    Framing::Empty
                };
            }
            header::CONTENT_LENGTH => {
                if has_transfer_encoding {
                    return Err(StatusCode::BAD_REQUEST);
                }
                has_length = true;
                let length = parse_content_length(&value).ok_or(StatusCode::BAD_REQUEST)?;
                if let Some(previous) = content_length {
                    if previous != length {
                        return Err(StatusCode::BAD_REQUEST);
                    }
                    continue;
                }
                content_length = Some(length);
                framing = if length == 0 {
                    Framing::Empty
                } else {
                    Framing::Length(length)
                };
            }
            header::CONNECTION => {
                if saw_close || has_token(&value, "close") {
                    saw_close = true;
                    keep_alive = false;
                } else if !keep_alive {
                    keep_alive = has_token(&value, "keep-alive");
                }
            }
            header::EXPECT => {
                expect_continue = value.as_bytes().eq_ignore_ascii_case(b"100-continue");
            }
            header::UPGRADE => upgrade = http11,
            header::HOST => {
                hosts += 1;
                if hosts == 1 {
                    host_valid = host.accepts(&value);
                }
            }
            header::CONTENT_TYPE => {
                content_types += 1;
                if content_types == 1 {
                    content_type_valid = crate::transport::media_type_valid(value.as_bytes());
                }
            }
            _ => {}
        }
        headers.append(name, value);
    }
    if has_transfer_encoding && !chunked {
        return Err(StatusCode::BAD_REQUEST);
    }
    // A Transfer-Encoding together with a Content-Length never gets here (the
    // loop refuses it in either order), so only the rest is left to count.
    let head_checked = (hosts == 1 && host_valid || hosts == 0 && !http11)
        && (transfers == 0 || transfers == 1 && transfer_plain)
        && (content_types == 0 || content_types == 1 && content_type_valid);
    *request.method_mut() = method;
    *request.uri_mut() = uri;
    *request.version_mut() = version;
    Ok(Box::new(Parsed {
        request,
        framing,
        head_checked,
        keep_alive: keep_alive && !upgrade,
        expect_continue: expect_continue && http11,
        upgrade: upgrade.then_some(head),
        received: std::time::Instant::now(),
    }))
}

/// The header names clients send most, in any letter case (lowercase from
/// HTTP/2-era clients and many proxies, `Title-Case` from curl, browsers and
/// most HTTP/1.1 libraries), resolved by comparing a few machine words
/// instead of the lowercase copy and full match `HeaderName::from_bytes`
/// makes. A hit is exactly the name `from_bytes` returns; `None` defers to it.
fn common_name(name: &[u8]) -> Option<HeaderName> {
    // Bit 5 set turns a first letter into its lowercase form. Whatever else
    // it maps onto one of these letters fails the full comparison below.
    let (spelling, candidate): (&[u8], _) = match (name.len(), name.first()? | 0x20) {
        (4, b'h') => (b"host", header::HOST),
        (6, b'a') => (b"accept", header::ACCEPT),
        (6, b'c') => (b"cookie", header::COOKIE),
        (6, b'e') => (b"expect", header::EXPECT),
        (6, b'o') => (b"origin", header::ORIGIN),
        (7, b'r') => (b"referer", header::REFERER),
        (7, b'u') => (b"upgrade", header::UPGRADE),
        (10, b'c') => (b"connection", header::CONNECTION),
        (10, b'u') => (b"user-agent", header::USER_AGENT),
        (12, b'c') => (b"content-type", header::CONTENT_TYPE),
        (13, b'a') => (b"authorization", header::AUTHORIZATION),
        (13, b'c') => (b"cache-control", header::CACHE_CONTROL),
        (14, b'c') => (b"content-length", header::CONTENT_LENGTH),
        (15, b'a') if name[7] | 0x20 == b'e' => (b"accept-encoding", header::ACCEPT_ENCODING),
        (15, b'a') => (b"accept-language", header::ACCEPT_LANGUAGE),
        (17, b't') => (b"transfer-encoding", header::TRANSFER_ENCODING),
        _ => return None,
    };
    spells(name, spelling).then_some(candidate)
}

/// Whether `name` is `lower` in any ASCII letter case, which is when
/// `HeaderName::from_bytes` lowercases `name` to it. `lower` is at least four
/// lowercase letters and hyphens, and as long as `name`.
///
/// The names are compared a word at a time, the last word overlapping the one
/// before it, rather than byte by byte.
fn spells(name: &[u8], lower: &[u8]) -> bool {
    /// Whether every byte of `name` is the byte of `lower` in its place or,
    /// under a letter, that letter's uppercase form.
    fn folds(name: u64, lower: u64) -> bool {
        // A lowercase letter has bit 6 set and a hyphen has not, so this is
        // 0x20, the bit a letter's two cases differ in, under each letter
        // and zero under each hyphen.
        let cased = (lower & 0x4040_4040_4040_4040) >> 1;
        (name ^ lower) & !cased == 0
    }
    let length = lower.len();
    if name.len() != length || length < 4 {
        return false;
    }
    if length < 8 {
        let half = |bytes: &[u8], at: usize| {
            u64::from(u32::from_le_bytes(bytes[at..at + 4].try_into().unwrap()))
        };
        return folds(half(name, 0), half(lower, 0))
            && folds(half(name, length - 4), half(lower, length - 4));
    }
    let word = |bytes: &[u8], at: usize| u64::from_le_bytes(bytes[at..at + 8].try_into().unwrap());
    let mut at = 0;
    while at + 8 < length {
        if !folds(word(name, at), word(lower, at)) {
            return false;
        }
        at += 8;
    }
    folds(word(name, length - 8), word(lower, length - 8))
}

/// Hyper's own request-target ceiling, applied before the configured one.
const MAX_URI_LENGTH: usize = (u16::MAX - 1) as usize;

fn is_chunked(value: &HeaderValue) -> bool {
    // `chunked` must be the final coding.
    value
        .to_str()
        .ok()
        .and_then(|text| text.rsplit(',').next())
        .is_some_and(|last| last.trim().eq_ignore_ascii_case("chunked"))
}

fn has_token(value: &HeaderValue, token: &str) -> bool {
    value.to_str().is_ok_and(|text| {
        text.split(',')
            .any(|item| item.trim().eq_ignore_ascii_case(token))
    })
}

fn parse_content_length(value: &HeaderValue) -> Option<u64> {
    // Hyper accepts a comma-separated list of identical values.
    let mut result = None;
    for item in value.to_str().ok()?.split(',') {
        let item = item.trim();
        if item.is_empty() || !item.bytes().all(|byte| byte.is_ascii_digit()) {
            return None;
        }
        let length: u64 = item.parse().ok()?;
        if result.is_some_and(|previous| previous != length) {
            return None;
        }
        result = Some(length);
    }
    result
}

/// Run one request through the application and write its response.
///
/// The head stays boxed until here: moved out in `serve`, the request would
/// be copied once more on its way in.
#[allow(clippy::too_many_arguments)]
async fn exchange(
    stream: &mut SendDeadline<impl AsyncRead + AsyncWrite + Unpin>,
    buffer: &mut BytesMut,
    app: &crate::transport::ProtocolChecked,
    peer: SocketAddr,
    parsed: Box<Parsed>,
    keep_alive: bool,
    read_limit: usize,
    out: &mut Vec<u8>,
) -> io::Result<Next> {
    let Parsed {
        mut request,
        framing,
        expect_continue,
        head_checked,
        received,
        ..
    } = *parsed;
    let method = request.method().clone();
    let version = request.version();
    // The peer travels as an argument: an extension would allocate a map.
    let peer = Some(peer);
    // Headers the controls leave for this writer instead of the map.
    let mut direct = DirectHeaders {
        head_checked,
        received: Some(received),
        ..DirectHeaders::default()
    };
    let mut body_complete = framing == Framing::Empty;
    // The application answered while the body was still arriving.
    let mut unread = false;
    // A body that arrived with its head needs neither channel nor pump.
    let ready = match framing {
        Framing::Length(length) if length > 0 && buffer.len() as u64 >= length => {
            Some(length as usize)
        }
        _ => None,
    };
    let response = if let Some(length) = ready {
        let consumed = Arc::new(AtomicBool::new(false));
        // One copy out of the read buffer; any pipelined bytes stay in it.
        let data = Bytes::copy_from_slice(&buffer[..length]);
        buffer.advance(length);
        *request.body_mut() = Body::new(ReadyBody {
            data: Some(data),
            consumed: consumed.clone(),
        });
        let mut call = std::pin::pin!(app.call(request, peer, Some(&mut direct)));
        let response = watch_peer(call.as_mut(), stream, buffer, read_limit).await?;
        // As with a streamed body, the connection is reused only when the
        // application took the whole body. Deliberate: the bytes are already
        // out of the read buffer, so an early error response (401, 404, 415)
        // could keep the connection, but it closes as main's streamed path
        // does, so the two body paths behave the same.
        body_complete = consumed.load(Ordering::Relaxed);
        response
    } else if framing == Framing::Empty {
        // Pinned on this branch's stack rather than boxed, so it is not
        // allocated per request, and made where it is pinned: `tokio::pin!`
        // on a variable moves the future, copying all of it.
        let mut call = std::pin::pin!(app.call(request, peer, Some(&mut direct)));
        watch_peer(call.as_mut(), stream, buffer, read_limit).await?
    } else {
        let (sender, receiver) = mpsc::channel(1);
        let (demand_sender, demand_receiver) = mpsc::channel::<()>(1);
        let size = match framing {
            Framing::Length(length) => Some(length),
            _ => None,
        };
        let body = Body::new(StreamedBody {
            receiver,
            demand: demand_sender,
            size,
            done: false,
        });
        *request.body_mut() = body;
        let mut call = std::pin::pin!(app.call(request, peer, Some(&mut direct)));
        let early = {
            let pump = pump_body(
                stream,
                buffer,
                framing,
                sender,
                demand_receiver,
                expect_continue,
            );
            tokio::pin!(pump);
            tokio::select! {
                biased;
                response = &mut call => Some(response),
                finished = &mut pump => {
                    body_complete = finished;
                    None
                }
            }
        };
        match early {
            Some(response) => {
                unread = true;
                response
            }
            // The body was read in full: watch for the peer leaving while the
            // application works, as hyper does.
            None if body_complete => watch_peer(call.as_mut(), stream, buffer, read_limit).await?,
            None => call.await,
        }
    };
    let keep_alive = keep_alive && body_complete;
    let response = match direct.fast.take() {
        Some(json) if version == Version::HTTP_11 && !unread => {
            return write_json(stream, json, &direct, keep_alive, out).await;
        }
        // HTTP/1.0 needs its own version and connection-header handling.
        Some(json) => json.into_response(),
        None => response,
    };
    let next = write_response(stream, response, &direct, &method, version, keep_alive, out).await?;
    if unread {
        // Answered with the body unread, so the connection closes: say so,
        // then read what the client is still sending before letting go.
        let _ = stream.shutdown().await;
        Box::pin(linger_body(stream)).await;
    }
    Ok(next)
}

/// Write an owned JSON result on an HTTP/1.1 connection, as
/// `write_parts` writes the response `JsonReply::into_response` builds.
async fn write_json(
    stream: &mut SendDeadline<impl AsyncRead + AsyncWrite + Unpin>,
    mut json: crate::bridge::JsonReply,
    direct: &DirectHeaders,
    keep_alive: bool,
    out: &mut Vec<u8>,
) -> io::Result<Next> {
    stream.reset_rate();
    let status = json.status;
    let headers = json.headers.take();
    let after = json.after.take();
    // The permit stays with the body until it is on the socket.
    let (body, _permit) = json.into_body();
    let inline = body.len() <= JSON_REPLY_COPY_LIMIT;
    out.clear();
    out.reserve(256 + if inline { body.len() } else { 0 });
    write_status(out, Version::HTTP_11, status);
    match headers {
        None => out.extend_from_slice(b"content-type: application/json\r\n"),
        // As `write_parts` writes them: in the map's order, ours replacing
        // the application's (`bridge::plain_json_envelope` admits no framing
        // or Date header).
        Some(headers) => {
            for (name, value) in headers.iter() {
                if direct.replaces(name) {
                    continue;
                }
                out.extend_from_slice(name.as_str().as_bytes());
                out.extend_from_slice(b": ");
                out.extend_from_slice(value.as_bytes());
                out.extend_from_slice(b"\r\n");
            }
        }
    }
    if !keep_alive {
        out.extend_from_slice(b"connection: close\r\n");
    }
    direct.write(out);
    out.extend_from_slice(b"content-length: ");
    out.extend_from_slice(itoa::Buffer::new().format(body.len()).as_bytes());
    out.extend_from_slice(b"\r\n");
    let date_read = write_date(out);
    out.extend_from_slice(b"\r\n");
    let mut stalled = false;
    if inline {
        out.extend_from_slice(&body);
        prompt(stream.write_all(out), &mut stalled).await?;
    } else {
        let mut chained = Buf::chain(&out[..], &body[..]);
        prompt(stream.write_all_buf(&mut chained), &mut stalled).await?;
    }
    // TLS can accept all plaintext while ciphertext is still waiting to
    // leave. Reading the next request will not drain that buffer.
    prompt(stream.flush(), &mut stalled).await?;
    stream.reset_rate();
    // As in `write_parts`: a reply written without waiting leaves its clock
    // reading for the next header wait.
    WRITTEN_AT.set((!stalled).then_some(date_read));
    if let Some(after) = after {
        after.finish(true);
    }
    Ok(if keep_alive {
        Next::KeepAlive
    } else {
        Next::Close
    })
}

/// Await the application's response while reading ahead on the connection.
///
/// Bytes of a pipelined next request are buffered (up to `limit`), and a peer
/// that closes or resets the connection cancels the application by dropping
/// its future, so abandoned requests stop work instead of running on.
async fn watch_peer<F: std::future::Future<Output = Response<Body>>>(
    mut call: Pin<&mut F>,
    stream: &mut (impl AsyncRead + AsyncWrite + Unpin),
    buffer: &mut BytesMut,
    limit: usize,
) -> io::Result<Response<Body>> {
    loop {
        let can_read = buffer.len() < limit;
        tokio::select! {
            biased;
            response = &mut call => return Ok(response),
            read = async {
                if buffer.capacity() == buffer.len() {
                    ensure_read_space(buffer);
                }
                stream.read_buf(buffer).await
            }, if can_read => match read {
                Ok(0) => return Err(io::ErrorKind::ConnectionAborted.into()),
                Ok(_) => {}
                Err(error) => return Err(error),
            },
        }
    }
}

/// Frame the request body from the connection into the application's body.
///
/// Reads nothing until the application asks for body data, then forwards one
/// frame per request, so request bytes are only buffered on demand (and the
/// `100 Continue` interim response is only sent when the body is wanted).
/// Returns true when the whole body was framed successfully.
async fn pump_body(
    stream: &mut (impl AsyncRead + AsyncWrite + Unpin),
    buffer: &mut BytesMut,
    framing: Framing,
    sender: mpsc::Sender<io::Result<Bytes>>,
    mut demand: mpsc::Receiver<()>,
    expect_continue: bool,
) -> bool {
    if demand.recv().await.is_none() {
        return false;
    }
    if expect_continue
        && buffer.is_empty()
        && (stream
            .write_all(b"HTTP/1.1 100 Continue\r\n\r\n")
            .await
            .is_err()
            || stream.flush().await.is_err())
    {
        return false;
    }
    let mut decoder = match framing {
        Framing::Length(length) => Decoder::Length(length),
        Framing::Chunked => Decoder::Chunked(ChunkState::Size),
        Framing::Empty => return true,
    };
    loop {
        match decoder.decode(buffer) {
            Ok(Some(data)) => {
                if sender.send(Ok(data)).await.is_err() {
                    return false;
                }
                if decoder.finished() {
                    return true;
                }
                if demand.recv().await.is_none() {
                    return false;
                }
                continue;
            }
            Ok(None) if decoder.finished() => {
                // Chunked bodies end with an empty last chunk and no data.
                drop(sender);
                return true;
            }
            Ok(None) => {}
            Err(error) => {
                let _ = sender.send(Err(error)).await;
                return false;
            }
        }
        ensure_read_space(buffer);
        match stream.read_buf(buffer).await {
            Ok(0) => {
                let _ = sender
                    .send(Err(io::Error::new(
                        io::ErrorKind::UnexpectedEof,
                        "request body ended early",
                    )))
                    .await;
                return false;
            }
            Ok(_) => {}
            Err(error) => {
                let _ = sender.send(Err(error)).await;
                return false;
            }
        }
    }
}

enum Decoder {
    Length(u64),
    Chunked(ChunkState),
}

#[derive(Clone, Copy)]
enum ChunkState {
    Size,
    Data(u64),
    DataEnd,
    Trailers(usize),
    Done,
}

fn invalid(detail: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, detail)
}

impl Decoder {
    fn finished(&self) -> bool {
        matches!(
            self,
            Decoder::Length(0) | Decoder::Chunked(ChunkState::Done)
        )
    }

    /// Take the next body frame available in `buffer`, if any.
    fn decode(&mut self, buffer: &mut BytesMut) -> io::Result<Option<Bytes>> {
        match self {
            Decoder::Length(remaining) => {
                if *remaining == 0 || buffer.is_empty() {
                    return Ok(None);
                }
                let take = (*remaining).min(buffer.len() as u64) as usize;
                *remaining -= take as u64;
                Ok(Some(buffer.split_to(take).freeze()))
            }
            Decoder::Chunked(state) => loop {
                match *state {
                    ChunkState::Size => {
                        let Some(end) = find_line(buffer) else {
                            if buffer.len() > MAX_CHUNK_LINE {
                                return Err(invalid("chunk size line too long"));
                            }
                            return Ok(None);
                        };
                        if end > MAX_CHUNK_LINE {
                            return Err(invalid("chunk size line too long"));
                        }
                        let line = buffer.split_to(end + 1);
                        let size = parse_chunk_size(&line)?;
                        *state = if size == 0 {
                            ChunkState::Trailers(0)
                        } else {
                            ChunkState::Data(size)
                        };
                    }
                    ChunkState::Data(remaining) => {
                        if buffer.is_empty() {
                            return Ok(None);
                        }
                        let take = remaining.min(buffer.len() as u64) as usize;
                        let left = remaining - take as u64;
                        *state = if left == 0 {
                            ChunkState::DataEnd
                        } else {
                            ChunkState::Data(left)
                        };
                        return Ok(Some(buffer.split_to(take).freeze()));
                    }
                    ChunkState::DataEnd => {
                        if buffer.len() < 2 {
                            if buffer.first().is_some_and(|byte| *byte != b'\r') {
                                return Err(invalid("chunk data not followed by CRLF"));
                            }
                            return Ok(None);
                        }
                        if &buffer[..2] != b"\r\n" {
                            return Err(invalid("chunk data not followed by CRLF"));
                        }
                        buffer.advance(2);
                        *state = ChunkState::Size;
                    }
                    ChunkState::Trailers(seen) => {
                        let Some(end) = find_line(buffer) else {
                            if seen + buffer.len() > MAX_CHUNK_LINE {
                                return Err(invalid("chunked trailers too large"));
                            }
                            return Ok(None);
                        };
                        if seen + end > MAX_CHUNK_LINE {
                            return Err(invalid("chunked trailers too large"));
                        }
                        let line = buffer.split_to(end + 1);
                        // Trailer fields are read and discarded; an empty line ends them.
                        if line.as_ref() == b"\r\n" {
                            *state = ChunkState::Done;
                            return Ok(None);
                        }
                        if !line.ends_with(b"\r\n")
                            || !line.contains(&b':')
                            || has_control(&line[..line.len() - 2])
                        {
                            return Err(invalid("invalid chunked trailer"));
                        }
                        *state = ChunkState::Trailers(seen + line.len());
                    }
                    ChunkState::Done => return Ok(None),
                }
            },
        }
    }
}

/// Whether `bytes` holds a control character other than horizontal tab.
fn has_control(bytes: &[u8]) -> bool {
    bytes
        .iter()
        .any(|&byte| (byte < 0x20 && byte != b'\t') || byte == 0x7f)
}

fn find_line(buffer: &[u8]) -> Option<usize> {
    buffer.iter().position(|byte| *byte == b'\n')
}

fn parse_chunk_size(line: &[u8]) -> io::Result<u64> {
    let line = line
        .strip_suffix(b"\r\n")
        .ok_or_else(|| invalid("chunk size line must end with CRLF"))?;
    // A bare CR (or any other control byte) in an extension is a line end
    // to some intermediaries and not to others, so it is refused rather
    // than ignored with the rest of the extension.
    if has_control(line) {
        return Err(invalid("control character in chunk size line"));
    }
    // Extensions after ';' are permitted and ignored.
    let size = line.split(|byte| *byte == b';').next().unwrap_or(b"");
    let size = size.strip_suffix(b" ").unwrap_or(size);
    if size.is_empty() || size.len() > 16 {
        return Err(invalid("invalid chunk size"));
    }
    let mut value: u64 = 0;
    for &byte in size {
        let digit = match byte {
            b'0'..=b'9' => byte - b'0',
            b'a'..=b'f' => byte - b'a' + 10,
            b'A'..=b'F' => byte - b'A' + 10,
            _ => return Err(invalid("invalid chunk size")),
        };
        value = value
            .checked_mul(16)
            .and_then(|value| value.checked_add(u64::from(digit)))
            .ok_or_else(|| invalid("chunk size overflow"))?;
    }
    Ok(value)
}

/// A request body that was already in the read buffer: one frame, no channel.
struct ReadyBody {
    data: Option<Bytes>,
    /// Set once the frame is taken, which is what a streamed body's pump
    /// finishing means for keeping the connection alive.
    consumed: Arc<AtomicBool>,
}

impl http_body::Body for ReadyBody {
    type Data = Bytes;
    type Error = io::Error;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        _: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, io::Error>>> {
        match self.data.take() {
            Some(data) => {
                self.consumed.store(true, Ordering::Relaxed);
                Poll::Ready(Some(Ok(Frame::data(data))))
            }
            None => Poll::Ready(None),
        }
    }

    fn is_end_stream(&self) -> bool {
        self.data.is_none()
    }

    fn size_hint(&self) -> SizeHint {
        SizeHint::with_exact(self.data.as_ref().map_or(0, |data| data.len() as u64))
    }
}

/// Request body handed to the application; frames arrive from [`pump_body`].
struct StreamedBody {
    receiver: mpsc::Receiver<io::Result<Bytes>>,
    demand: mpsc::Sender<()>,
    size: Option<u64>,
    done: bool,
}

impl http_body::Body for StreamedBody {
    type Data = Bytes;
    type Error = io::Error;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, io::Error>>> {
        if self.done {
            return Poll::Ready(None);
        }
        // Ask the connection for the next frame; at most one request is queued.
        let _ = self.demand.try_send(());
        match self.receiver.poll_recv(context) {
            Poll::Ready(Some(Ok(data))) => Poll::Ready(Some(Ok(Frame::data(data)))),
            Poll::Ready(Some(Err(error))) => {
                self.done = true;
                Poll::Ready(Some(Err(error)))
            }
            Poll::Ready(None) => {
                self.done = true;
                Poll::Ready(None)
            }
            Poll::Pending => Poll::Pending,
        }
    }

    fn size_hint(&self) -> SizeHint {
        match self.size {
            Some(size) => SizeHint::with_exact(size),
            None => SizeHint::default(),
        }
    }
}

// ---------------------------------------------------------------------------
// Responses
// ---------------------------------------------------------------------------

/// The formatted `Date` value for one wall-clock second, with the monotonic
/// window in which it is current.
struct DateCache {
    text: [u8; 29],
    from: std::time::Instant,
    until: std::time::Instant,
}

impl DateCache {
    /// The cache for the second containing `wall`, read at monotonic `now`.
    fn new(now: std::time::Instant, wall: SystemTime) -> Self {
        let since_epoch = wall
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap_or_default();
        let into_second = Duration::from_nanos(u64::from(since_epoch.subsec_nanos()));
        let from = now.checked_sub(into_second).unwrap_or(now);
        let mut text = [0; 29];
        text.copy_from_slice(httpdate::fmt_http_date(wall).as_bytes());
        Self {
            text,
            from,
            until: from + Duration::from_secs(1),
        }
    }
}

/// The `Date` value at monotonic `now`. The wall clock is read, and the value
/// formatted, only when `now` leaves the second the cache was made for, so
/// responses within a second cost one clock reading (`now`) and a comparison.
/// The window is measured on the monotonic clock, so a step of the wall clock
/// shows in the header at most one second late.
fn date_at(
    cache: &mut Option<DateCache>,
    now: std::time::Instant,
    wall: impl FnOnce() -> SystemTime,
) -> [u8; 29] {
    match cache {
        Some(current) if current.from <= now && now < current.until => current.text,
        _ => cache.insert(DateCache::new(now, wall())).text,
    }
}

thread_local! {
    static DATE: RefCell<Option<DateCache>> = const { RefCell::new(None) };
}

thread_local! {
    /// The clock reading a response's `Date` was made at, left by a response
    /// that was written without ever waiting, for the connection's next head
    /// wait to start from (see `write_parts`). Taken by `serve` right after
    /// the exchange, so it never outlives the response that set it.
    static WRITTEN_AT: Cell<Option<std::time::Instant>> = const { Cell::new(None) };
}

/// Write the `Date` header, returning the clock reading it was derived from.
fn write_date(out: &mut Vec<u8>) -> std::time::Instant {
    let now = std::time::Instant::now();
    let text = DATE.with(|cache| date_at(&mut cache.borrow_mut(), now, SystemTime::now));
    out.extend_from_slice(b"date: ");
    out.extend_from_slice(&text);
    out.extend_from_slice(b"\r\n");
    now
}

/// Poll `future` once; if it is not ready, note in `stalled` that the writer
/// waited, and finish it.
async fn prompt<T>(future: impl Future<Output = T>, stalled: &mut bool) -> T {
    let mut future = std::pin::pin!(future);
    match std::future::poll_fn(|cx| Poll::Ready(future.as_mut().poll(cx))).await {
        Poll::Ready(output) => output,
        Poll::Pending => {
            *stalled = true;
            future.await
        }
    }
}

async fn write_error(
    stream: &mut (impl AsyncRead + AsyncWrite + Unpin),
    status: StatusCode,
) -> io::Result<()> {
    let mut out = Vec::with_capacity(128);
    write_status(&mut out, Version::HTTP_11, status);
    out.extend_from_slice(b"connection: close\r\ncontent-length: 0\r\n");
    write_date(&mut out);
    out.extend_from_slice(b"\r\n");
    stream.write_all(&out).await?;
    stream.shutdown().await?;
    linger(stream).await;
    Ok(())
}

/// Read and discard what the client is still sending, until it closes, for
/// at most [`LINGER`] and [`LINGER_BYTES`]. A head can be refused before all
/// of it has arrived: more than the allowed headers is known as soon as they
/// are read. A socket closed with input unread, or that receives input after
/// it closed, is reset, and Windows then discards a response its client had
/// already received, so the client sees a reset where it was answered.
async fn linger(stream: &mut (impl AsyncRead + Unpin)) {
    let mut scratch = [0u8; 4096];
    let mut left = LINGER_BYTES;
    let _ = tokio::time::timeout(LINGER, async {
        while left > 0 {
            match stream.read(&mut scratch).await {
                Ok(0) | Err(_) => return,
                Ok(read) => left = left.saturating_sub(read),
            }
        }
    })
    .await;
}

/// Read and discard the request body a client is still sending after it was
/// answered (a `413` for the length it declared, a `401`), until it closes,
/// sends nothing for [`LINGER`], or [`LINGER_BODY`] has passed. Closing on
/// that input resets the connection instead, and a client still sending then
/// loses the answer: Windows discards a response already received. Unlike
/// [`linger`] there is no limit in bytes, which a client sending the body it
/// declared passes at once; nothing read is kept, and the request's
/// admission has been returned.
async fn linger_body(stream: &mut (impl AsyncRead + Unpin)) {
    let mut scratch = vec![0u8; 16 * 1024];
    let _ = tokio::time::timeout(LINGER_BODY, async {
        while let Ok(Ok(1..)) = tokio::time::timeout(LINGER, stream.read(&mut scratch)).await {}
    })
    .await;
}

fn write_status(out: &mut Vec<u8>, version: Version, status: StatusCode) {
    if version == Version::HTTP_11 && status == StatusCode::OK {
        out.extend_from_slice(b"HTTP/1.1 200 OK\r\n");
        return;
    }
    out.extend_from_slice(if version == Version::HTTP_10 {
        b"HTTP/1.0 "
    } else {
        b"HTTP/1.1 "
    });
    out.extend_from_slice(status.as_str().as_bytes());
    out.push(b' ');
    out.extend_from_slice(status.canonical_reason().unwrap_or("<none>").as_bytes());
    out.extend_from_slice(b"\r\n");
}

#[derive(PartialEq, Eq)]
enum Encoding {
    None,
    Length,
    Chunked,
    CloseDelimited,
}

async fn write_response(
    stream: &mut SendDeadline<impl AsyncRead + AsyncWrite + Unpin>,
    response: Response<Body>,
    direct: &DirectHeaders,
    method: &Method,
    request_version: Version,
    mut keep_alive: bool,
    out: &mut Vec<u8>,
) -> io::Result<Next> {
    stream.reset_rate();
    let (mut parts, body) = response.into_parts();
    let after = parts.extensions.remove::<crate::deferred::AfterResponse>();
    if parts.status == StatusCode::SWITCHING_PROTOCOLS || parts.status.is_informational() {
        // Upgrades are served by hyper; a 1xx final response is a server error,
        // as it is in hyper, with no headers.
        parts = Response::new(()).into_parts().0;
        parts.status = StatusCode::INTERNAL_SERVER_ERROR;
        keep_alive = false;
        let result = write_parts(
            stream,
            parts,
            Body::empty(),
            &DirectHeaders::default(),
            method,
            request_version,
            keep_alive,
            out,
        )
        .await;
        stream.reset_rate();
        return result;
    }
    let result = write_parts(
        stream,
        parts,
        body,
        direct,
        method,
        request_version,
        keep_alive,
        out,
    )
    .await;
    stream.reset_rate();
    if let Some(after) = after {
        after.finish(result.is_ok());
    }
    result
}

#[allow(clippy::too_many_arguments)]
async fn write_parts(
    stream: &mut SendDeadline<impl AsyncRead + AsyncWrite + Unpin>,
    mut parts: axum::http::response::Parts,
    mut body: Body,
    direct: &DirectHeaders,
    method: &Method,
    request_version: Version,
    mut keep_alive: bool,
    out: &mut Vec<u8>,
) -> io::Result<Next> {
    let status = parts.status;
    let is_head = *method == Method::HEAD;
    let connect_success = *method == Method::CONNECT && status.is_success();
    let can_chunk = !(is_head
        || connect_success
        || status.is_informational()
        || matches!(status, StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED));
    let can_have_length = !(status.is_informational()
        || connect_success
        || matches!(status, StatusCode::NO_CONTENT | StatusCode::NOT_MODIFIED));
    // HTTP/1.0 peers get an HTTP/1.0 response, kept alive only on request.
    let version = if request_version == Version::HTTP_10 {
        let response_keep_alive = parts
            .headers
            .get_all(header::CONNECTION)
            .iter()
            .any(|value| has_token(value, "keep-alive"));
        // HTTP/1.0 cannot chunk: a body of unknown length ends by closing the
        // connection, so it must not be announced as kept alive.
        if can_chunk
            && body.size_hint().exact().is_none()
            && !parts.headers.contains_key(header::CONTENT_LENGTH)
        {
            keep_alive = false;
        }
        if !response_keep_alive {
            if keep_alive {
                parts
                    .headers
                    .append(header::CONNECTION, HeaderValue::from_static("keep-alive"));
            } else {
                keep_alive = false;
            }
        }
        Version::HTTP_10
    } else {
        if !keep_alive {
            match parts.headers.get(header::CONNECTION) {
                Some(value) if has_token(value, "close") => {}
                Some(_) => {
                    parts
                        .headers
                        .append(header::CONNECTION, HeaderValue::from_static("close"));
                }
                None => {
                    parts
                        .headers
                        .insert(header::CONNECTION, HeaderValue::from_static("close"));
                }
            }
        }
        Version::HTTP_11
    };
    if parts
        .headers
        .get_all(header::CONNECTION)
        .iter()
        .any(|value| has_token(value, "close"))
    {
        keep_alive = false;
    }

    let hint = body.size_hint();
    let exact = hint.exact();
    out.clear();
    out.reserve(256 + exact.unwrap_or(0).min(64 * 1024) as usize);
    write_status(out, version, status);
    let mut wrote_length = false;
    let mut wrote_date = false;
    let mut encoding = Encoding::None;
    let mut user_length: Option<u64> = None;
    let mut name: Option<HeaderName> = None;
    for (key, value) in parts.headers.drain() {
        if let Some(key) = key {
            name = Some(key);
        }
        let name = name.as_ref().expect("header name");
        // Ours replace the application's, as `insert` would.
        if direct.replaces(name) {
            continue;
        }
        match *name {
            header::CONTENT_LENGTH => {
                if exact == Some(0) && !is_head && hint.upper() == Some(0) && body.is_end_stream() {
                    // Hyper drops a declared length when the body is empty.
                    continue;
                }
                if !can_have_length || wrote_length {
                    continue;
                }
                let Some(length) = parse_content_length(&value) else {
                    return Err(invalid("invalid response content-length"));
                };
                user_length = Some(length);
                wrote_length = true;
                encoding = Encoding::Length;
            }
            header::TRANSFER_ENCODING => {
                if version == Version::HTTP_10 || !can_chunk || wrote_length {
                    continue;
                }
                wrote_length = true;
                encoding = Encoding::Chunked;
                if !is_chunked(&value) {
                    out.extend_from_slice(b"transfer-encoding: ");
                    out.extend_from_slice(value.as_bytes());
                    out.extend_from_slice(b", chunked\r\n");
                    continue;
                }
            }
            header::DATE => wrote_date = true,
            header::TRAILER => continue,
            _ => {}
        }
        out.extend_from_slice(name.as_str().as_bytes());
        out.extend_from_slice(b": ");
        out.extend_from_slice(value.as_bytes());
        out.extend_from_slice(b"\r\n");
    }
    direct.write(out);
    if !wrote_length {
        encoding = match exact {
            Some(0) => {
                if can_have_length && !is_head {
                    out.extend_from_slice(b"content-length: 0\r\n");
                }
                Encoding::None
            }
            Some(length) => {
                if can_have_length {
                    out.extend_from_slice(b"content-length: ");
                    out.extend_from_slice(itoa::Buffer::new().format(length).as_bytes());
                    out.extend_from_slice(b"\r\n");
                    user_length = Some(length);
                    Encoding::Length
                } else {
                    Encoding::None
                }
            }
            None => {
                if version == Version::HTTP_10 || !can_chunk {
                    if can_chunk {
                        keep_alive = false;
                        Encoding::CloseDelimited
                    } else {
                        Encoding::None
                    }
                } else {
                    out.extend_from_slice(b"transfer-encoding: chunked\r\n");
                    Encoding::Chunked
                }
            }
        };
    }
    let mut date_read = None;
    if !wrote_date {
        date_read = Some(write_date(out));
    }
    out.extend_from_slice(b"\r\n");
    // Whether the writer ever had to wait; if not, `date_read` is still the
    // present moment when the response is out.
    let mut stalled = false;

    let send_body = !is_head && (can_chunk || encoding == Encoding::Length);
    if !send_body || encoding == Encoding::None {
        prompt(stream.write_all(out), &mut stalled).await?;
        prompt(stream.flush(), &mut stalled).await?;
        WRITTEN_AT.set(date_read.filter(|_| !stalled));
        return Ok(if keep_alive {
            Next::KeepAlive
        } else {
            Next::Close
        });
    }
    let mut remaining = user_length;
    if exact.is_some_and(|size| size <= GATHER_LIMIT) {
        // Small exact-length body: gather every frame, then write head and body at once.
        // Frames stay alive until the write completes, because their owners
        // can hold byte-budget admission for the response.
        // Almost every body is one frame, so the first is kept apart and
        // the list is only allocated for a second.
        let mut first: Option<Bytes> = None;
        let mut frames = Vec::new();
        while let Some(frame) = prompt(body.frame(), &mut stalled).await {
            let frame = frame.map_err(|_| invalid("response body failed"))?;
            if let Ok(data) = frame.into_data()
                && !data.is_empty()
            {
                if first.is_none() {
                    first = Some(data);
                } else {
                    frames.push(data);
                }
            }
        }
        let size: usize =
            first.as_ref().map_or(0, Bytes::len) + frames.iter().map(Bytes::len).sum::<usize>();
        if encoding == Encoding::Length
            && frames.is_empty()
            && let Some(single) = first.as_ref().filter(|_| size > INLINE_BODY)
        {
            // Large single-frame bodies go out with a vectored write, uncopied.
            let left = remaining.as_mut().expect("length encoding has a length");
            if size as u64 > *left {
                return Err(invalid("response body longer than its content-length"));
            }
            *left -= size as u64;
            finish_body(out, &encoding, remaining)?;
            let mut chained = Buf::chain(&out[..], &single[..]);
            prompt(stream.write_all_buf(&mut chained), &mut stalled).await?;
        } else {
            for data in first.iter().chain(&frames) {
                append_body(out, data, &encoding, &mut remaining)?;
            }
            finish_body(out, &encoding, remaining)?;
            prompt(stream.write_all(out), &mut stalled).await?;
        }
        prompt(stream.flush(), &mut stalled).await?;
        WRITTEN_AT.set(date_read.filter(|_| !stalled));
        drop(first);
        drop(frames);
    } else {
        if encoding == Encoding::Chunked {
            // A body of unknown length (a stream): send the head together
            // with whatever frames, and the end, are already ready. Flush
            // the head immediately when the producer is still waiting.
            if write_ready_frames(stream, &mut body, out, &encoding, &mut remaining, None).await? {
                return Ok(if keep_alive {
                    Next::KeepAlive
                } else {
                    Next::Close
                });
            }
        } else {
            stream.write_all(out).await?;
            stream.flush_frame().await?;
            out.clear();
        }
        while let Some(frame) = body.frame().await {
            let frame = match frame {
                Ok(frame) => frame,
                // Hyper aborts the connection when a response body fails.
                Err(_) => return Err(invalid("response body failed")),
            };
            if let Ok(data) = frame.into_data() {
                if data.is_empty() {
                    continue;
                }
                if encoding == Encoding::Length {
                    // Length framing adds nothing around the data: write the
                    // frame itself rather than copying it.
                    let left = remaining.as_mut().expect("length encoding has a length");
                    if data.len() as u64 > *left {
                        return Err(invalid("response body longer than its content-length"));
                    }
                    *left -= data.len() as u64;
                    stream.write_all(&data).await?;
                    stream.flush_frame().await?;
                    continue;
                }
                // Frames, and the end, that are already there go out in the
                // same write.
                if write_ready_frames(
                    stream,
                    &mut body,
                    out,
                    &encoding,
                    &mut remaining,
                    Some(data),
                )
                .await?
                {
                    return Ok(if keep_alive {
                        Next::KeepAlive
                    } else {
                        Next::Close
                    });
                }
            }
        }
        finish_body(out, &encoding, remaining)?;
        if !out.is_empty() {
            stream.write_all(out).await?;
            stream.flush().await?;
        }
    }
    Ok(if keep_alive && encoding != Encoding::CloseDelimited {
        Next::KeepAlive
    } else {
        Next::Close
    })
}

/// Write a batch of ready frames, retaining their byte permits until the
/// transport accepts the framed data. Returns true when the body has ended.
async fn write_ready_frames(
    stream: &mut SendDeadline<impl AsyncRead + AsyncWrite + Unpin>,
    body: &mut Body,
    out: &mut Vec<u8>,
    encoding: &Encoding,
    remaining: &mut Option<u64>,
    mut next: Option<Bytes>,
) -> io::Result<bool> {
    let mut first = None;
    let mut more = Vec::new();
    let ended = loop {
        let data = match next.take() {
            Some(data) => data,
            None => match Pin::new(&mut *body)
                .poll_frame(&mut Context::from_waker(std::task::Waker::noop()))
            {
                Poll::Ready(Some(Ok(frame))) => match frame.into_data() {
                    Ok(data) if !data.is_empty() => data,
                    _ => continue,
                },
                Poll::Ready(None) => {
                    finish_body(out, encoding, *remaining)?;
                    break Ok(true);
                }
                // Send successful frames before aborting the response.
                Poll::Ready(Some(Err(_))) => break Err(invalid("response body failed")),
                Poll::Pending => break Ok(false),
            },
        };
        if data.len() > INLINE_BODY.saturating_sub(out.len()) {
            // Include any gathered frames and this frame's own bytes in one
            // vectored write without growing the connection buffer by its size.
            let suffix: &[u8] = if *encoding == Encoding::Chunked {
                write_hex(out, data.len());
                out.extend_from_slice(b"\r\n");
                b"\r\n"
            } else {
                &[]
            };
            let mut batch = Buf::chain(&out[..], &data[..]).chain(suffix);
            stream.write_all_buf(&mut batch).await?;
            stream.flush_frame().await?;
            out.clear();
            return Ok(false);
        }
        append_body(out, &data, encoding, remaining)?;
        if first.is_none() {
            first = Some(data);
        } else {
            more.push(data);
        }
    };
    stream.write_all(out).await?;
    stream.flush_frame().await?;
    out.clear();
    drop((first, more));
    ended
}

fn append_body(
    out: &mut Vec<u8>,
    data: &[u8],
    encoding: &Encoding,
    remaining: &mut Option<u64>,
) -> io::Result<()> {
    match encoding {
        Encoding::Length => {
            let left = remaining.as_mut().expect("length encoding has a length");
            if data.len() as u64 > *left {
                return Err(invalid("response body longer than its content-length"));
            }
            *left -= data.len() as u64;
            out.extend_from_slice(data);
        }
        Encoding::Chunked => {
            if !data.is_empty() {
                write_hex(out, data.len());
                out.extend_from_slice(b"\r\n");
                out.extend_from_slice(data);
                out.extend_from_slice(b"\r\n");
            }
        }
        Encoding::CloseDelimited => out.extend_from_slice(data),
        Encoding::None => {}
    }
    Ok(())
}

fn finish_body(out: &mut Vec<u8>, encoding: &Encoding, remaining: Option<u64>) -> io::Result<()> {
    match encoding {
        Encoding::Length if remaining != Some(0) => {
            Err(invalid("response body shorter than its content-length"))
        }
        Encoding::Chunked => {
            out.extend_from_slice(b"0\r\n\r\n");
            Ok(())
        }
        _ => Ok(()),
    }
}

fn write_hex(out: &mut Vec<u8>, mut value: usize) {
    let mut digits = [0u8; 16];
    let mut index = digits.len();
    loop {
        index -= 1;
        digits[index] = b"0123456789abcdef"[value & 0xF];
        value >>= 4;
        if value == 0 {
            break;
        }
    }
    out.extend_from_slice(&digits[index..]);
}

// ---------------------------------------------------------------------------
// Send deadline
// ---------------------------------------------------------------------------

/// A connection whose writes fail once they make no progress for `timeout`,
/// or once its peer has taken them too slowly for too long.
///
/// Without it a peer that stops reading (a slow-read attack, or a client
/// that vanished without a reset) parks a write for ever: the connection
/// keeps its slot and the response keeps its share of the response byte
/// budget. The clock only runs while a write, flush or shutdown is blocked,
/// so a stream waiting for its next event is never cut off.
///
/// Progress is any wake from the underlying stream while blocked, not only a
/// call that completes: a buffered transport (io_uring, TLS) can keep a
/// flush pending while it drains a large buffer to a slow but reading
/// client, and each partial send it reports restarts the clock. Only a
/// stream that stays silent for the whole timeout is treated as stalled.
///
/// That alone is an idle timeout: a peer that takes a little, just inside
/// each timeout, could hold a large response for as long as it liked. So
/// writes are also held to a floor ([`SendDeadline::at_least`]), in bytes a
/// second. Within a response, from its first blocked write, the time writes
/// have spent blocked may not exceed `timeout` plus the time the bytes taken
/// would need at the floor. Immediately accepted writes add byte credit without
/// resetting that accounting: more response frames may already be ready.
/// Time the application spends producing the response is not counted, and
/// neither is a final flush or shutdown, which covers a bounded tail and
/// keeps the idle rule. Flushes between streaming frames count as part of
/// each write. The HTTP/1 writer resets the accounting between responses.
/// HTTP/2 applies a separate floor to each stream and keeps the socket's
/// existing write-burst accounting for headers and multiplexed writes.
pub(crate) struct SendDeadline<S> {
    stream: S,
    timeout: Duration,
    /// Bytes a second; zero sets no floor.
    floor: u64,
    rate_scope: RateScope,
    /// Present while blocked: the deadline and the waker the underlying
    /// stream is polled with, which records that it woke us.
    stalled: Option<Stall>,
    /// Present from the first blocked write until the current rate scope ends.
    slow: Option<Slow>,
}

#[derive(PartialEq)]
enum RateScope {
    /// HTTP/1 can identify the response's end; individual writes cannot reset it.
    Response,
    /// HTTP/2 socket writes multiplex streams, so retain its existing rule:
    /// one immediately accepted whole write ends the current slow burst.
    WriteBurst,
}

/// What writes have waited, and been given, while the peer was behind.
#[derive(Default)]
struct Slow {
    waited: Duration,
    taken: u64,
}

struct Stall {
    deadline: Pin<Box<Sleep>>,
    /// The first blocked poll gave the underlying stream the caller's waker,
    /// so the wake that follows it cannot be told apart from others and is
    /// counted as progress. That stretches the deadline at most once.
    unregistered: bool,
    progress: std::sync::Arc<Progress>,
    waker: std::task::Waker,
    /// For a write held to the floor.
    measured: Option<Measured>,
}

#[derive(Clone, Copy)]
struct Measured {
    /// When the write blocked.
    began: Instant,
    /// When writes will have waited longer than the floor allows.
    limit: Instant,
    /// Whether the peer has taken anything since it fell behind.
    taking: bool,
}

impl Stall {
    /// The error for a deadline that fired.
    fn expired(&self) -> io::Error {
        match self.measured {
            Some(measured) if measured.taking && Instant::now() >= measured.limit => {
                io::Error::new(
                    io::ErrorKind::TimedOut,
                    "the peer read the response too slowly",
                )
            }
            _ => io::Error::new(
                io::ErrorKind::TimedOut,
                "the peer stopped reading the response",
            ),
        }
    }
}

#[derive(Default)]
struct Progress {
    woken: std::sync::atomic::AtomicBool,
    task: std::sync::Mutex<Option<std::task::Waker>>,
}

impl std::task::Wake for Progress {
    fn wake(self: std::sync::Arc<Self>) {
        self.wake_by_ref();
    }

    fn wake_by_ref(self: &std::sync::Arc<Self>) {
        self.woken.store(true, std::sync::atomic::Ordering::Release);
        if let Some(task) = self.task.lock().unwrap().as_ref() {
            task.wake_by_ref();
        }
    }
}

/// How long `taken` bytes may take at `floor` bytes a second.
pub(crate) fn time_at_floor(taken: u64, floor: u64) -> Duration {
    Duration::try_from_secs_f64(taken as f64 / floor as f64).unwrap_or(Duration::MAX)
}

impl<S> SendDeadline<S> {
    pub(crate) fn new(stream: S, timeout: Duration) -> Self {
        Self {
            stream,
            timeout,
            floor: 0,
            rate_scope: RateScope::Response,
            stalled: None,
            slow: None,
        }
    }

    /// Hold writes to `floor` bytes a second (zero for none).
    pub(crate) fn at_least(mut self, floor: u64) -> Self {
        self.floor = floor;
        self
    }

    /// Retain the HTTP/2 socket's existing floor for headers and multiplexed
    /// writes; body bytes also have their independent per-stream floor.
    pub(crate) fn at_least_per_write_burst(mut self, floor: u64) -> Self {
        self.rate_scope = RateScope::WriteBurst;
        self.at_least(floor)
    }

    /// A response boundary, after all of the previous response's writes.
    fn reset_rate(&mut self) {
        self.slow = None;
    }

    /// Send each batch before awaiting the next producer step. Repeated
    /// flushes can be where a buffered transport spends all its time waiting
    /// for a reader, so apply the write floor without crediting bytes twice.
    async fn flush_frame(&mut self) -> io::Result<()>
    where
        S: AsyncWrite + Unpin,
    {
        std::future::poll_fn(|cx| {
            self.poll_send(cx, || Some(0), |()| 0, |stream, cx| stream.poll_flush(cx))
        })
        .await
    }

    fn record_taken(&mut self, taken: usize, offered: impl FnOnce() -> Option<usize>) {
        let Some(slow) = self.slow.as_mut() else {
            return;
        };
        if self.rate_scope == RateScope::WriteBurst
            && offered().is_some_and(|offered| taken >= offered)
        {
            self.slow = None;
        } else {
            slow.taken += taken as u64;
        }
    }

    /// Arm the idle clock and, for a write, the current scope's blocked-time floor.
    fn start_stall(&mut self, context: &mut Context<'_>, write: bool) -> Option<io::Error> {
        let now = Instant::now();
        let mut until = now + self.timeout;
        let measured = if self.floor > 0 && write {
            let slow = self.slow.get_or_insert_default();
            let allowed = self
                .timeout
                .saturating_add(time_at_floor(slow.taken, self.floor));
            let limit = now + allowed.saturating_sub(slow.waited);
            until = until.min(limit);
            Some(Measured {
                began: now,
                limit,
                taking: slow.taken > 0,
            })
        } else {
            None
        };
        let progress = std::sync::Arc::new(Progress::default());
        *progress.task.lock().unwrap() = Some(context.waker().clone());
        let mut stall = Stall {
            deadline: Box::pin(tokio::time::sleep_until(until)),
            unregistered: true,
            waker: std::task::Waker::from(progress.clone()),
            progress,
            measured,
        };
        if stall.deadline.as_mut().poll(context).is_ready() {
            return Some(stall.expired());
        }
        self.stalled = Some(stall);
        None
    }

    /// Run one write-side poll of the underlying stream under the deadline.
    ///
    /// `offered` and `taken` are the offered and accepted byte counts;
    /// a flush or shutdown offers `None` and accepts no bytes.
    fn poll_send<T>(
        &mut self,
        context: &mut Context<'_>,
        offered: impl FnOnce() -> Option<usize>,
        taken: impl FnOnce(&T) -> usize,
        operation: impl FnOnce(Pin<&mut S>, &mut Context<'_>) -> Poll<io::Result<T>>,
    ) -> Poll<io::Result<T>>
    where
        S: Unpin,
    {
        if self.stalled.is_some() {
            return self.poll_stalled(context, taken, operation);
        }
        // Not blocked: the fast path polls with the caller's waker.
        let result = operation(Pin::new(&mut self.stream), context);
        match &result {
            Poll::Pending => {
                if let Some(error) = self.start_stall(context, offered().is_some()) {
                    return Poll::Ready(Err(error));
                }
            }
            Poll::Ready(Ok(value)) => {
                self.record_taken(taken(value), offered);
            }
            Poll::Ready(Err(_)) => {}
        }
        result
    }

    fn poll_stalled<T>(
        &mut self,
        context: &mut Context<'_>,
        taken: impl FnOnce(&T) -> usize,
        operation: impl FnOnce(Pin<&mut S>, &mut Context<'_>) -> Poll<io::Result<T>>,
    ) -> Poll<io::Result<T>>
    where
        S: Unpin,
    {
        let stall = self.stalled.as_mut().expect("blocked");
        {
            let mut task = stall.progress.task.lock().unwrap();
            if !task
                .as_ref()
                .is_some_and(|task| task.will_wake(context.waker()))
            {
                *task = Some(context.waker().clone());
            }
        }
        // The ambiguous first wake is not progress when it is the deadline's
        // own: counted, it would restart the idle clock once it had run out.
        let unregistered = std::mem::take(&mut stall.unregistered)
            && !stall.deadline.is_elapsed()
            && Instant::now() < stall.deadline.deadline();
        let progressed = stall
            .progress
            .woken
            .swap(false, std::sync::atomic::Ordering::AcqRel)
            | unregistered;
        let mut inner = Context::from_waker(&stall.waker);
        let result = operation(Pin::new(&mut self.stream), &mut inner);
        if let Poll::Ready(outcome) = &result {
            let stall = self.stalled.take().expect("blocked");
            if let (Some(measured), Ok(value), Some(slow)) =
                (stall.measured, outcome, self.slow.as_mut())
            {
                slow.waited += measured.began.elapsed();
                slow.taken += taken(value) as u64;
            }
            return result;
        }
        let stall = self.stalled.as_mut().expect("blocked");
        if progressed {
            let mut until = Instant::now() + self.timeout;
            if let Some(measured) = stall.measured {
                until = until.min(measured.limit);
            }
            reset_coarse(stall.deadline.as_mut(), until);
        }
        if stall.deadline.as_mut().poll(context).is_ready() {
            let error = stall.expired();
            self.stalled = None;
            return Poll::Ready(Err(error));
        }
        Poll::Pending
    }
}

impl<S: AsyncRead + Unpin> AsyncRead for SendDeadline<S> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        buffer: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_read(context, buffer)
    }
}

impl<S: AsyncWrite + Unpin> AsyncWrite for SendDeadline<S> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        data: &[u8],
    ) -> Poll<io::Result<usize>> {
        self.poll_send(
            context,
            || Some(data.len()),
            |taken| *taken,
            |stream, context| stream.poll_write(context, data),
        )
    }

    fn poll_flush(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        self.poll_send(
            context,
            || None,
            |()| 0,
            |stream, context| stream.poll_flush(context),
        )
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        self.poll_send(
            context,
            || None,
            |()| 0,
            |stream, context| stream.poll_shutdown(context),
        )
    }

    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        buffers: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        self.poll_send(
            context,
            || Some(buffers.iter().map(|buffer| buffer.len()).sum()),
            |taken| *taken,
            |stream, context| stream.poll_write_vectored(context, buffers),
        )
    }

    fn is_write_vectored(&self) -> bool {
        self.stream.is_write_vectored()
    }
}

// ---------------------------------------------------------------------------
// Upgrade hand-off
// ---------------------------------------------------------------------------

/// A connection with already-read bytes replayed before the socket's own.
pub(crate) struct Rewind<S> {
    prefix: Bytes,
    stream: S,
}

impl<S> Rewind<S> {
    pub(crate) fn new(prefix: Bytes, stream: S) -> Self {
        Self { prefix, stream }
    }
}

impl<S: AsyncRead + Unpin> AsyncRead for Rewind<S> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        buffer: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        if !self.prefix.is_empty() {
            let take = self.prefix.len().min(buffer.remaining());
            buffer.put_slice(&self.prefix[..take]);
            self.prefix.advance(take);
            return Poll::Ready(Ok(()));
        }
        Pin::new(&mut self.stream).poll_read(context, buffer)
    }
}

impl<S: AsyncWrite + Unpin> AsyncWrite for Rewind<S> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        data: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.stream).poll_write(context, data)
    }

    fn poll_flush(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_flush(context)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(context)
    }

    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        buffers: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.stream).poll_write_vectored(context, buffers)
    }

    fn is_write_vectored(&self) -> bool {
        self.stream.is_write_vectored()
    }
}

#[cfg(test)]
#[path = "http1_fuzz.rs"]
mod fuzz;

#[cfg(test)]
mod tests {
    #[test]
    fn request_lines_naming_no_http_version_are_recognised() {
        use super::names_http_version;
        assert!(names_http_version(b"GET / HTTP/1.1\r\n"));
        assert!(names_http_version(b"GET / HTTP/9\r\n"));
        assert!(names_http_version(b"GET /\r\n"));
        assert!(names_http_version(b"\x01\x02"));
        assert!(!names_http_version(b"INVALID CONNECTION PREFACE\r\n\r\n"));
        assert!(!names_http_version(b"SSH-2.0 x y\r\n"));
    }

    use super::*;
    use axum::{Router, routing::get, routing::post};
    use std::collections::VecDeque;

    fn timed<S>(stream: S) -> SendDeadline<S> {
        SendDeadline::new(stream, Duration::from_secs(60))
    }

    /// Every name `http` knows, in the crate's order.
    #[rustfmt::skip]
    const STANDARD_NAMES: [&str; 81] = [
        "accept", "accept-charset", "accept-encoding", "accept-language", "accept-ranges",
        "access-control-allow-credentials", "access-control-allow-headers",
        "access-control-allow-methods", "access-control-allow-origin",
        "access-control-expose-headers", "access-control-max-age",
        "access-control-request-headers", "access-control-request-method", "age", "allow",
        "alt-svc", "authorization", "cache-control", "cache-status", "cdn-cache-control",
        "connection", "content-disposition", "content-encoding", "content-language",
        "content-length", "content-location", "content-range", "content-security-policy",
        "content-security-policy-report-only", "content-type", "cookie", "dnt", "date", "etag",
        "expect", "expires", "forwarded", "from", "host", "if-match", "if-modified-since",
        "if-none-match", "if-range", "if-unmodified-since", "last-modified", "link", "location",
        "max-forwards", "origin", "pragma", "proxy-authenticate", "proxy-authorization",
        "public-key-pins", "public-key-pins-report-only", "range", "referer", "referrer-policy",
        "refresh", "retry-after", "sec-websocket-accept", "sec-websocket-extensions",
        "sec-websocket-key", "sec-websocket-protocol", "sec-websocket-version", "server",
        "set-cookie", "strict-transport-security", "te", "trailer", "transfer-encoding",
        "user-agent", "upgrade", "upgrade-insecure-requests", "vary", "via", "warning",
        "www-authenticate", "x-content-type-options", "x-dns-prefetch-control", "x-frame-options",
        "x-xss-protection",
    ];

    fn title_case(name: &str) -> String {
        let mut upper = true;
        name.chars()
            .map(|character| {
                let mapped = if upper {
                    character.to_ascii_uppercase()
                } else {
                    character
                };
                upper = character == '-';
                mapped
            })
            .collect()
    }

    /// A hit must be exactly what `HeaderName::from_bytes` returns.
    fn assert_agrees(name: &[u8]) {
        if let Some(fast) = common_name(name) {
            assert_eq!(
                HeaderName::from_bytes(name).ok(),
                Some(fast),
                "{:?}",
                String::from_utf8_lossy(name)
            );
        }
    }

    #[test]
    fn common_header_names_match_from_bytes() {
        let mut hits = 0;
        for name in STANDARD_NAMES {
            for variant in [name.to_owned(), name.to_ascii_uppercase(), title_case(name)] {
                assert_agrees(variant.as_bytes());
                if let Some(fast) = common_name(variant.as_bytes()) {
                    assert_eq!(fast.as_str(), name);
                    hits += 1;
                }
            }
        }
        // Sixteen names, each in all three spellings.
        assert_eq!(hits, 48);
    }

    #[test]
    fn common_header_names_resolve_in_every_letter_case() {
        let mut names = 0;
        for name in STANDARD_NAMES {
            if common_name(name.as_bytes()).is_none() {
                continue;
            }
            names += 1;
            // What `spells` relies on to fold case a word at a time.
            assert!(name.len() >= 4, "{name}");
            assert!(
                name.bytes()
                    .all(|byte| byte.is_ascii_lowercase() || byte == b'-'),
                "{name}"
            );
            let expected = HeaderName::from_bytes(name.as_bytes()).unwrap();
            // Every choice of case for every letter.
            for cases in 0..1u32 << name.len() {
                let variant: Vec<u8> = name
                    .bytes()
                    .enumerate()
                    .map(|(index, byte)| {
                        if cases & (1 << index) != 0 {
                            byte.to_ascii_uppercase()
                        } else {
                            byte
                        }
                    })
                    .collect();
                assert_eq!(
                    common_name(&variant).as_ref(),
                    Some(&expected),
                    "{:?}",
                    String::from_utf8_lossy(&variant)
                );
                assert_eq!(
                    HeaderName::from_bytes(&variant).ok().as_ref(),
                    Some(&expected)
                );
            }
        }
        assert_eq!(names, 16);
    }

    #[test]
    fn header_names_are_normalised_whichever_path_resolves_them() {
        let config = Config {
            header_timeout: Duration::from_secs(1),
            max_headers: 100,
            max_header_size: 8192,
        };
        let parse = |head: &str| {
            let mut buffer = BytesMut::from(head);
            parse_head(&mut buffer, &config, &mut CheckedHost::default())
                .unwrap()
                .unwrap()
        };
        let lower = parse(
            "GET / HTTP/1.1\r\nhost: a\r\naccept-encoding: gzip\r\nuser-agent: x\r\n\
             content-length: 3\r\nx-custom: y\r\n\r\n",
        );
        let title = parse(
            "GET / HTTP/1.1\r\nHost: a\r\nAccept-Encoding: gzip\r\nUser-Agent: x\r\n\
             CONTENT-LENGTH: 3\r\nX-Custom: y\r\n\r\n",
        );
        assert_eq!(lower.request.headers(), title.request.headers());
        let names: Vec<&str> = lower
            .request
            .headers()
            .keys()
            .map(HeaderName::as_str)
            .collect();
        assert_eq!(
            names,
            [
                "host",
                "accept-encoding",
                "user-agent",
                "content-length",
                "x-custom"
            ]
        );
        assert_eq!(lower.framing, Framing::Length(3));
        assert_eq!(title.framing, Framing::Length(3));
    }

    #[test]
    fn a_remembered_host_gets_the_verdict_of_a_fresh_check() {
        let longest = "a".repeat(63);
        let too_long = format!("{}.b", "a".repeat(62));
        let values: Vec<&[u8]> = vec![
            b"example.com",
            b"example.com:8080",
            b"example.com:80800",
            b"EXAMPLE.com",
            b"example.com.",
            b"[::1]:443",
            b"127.0.0.1:8000",
            b"",
            b"bad host",
            b"-bad.example",
            b"example.com:",
            b"exa\xffmple.com",
            longest.as_bytes(),
            too_long.as_bytes(),
        ];
        // Each value after each other one, whether or not that one was kept.
        for first in &values {
            for second in &values {
                let mut host = CheckedHost::default();
                for value in [first, second, first, second, second, first] {
                    let value = HeaderValue::from_bytes(value).unwrap();
                    assert_eq!(
                        host.accepts(&value),
                        crate::transport::host_valid(&value),
                        "{value:?} after {:?} and {:?}",
                        String::from_utf8_lossy(first),
                        String::from_utf8_lossy(second)
                    );
                }
            }
        }
        // The values the test means to cover: kept, too long to keep, refused.
        let valid =
            |value: &[u8]| crate::transport::host_valid(&HeaderValue::from_bytes(value).unwrap());
        assert!(valid(longest.as_bytes()) && longest.len() == CheckedHost::CAPACITY);
        assert!(valid(too_long.as_bytes()) && too_long.len() > CheckedHost::CAPACITY);
        assert!(!valid(b"") && !valid(b"bad host") && !valid(b"example.com:80800"));
    }

    #[test]
    fn heads_on_one_connection_are_host_checked_one_by_one() {
        let config = Config {
            header_timeout: Duration::from_secs(1),
            max_headers: 100,
            max_header_size: 8192,
        };
        let mut host = CheckedHost::default();
        let mut checked = |value: &str| {
            let head = format!("GET / HTTP/1.1\r\nHost: {value}\r\n\r\n");
            let mut buffer = BytesMut::from(head.as_str());
            parse_head(&mut buffer, &config, &mut host)
                .unwrap()
                .unwrap()
                .head_checked
        };
        assert!(checked("example.com"));
        assert!(checked("example.com"));
        // A refused value is refused after an accepted one, and does not
        // replace it; neither does a value that only starts like it.
        assert!(!checked("example.com/"));
        assert!(!checked("example.com:port"));
        assert!(checked("example.com"));
        assert!(checked("other.example:8080"));
        assert!(!checked("other.example:80800"));
        assert!(checked("example.com"));
    }

    #[test]
    fn near_misses_of_common_header_names_defer_to_from_bytes() {
        for name in [
            "",
            "h",
            "hos",
            "hosts",
            "x-request-id",
            "content_length",
            "accept-encodinx",
            "accept-languagE",
            "accept-xncoding",
            "cookiee",
            "transfer-encodinG",
        ] {
            assert_agrees(name.as_bytes());
        }
        // Every one-byte change to every common name in each spelling, with
        // each byte value; and the same with one byte more or less.
        for name in STANDARD_NAMES {
            if common_name(name.as_bytes()).is_none() {
                continue;
            }
            for spelling in [name.to_owned(), name.to_ascii_uppercase(), title_case(name)] {
                let original = spelling.as_bytes();
                for position in 0..original.len() {
                    for byte in 0..=u8::MAX {
                        let mut changed = original.to_vec();
                        changed[position] = byte;
                        assert_agrees(&changed);
                        let mut longer = original.to_vec();
                        longer.insert(position, byte);
                        assert_agrees(&longer);
                    }
                    let mut shorter = original.to_vec();
                    shorter.remove(position);
                    assert_agrees(&shorter);
                }
            }
        }
    }

    /// A body of unknown length, so the response must be chunked.
    struct Pieces(VecDeque<&'static str>);

    impl http_body::Body for Pieces {
        type Data = Bytes;
        type Error = std::convert::Infallible;

        fn poll_frame(
            mut self: Pin<&mut Self>,
            _: &mut Context<'_>,
        ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
            Poll::Ready(
                self.0
                    .pop_front()
                    .map(|piece| Ok(Frame::data(Bytes::from(piece)))),
            )
        }
    }

    fn app() -> crate::transport::ProtocolChecked {
        let app = Router::new()
            .route("/", get(|| async { "hello" }))
            .route("/echo", post(|body: Bytes| async move { body }))
            .route(
                "/stream",
                get(|| async { Body::new(Pieces(VecDeque::from(["ab", "cde"]))) }),
            );
        crate::transport::ProtocolChecked {
            app: crate::transport::Application::Router(app),
            target_limit: 8192,
            tls: None,
        }
    }

    fn config() -> Config {
        Config {
            header_timeout: Duration::from_secs(5),
            max_headers: 100,
            max_header_size: 1024,
        }
    }

    #[tokio::test]
    async fn small_pipelined_heads_reuse_the_compact_read_buffer() {
        let (mut client, mut server) = tokio::io::duplex(4096);
        client
            .write_all(b"GET / HTTP/1.1\r\nhost: a\r\n\r\nGET / HTTP/1.1\r\nhost: a\r\n\r\n")
            .await
            .unwrap();
        let mut buffer = BytesMut::with_capacity(READ_INITIAL_CAPACITY);
        let config = config();
        let (_stop, stop) = watch::channel(false);
        let mut stopping = std::pin::pin!(stopped(stop));
        let mut deadline = Box::pin(tokio::time::sleep(config.header_timeout));
        deadline
            .as_mut()
            .reset(Instant::now() + config.header_timeout);
        for _ in 0..2 {
            let Head::Request(parsed) = read_head(
                &mut server,
                &mut buffer,
                &config,
                &mut deadline,
                stopping.as_mut(),
                None,
                &mut CheckedHost::default(),
            )
            .await
            else {
                panic!("expected pipelined request");
            };
            assert_eq!(parsed.request.uri().path(), "/");
            drop(parsed);
        }
        assert!(buffer.is_empty());
        assert!(buffer.capacity() <= READ_INITIAL_CAPACITY);
    }

    #[tokio::test]
    async fn many_small_heads_stay_compact_while_the_current_head_is_shared() {
        let (mut client, mut server) = tokio::io::duplex(4096);
        let mut buffer = BytesMut::with_capacity(READ_INITIAL_CAPACITY);
        let config = config();
        let (_stop, stop) = watch::channel(false);
        let mut stopping = std::pin::pin!(stopped(stop));
        let mut deadline = Box::pin(tokio::time::sleep(config.header_timeout));
        deadline
            .as_mut()
            .reset(Instant::now() + config.header_timeout);
        for _ in 0..128 {
            client
                .write_all(b"GET / HTTP/1.1\r\nhost: a\r\n\r\n")
                .await
                .unwrap();
            let Head::Request(parsed) = read_head(
                &mut server,
                &mut buffer,
                &config,
                &mut deadline,
                stopping.as_mut(),
                None,
                &mut CheckedHost::default(),
            )
            .await
            else {
                panic!("expected small request head");
            };
            assert_eq!(parsed.request.uri().path(), "/");
            // Mirror watch_peer while Parsed still owns header slices.
            ensure_read_space(&mut buffer);
            assert!(buffer.capacity() <= READ_INITIAL_CAPACITY);
            drop(parsed);
            assert!(buffer.is_empty());
        }
    }

    #[tokio::test]
    async fn a_head_larger_than_the_initial_buffer_still_parses() {
        let (mut client, mut server) = tokio::io::duplex(8192);
        let padding = "x".repeat(3000);
        client
            .write_all(
                format!("GET / HTTP/1.1\r\nhost: a\r\nx-padding: {padding}\r\n\r\n").as_bytes(),
            )
            .await
            .unwrap();
        let mut buffer = BytesMut::with_capacity(READ_INITIAL_CAPACITY);
        let config = Config {
            max_header_size: 4096,
            ..config()
        };
        let (_stop, stop) = watch::channel(false);
        let mut stopping = std::pin::pin!(stopped(stop));
        let mut deadline = Box::pin(tokio::time::sleep(config.header_timeout));
        deadline
            .as_mut()
            .reset(Instant::now() + config.header_timeout);
        let Head::Request(parsed) = read_head(
            &mut server,
            &mut buffer,
            &config,
            &mut deadline,
            stopping.as_mut(),
            None,
            &mut CheckedHost::default(),
        )
        .await
        else {
            panic!("expected large request head");
        };
        assert_eq!(parsed.request.headers()["x-padding"].len(), padding.len());
    }

    fn medium_head_with_shared_bytes() -> (BytesMut, Box<Parsed>) {
        let mut buffer = BytesMut::with_capacity(READ_INITIAL_CAPACITY);
        let padding = "x".repeat(1500);
        buffer.extend_from_slice(
            format!("GET / HTTP/1.1\r\nhost: a\r\nx-padding: {padding}\r\n\r\n").as_bytes(),
        );
        let parsed = parse_head(
            &mut buffer,
            &Config {
                max_header_size: READ_INITIAL_CAPACITY,
                ..config()
            },
            &mut CheckedHost::default(),
        )
        .unwrap()
        .unwrap();
        assert!(buffer.capacity() > buffer.len());
        assert!(buffer.capacity() - buffer.len() < READ_MIN_SPARE);
        (buffer, parsed)
    }

    #[tokio::test]
    async fn ready_response_does_not_grow_a_medium_head_buffer() {
        let (mut buffer, parsed) = medium_head_with_shared_bytes();
        let (_client, mut server) = tokio::io::duplex(4096);
        let response = std::future::ready(Response::new(Body::empty()));
        tokio::pin!(response);
        let response = watch_peer(response.as_mut(), &mut server, &mut buffer, 4096)
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        assert!(buffer.capacity() <= READ_INITIAL_CAPACITY);
        drop(parsed);
    }

    #[tokio::test]
    async fn pending_response_reads_a_pipelined_head_and_eof_without_growth() {
        let (mut buffer, parsed) = medium_head_with_shared_bytes();
        let (mut client, mut server) = tokio::io::duplex(4096);
        let next = b"GET / HTTP/1.1\r\nhost: a\r\n\r\n";
        client.write_all(next).await.unwrap();
        client.shutdown().await.unwrap();
        let response = std::future::pending::<Response<Body>>();
        tokio::pin!(response);
        let error = match watch_peer(response.as_mut(), &mut server, &mut buffer, 4096).await {
            Ok(_) => panic!("pending response unexpectedly completed"),
            Err(error) => error,
        };
        assert_eq!(error.kind(), io::ErrorKind::ConnectionAborted);
        assert_eq!(&buffer[..], next);
        assert!(buffer.capacity() <= READ_INITIAL_CAPACITY);
        drop(parsed);
    }

    /// Send `input`, close the client's write side and return everything the
    /// server wrote, plus what the upgrade hand-off received (if it ran).
    async fn exchange_bytes(input: &[u8]) -> (String, Option<Vec<u8>>) {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let upgraded = std::sync::Arc::new(std::sync::Mutex::new(None));
        let handed = upgraded.clone();
        let task = tokio::spawn(async move {
            serve(
                timed(server),
                peer,
                app(),
                config(),
                stop,
                || {},
                async move |mut io, _| {
                    let mut seen = Vec::new();
                    let _ = io.read_to_end(&mut seen).await;
                    *handed.lock().unwrap() = Some(seen);
                },
            )
            .await;
        });
        client.write_all(input).await.unwrap();
        client.shutdown().await.unwrap();
        let mut output = Vec::new();
        client.read_to_end(&mut output).await.unwrap();
        task.await.unwrap();
        let upgraded = upgraded.lock().unwrap().take();
        (String::from_utf8(output).unwrap(), upgraded)
    }

    async fn respond(input: &str) -> String {
        exchange_bytes(input.as_bytes()).await.0
    }

    #[tokio::test]
    async fn a_head_refused_after_it_was_scanned_is_answered_whatever_follows_it() {
        // The head is off the buffer by then; a body that happens to look
        // like a request line in another protocol must not silence the 400.
        for body in ["ab", "{\"a\": 1, \"b\": 2}", "x y z"] {
            let output = respond(&format!(
                "POST /x HTTP/1.1\r\nHost: a\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n{body}"
            ))
            .await;
            assert!(output.starts_with("HTTP/1.1 400 "), "{body:?}: {output:?}");
        }
        // Bytes that never were HTTP are still closed without an answer.
        assert_eq!(respond("INVALID CONNECTION PREFACE\r\n\r\n").await, "");
    }

    /// The connection waits for the stop signal once, not once per head: it
    /// must still stop when idle before its first request, between requests,
    /// and when the signal's sender goes away.
    #[tokio::test]
    async fn an_idle_connection_ends_when_the_stop_signal_changes() {
        for served_first in [0, 1, 3] {
            for drop_sender in [false, true] {
                let (mut client, server) = tokio::io::duplex(1 << 16);
                let (sender, stop) = watch::channel(false);
                let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
                let task = tokio::spawn(async move {
                    serve(
                        timed(server),
                        peer,
                        app(),
                        config(),
                        stop,
                        || {},
                        async |_, _| {},
                    )
                    .await;
                });
                for _ in 0..served_first {
                    client
                        .write_all(b"GET / HTTP/1.1\r\nhost: a\r\n\r\n")
                        .await
                        .unwrap();
                    let mut response = Vec::new();
                    while !response.ends_with(b"\r\n\r\nhello") {
                        let mut chunk = [0; 512];
                        let read = client.read(&mut chunk).await.unwrap();
                        assert_ne!(read, 0, "closed before the stop signal");
                        response.extend_from_slice(&chunk[..read]);
                    }
                    assert!(response.starts_with(b"HTTP/1.1 200 OK\r\n"));
                    assert!(!String::from_utf8_lossy(&response).contains("connection: close"));
                }
                // Let the connection reach its idle wait before the signal.
                for _ in 0..8 {
                    tokio::task::yield_now().await;
                }
                assert!(!task.is_finished());
                if drop_sender {
                    drop(sender);
                } else {
                    sender.send(true).unwrap();
                }
                let mut rest = Vec::new();
                tokio::time::timeout(Duration::from_secs(5), client.read_to_end(&mut rest))
                    .await
                    .expect("the idle connection stopped")
                    .unwrap();
                assert!(rest.is_empty());
                tokio::time::timeout(Duration::from_secs(5), task)
                    .await
                    .expect("the connection task ended")
                    .unwrap();
            }
        }
    }

    /// A stop signal that comes while a request is in flight lets the
    /// response out and then closes the connection, although the wait for
    /// the signal was registered in an earlier idle period and is not polled
    /// during the request.
    #[tokio::test]
    async fn a_stop_signal_during_a_request_closes_after_its_response() {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let (sender, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let (entered, mut waiting) = mpsc::channel::<()>(1);
        let release = Arc::new(tokio::sync::Notify::new());
        let held = release.clone();
        let slow = Router::new().route(
            "/",
            get(move || {
                let (entered, held) = (entered.clone(), held.clone());
                async move {
                    entered.send(()).await.unwrap();
                    held.notified().await;
                    "hello"
                }
            }),
        );
        let app = crate::transport::ProtocolChecked {
            app: crate::transport::Application::Router(slow),
            target_limit: 8192,
            tls: None,
        };
        let task = tokio::spawn(async move {
            serve(
                timed(server),
                peer,
                app,
                config(),
                stop,
                || {},
                async |_, _| {},
            )
            .await;
        });
        // One request served first, so the connection has been idle once and
        // its stop wait is registered when the signal comes mid-request.
        for round in 0..2 {
            client
                .write_all(b"GET / HTTP/1.1\r\nhost: a\r\n\r\n")
                .await
                .unwrap();
            waiting.recv().await.unwrap();
            if round == 1 {
                sender.send(true).unwrap();
            }
            release.notify_one();
            if round == 0 {
                let mut response = Vec::new();
                while !response.ends_with(b"\r\n\r\nhello") {
                    let mut chunk = [0; 512];
                    let read = client.read(&mut chunk).await.unwrap();
                    assert_ne!(read, 0);
                    response.extend_from_slice(&chunk[..read]);
                }
                for _ in 0..8 {
                    tokio::task::yield_now().await;
                }
            }
        }
        let mut last = Vec::new();
        tokio::time::timeout(Duration::from_secs(5), client.read_to_end(&mut last))
            .await
            .expect("the connection closed after the response")
            .unwrap();
        let last = String::from_utf8(last).unwrap();
        // The head was read before the signal, so the response does not
        // announce the close that follows it.
        assert!(last.starts_with("HTTP/1.1 200 OK\r\n"), "{last}");
        assert!(last.ends_with("\r\n\r\nhello"), "{last}");
        task.await.unwrap();
    }

    /// An exact-length body that yields one frame and then never finishes,
    /// like a file whose next read is still in flight.
    struct Stalled(Option<Bytes>, u64);

    impl http_body::Body for Stalled {
        type Data = Bytes;
        type Error = std::convert::Infallible;

        fn poll_frame(
            mut self: Pin<&mut Self>,
            _: &mut Context<'_>,
        ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
            match self.0.take() {
                Some(data) => Poll::Ready(Some(Ok(Frame::data(data)))),
                None => Poll::Pending,
            }
        }

        fn size_hint(&self) -> SizeHint {
            SizeHint::with_exact(self.1)
        }
    }

    /// Serve one connection whose peer sends `request` and then never reads.
    /// Returns whether the server closed it within `wait`.
    async fn abandoned_by_reader(send_timeout: Duration, wait: Duration) -> bool {
        let (mut client, server) = tokio::io::duplex(4096);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let big = Router::new().route("/big", get(|| async { vec![b'x'; 1 << 20] }));
        let app = crate::transport::ProtocolChecked {
            app: crate::transport::Application::Router(big),
            target_limit: 8192,
            tls: None,
        };
        let task = tokio::spawn(async move {
            serve(
                SendDeadline::new(server, send_timeout),
                peer,
                app,
                config(),
                stop,
                || {},
                async move |_, _| {},
            )
            .await;
        });
        client
            .write_all(b"GET /big HTTP/1.1\r\nHost: a\r\n\r\n")
            .await
            .unwrap();
        let finished = tokio::time::timeout(wait, task).await.is_ok();
        drop(client);
        finished
    }

    #[tokio::test]
    async fn a_peer_that_stops_reading_is_disconnected() {
        assert!(abandoned_by_reader(Duration::from_millis(200), Duration::from_secs(5)).await);
    }

    /// A buffered transport draining slowly: every flush stays pending, but
    /// the stream wakes its task after each partial send, as io_uring does.
    struct Draining {
        left: usize,
        delay: Duration,
    }

    impl AsyncRead for Draining {
        fn poll_read(
            self: Pin<&mut Self>,
            _: &mut Context<'_>,
            _: &mut ReadBuf<'_>,
        ) -> Poll<io::Result<()>> {
            Poll::Pending
        }
    }

    impl AsyncWrite for Draining {
        fn poll_write(
            self: Pin<&mut Self>,
            _: &mut Context<'_>,
            data: &[u8],
        ) -> Poll<io::Result<usize>> {
            Poll::Ready(Ok(data.len()))
        }

        fn poll_flush(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
            if self.left == 0 {
                return Poll::Ready(Ok(()));
            }
            self.left -= 1;
            let delay = self.delay;
            let waker = context.waker().clone();
            tokio::spawn(async move {
                tokio::time::sleep(delay).await;
                waker.wake();
            });
            Poll::Pending
        }

        fn poll_shutdown(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<io::Result<()>> {
            Poll::Ready(Ok(()))
        }
    }

    #[tokio::test]
    async fn a_flush_that_keeps_draining_is_not_a_stall() {
        // Twenty partial sends 50 ms apart: one second pending in all,
        // against a 150 ms deadline.
        let draining = Draining {
            left: 20,
            delay: Duration::from_millis(50),
        };
        let mut stream = SendDeadline::new(draining, Duration::from_millis(150));
        stream.write_all(b"data").await.unwrap();
        stream.flush().await.unwrap();
        // The first partial send counts too: sends 100 ms apart against a
        // 150 ms deadline must not time out at 150 ms.
        let draining = Draining {
            left: 4,
            delay: Duration::from_millis(100),
        };
        let mut stream = SendDeadline::new(draining, Duration::from_millis(150));
        stream.flush().await.unwrap();
        // A stream that never wakes does time out.
        let silent = Draining {
            left: 100,
            delay: Duration::from_secs(3600),
        };
        let mut stream = SendDeadline::new(silent, Duration::from_millis(100));
        let error = stream.flush().await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    }

    #[tokio::test(start_paused = true)]
    async fn streaming_flushes_share_the_response_send_floor() {
        let draining = Draining {
            left: 1,
            delay: Duration::from_millis(80),
        };
        let mut stream = SendDeadline::new(draining, Duration::from_millis(100)).at_least(1000);
        stream.write_all(b"first").await.unwrap();
        stream.flush_frame().await.unwrap();
        // Only the flushes block. The previous one spent 80 ms and the
        // next ten bytes earn 10 ms, leaving 30 ms of the response budget.
        stream.stream.left = 2;
        stream.write_all(b"0123456789").await.unwrap();
        let began = Instant::now();
        let error = stream.flush_frame().await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("too slowly"), "{error}");
        assert_eq!(began.elapsed(), Duration::from_millis(30));
    }

    #[tokio::test(start_paused = true)]
    async fn the_deadline_firing_is_not_progress() {
        // A stream that never wakes: the only wake is the deadline's own,
        // which once restarted the idle clock and doubled the wait.
        let silent = Draining {
            left: 100,
            delay: Duration::from_secs(3600),
        };
        let mut stream = SendDeadline::new(silent, Duration::from_millis(100));
        let began = Instant::now();
        let error = stream.flush().await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(
            began.elapsed() < Duration::from_millis(150),
            "{:?}",
            began.elapsed()
        );
    }

    /// A stream whose graceful close never completes, as a TLS close_notify
    /// to a peer that has stopped reading.
    struct NoClose(tokio::io::DuplexStream);

    impl AsyncRead for NoClose {
        fn poll_read(
            mut self: Pin<&mut Self>,
            context: &mut Context<'_>,
            buffer: &mut ReadBuf<'_>,
        ) -> Poll<io::Result<()>> {
            Pin::new(&mut self.0).poll_read(context, buffer)
        }
    }

    impl AsyncWrite for NoClose {
        fn poll_write(
            mut self: Pin<&mut Self>,
            context: &mut Context<'_>,
            data: &[u8],
        ) -> Poll<io::Result<usize>> {
            Pin::new(&mut self.0).poll_write(context, data)
        }

        fn poll_flush(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
            Pin::new(&mut self.0).poll_flush(context)
        }

        fn poll_shutdown(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<io::Result<()>> {
            Poll::Pending
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_send_does_not_wait_again_to_close() {
        let (mut client, server) = tokio::io::duplex(4096);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let big = Router::new().route("/big", get(|| async { vec![b'x'; 1 << 20] }));
        let app = crate::transport::ProtocolChecked {
            app: crate::transport::Application::Router(big),
            target_limit: 8192,
            tls: None,
        };
        let timeout = Duration::from_secs(4);
        let began = Instant::now();
        let task = tokio::spawn(async move {
            serve(
                SendDeadline::new(NoClose(server), timeout),
                peer,
                app,
                config(),
                stop,
                || {},
                async move |_, _| {},
            )
            .await;
        });
        client
            .write_all(b"GET /big HTTP/1.1\r\nHost: a\r\n\r\n")
            .await
            .unwrap();
        // Released when the write runs out of time, not after a second
        // (and third) deadline spent on a close the peer cannot take.
        tokio::time::timeout(Duration::from_secs(60), task)
            .await
            .expect("the connection was released")
            .unwrap();
        assert!(began.elapsed() < timeout * 3 / 2, "{:?}", began.elapsed());
        drop(client);
    }

    #[tokio::test]
    async fn the_send_deadline_only_counts_blocked_time() {
        // A reader that keeps draining slowly is never cut off, even though
        // the whole response takes far longer than the deadline.
        let (mut client, server) = tokio::io::duplex(1024);
        let mut server = SendDeadline::new(server, Duration::from_millis(150));
        let writer = tokio::spawn(async move {
            server.write_all(&vec![b'y'; 16 * 1024]).await?;
            server.shutdown().await
        });
        let mut received = 0;
        let mut chunk = [0u8; 1024];
        loop {
            tokio::time::sleep(Duration::from_millis(40)).await;
            match client.read(&mut chunk).await.unwrap() {
                0 => break,
                read => received += read,
            }
        }
        writer.await.unwrap().unwrap();
        assert_eq!(received, 16 * 1024);
        // Without a deadline the same abandoned connection stays open.
        assert!(!abandoned_by_reader(Duration::from_secs(3600), Duration::from_millis(300)).await);
    }

    /// A stream that follows a script: each write either blocks for a while
    /// and is then taken, or is taken at once, whole or in part.
    enum Step {
        Blocks(Duration),
        Takes,
        TakesOnly(usize),
    }

    struct Scripted {
        steps: std::collections::VecDeque<Step>,
        /// When the write that is blocked will be taken.
        waiting: Option<Instant>,
    }

    impl Scripted {
        fn new(steps: impl IntoIterator<Item = Step>) -> Self {
            Self {
                steps: steps.into_iter().collect(),
                waiting: None,
            }
        }
    }

    impl AsyncRead for Scripted {
        fn poll_read(
            self: Pin<&mut Self>,
            _: &mut Context<'_>,
            _: &mut ReadBuf<'_>,
        ) -> Poll<io::Result<()>> {
            Poll::Pending
        }
    }

    impl AsyncWrite for Scripted {
        fn poll_write(
            mut self: Pin<&mut Self>,
            context: &mut Context<'_>,
            data: &[u8],
        ) -> Poll<io::Result<usize>> {
            if let Some(ready) = self.waiting {
                if Instant::now() < ready {
                    return Poll::Pending;
                }
                self.waiting = None;
                return Poll::Ready(Ok(data.len()));
            }
            match self.steps.pop_front() {
                Some(Step::Blocks(delay)) => {
                    self.waiting = Some(Instant::now() + delay);
                    let waker = context.waker().clone();
                    tokio::spawn(async move {
                        tokio::time::sleep(delay).await;
                        waker.wake();
                    });
                    Poll::Pending
                }
                Some(Step::TakesOnly(count)) => Poll::Ready(Ok(count.min(data.len()))),
                Some(Step::Takes) | None => Poll::Ready(Ok(data.len())),
            }
        }

        fn poll_flush(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<io::Result<()>> {
            Poll::Ready(Ok(()))
        }

        fn poll_shutdown(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<io::Result<()>> {
            Poll::Ready(Ok(()))
        }
    }

    #[tokio::test(start_paused = true)]
    async fn writes_taken_too_slowly_run_out_of_time_inside_the_idle_timeout() {
        let wait = Duration::from_millis(80);
        let timeout = Duration::from_millis(100);
        // No floor: each write waits less than the timeout, so all succeed.
        let mut stream =
            SendDeadline::new(Scripted::new((0..10).map(|_| Step::Blocks(wait))), timeout);
        for _ in 0..10 {
            stream.write_all(b"0123456789").await.unwrap();
        }
        // A floor of 1,000 bytes a second: ten bytes earn 10 ms. The first
        // write waits 80 ms of the 100 allowed; the second has 30 ms left.
        let mut stream =
            SendDeadline::new(Scripted::new((0..10).map(|_| Step::Blocks(wait))), timeout)
                .at_least(1000);
        stream.write_all(b"0123456789").await.unwrap();
        let began = Instant::now();
        let error = stream.write_all(b"0123456789").await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("too slowly"), "{error}");
        assert_eq!(began.elapsed(), Duration::from_millis(30));
        // A peer that takes enough each time is never cut off: 1,000 bytes
        // earn a second, more than the 80 ms each write waits.
        let mut stream =
            SendDeadline::new(Scripted::new((0..50).map(|_| Step::Blocks(wait))), timeout)
                .at_least(1000);
        for _ in 0..50 {
            stream.write_all(&[0u8; 1000]).await.unwrap();
        }
        // A peer that never takes anything is still told it stopped reading.
        let mut stream = SendDeadline::new(
            Scripted::new([Step::Blocks(Duration::from_secs(3600))]),
            timeout,
        )
        .at_least(1000);
        let error = stream.write_all(b"0123456789").await.unwrap_err();
        assert!(error.to_string().contains("stopped reading"), "{error}");
    }

    #[tokio::test(start_paused = true)]
    async fn immediately_taken_frames_keep_the_response_send_floor() {
        let steps = (0..32).flat_map(|_| [Step::Blocks(Duration::from_millis(80)), Step::Takes]);
        let mut stream = SendDeadline::new(Scripted::new(steps), Duration::from_millis(100))
            .at_least(8 * 1024 * 1024);
        let frame = vec![0u8; 64 * 1024];
        stream.write_all(&frame).await.unwrap();
        stream.write_all(&frame).await.unwrap();
        // The next immediate frame must not erase the first 80 ms blocked.
        // The old reset completed all 4 MiB in 2.56 s, despite the floor
        // allowing only 600 ms including grace for that entire response.
        let error = stream.write_all(&frame).await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("too slowly"), "{error}");
    }

    #[tokio::test(start_paused = true)]
    async fn multiplexed_socket_bursts_keep_their_existing_reset() {
        let steps = (0..32).flat_map(|_| [Step::Blocks(Duration::from_millis(80)), Step::Takes]);
        let mut stream = SendDeadline::new(Scripted::new(steps), Duration::from_millis(100))
            .at_least_per_write_burst(8 * 1024 * 1024);
        let frame = vec![0u8; 64 * 1024];
        let began = Instant::now();
        for _ in 0..64 {
            stream.write_all(&frame).await.unwrap();
        }
        assert_eq!(began.elapsed(), Duration::from_millis(2560));
    }

    #[tokio::test(start_paused = true)]
    async fn multiplexed_socket_headers_still_have_a_send_floor() {
        let steps = (0..10).map(|_| Step::Blocks(Duration::from_millis(80)));
        let mut stream = SendDeadline::new(Scripted::new(steps), Duration::from_millis(100))
            .at_least_per_write_burst(1000);
        stream.write_all(b"header").await.unwrap();
        let error = stream.write_all(b"header").await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("too slowly"), "{error}");
    }

    #[tokio::test(start_paused = true)]
    async fn partial_writes_keep_the_response_send_floor() {
        let wait = Duration::from_millis(80);
        let timeout = Duration::from_millis(100);
        // A write taken only in part has not caught up: its rest blocks, and
        // the spell goes on (80 ms waited, 30 ms left of 100 + 10 + 4).
        let mut stream = SendDeadline::new(
            Scripted::new([Step::Blocks(wait), Step::TakesOnly(4), Step::Blocks(wait)]),
            timeout,
        )
        .at_least(1000);
        stream.write_all(b"0123456789").await.unwrap();
        let began = Instant::now();
        let error = stream.write_all(b"0123456789").await.unwrap_err();
        assert!(error.to_string().contains("too slowly"), "{error}");
        assert_eq!(began.elapsed(), Duration::from_millis(34));
    }

    #[tokio::test(start_paused = true)]
    async fn producer_pauses_do_not_add_to_blocked_time_or_erase_it() {
        let timeout = Duration::from_millis(100);
        // Time between writes, when nothing waits for the peer, is free.
        let mut stream = SendDeadline::new(
            Scripted::new([
                Step::Blocks(Duration::from_millis(80)),
                Step::Blocks(Duration::from_millis(20)),
            ]),
            timeout,
        )
        .at_least(1000);
        stream.write_all(b"0123456789").await.unwrap();
        tokio::time::sleep(Duration::from_secs(600)).await;
        stream.write_all(b"0123456789").await.unwrap();
        let slow = stream.slow.as_ref().unwrap();
        assert_eq!(slow.waited, Duration::from_millis(100));
        assert_eq!(slow.taken, 20);
    }

    /// Exact-length frames, optionally waiting for their producer between them.
    struct PausedFrames {
        left: u64,
        pause: Duration,
        waiting: Option<Pin<Box<Sleep>>>,
    }

    impl http_body::Body for PausedFrames {
        type Data = Bytes;
        type Error = std::convert::Infallible;

        fn poll_frame(
            mut self: Pin<&mut Self>,
            cx: &mut Context<'_>,
        ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
            if self.left == 0 {
                return Poll::Ready(None);
            }
            if let Some(waiting) = self.waiting.as_mut() {
                std::task::ready!(waiting.as_mut().poll(cx));
            }
            self.left -= 1;
            self.waiting =
                (!self.pause.is_zero()).then(|| Box::pin(tokio::time::sleep(self.pause)));
            Poll::Ready(Some(Ok(Frame::data(Bytes::from(vec![0u8; 64 * 1024])))))
        }

        fn size_hint(&self) -> SizeHint {
            SizeHint::with_exact(self.left * 64 * 1024)
        }
    }

    #[tokio::test(start_paused = true)]
    async fn large_response_frames_keep_the_floor_across_producer_polls() {
        for pause in [Duration::ZERO, Duration::from_millis(1)] {
            let steps = std::iter::once(Step::Takes).chain(
                (0..32).flat_map(|_| [Step::Blocks(Duration::from_millis(80)), Step::Takes]),
            );
            let mut stream = SendDeadline::new(Scripted::new(steps), Duration::from_millis(100))
                .at_least(8 * 1024 * 1024);
            let body = Body::new(PausedFrames {
                left: 64,
                pause,
                waiting: None,
            });
            let error = write_response(
                &mut stream,
                Response::new(body),
                &DirectHeaders::default(),
                &Method::GET,
                Version::HTTP_11,
                true,
                &mut Vec::new(),
            )
            .await
            .err()
            .expect("a ready or briefly paused producer must not erase the send floor");
            assert_eq!(error.kind(), io::ErrorKind::TimedOut);
            assert!(error.to_string().contains("too slowly"), "{error}");
        }
    }

    #[tokio::test(start_paused = true)]
    async fn streamed_response_producer_idle_is_not_send_time() {
        let steps = [Step::Takes, Step::Blocks(Duration::from_millis(80))];
        let mut stream = SendDeadline::new(Scripted::new(steps), Duration::from_millis(100))
            .at_least(8 * 1024 * 1024);
        let body = Body::new(PausedFrames {
            left: 5,
            pause: Duration::from_secs(600),
            waiting: None,
        });
        write_response(
            &mut stream,
            Response::new(body),
            &DirectHeaders::default(),
            &Method::GET,
            Version::HTTP_11,
            true,
            &mut Vec::new(),
        )
        .await
        .unwrap();
        assert!(stream.slow.is_none(), "the response ended");
    }

    #[tokio::test(start_paused = true)]
    async fn responses_on_one_connection_have_independent_send_floors() {
        let steps = (0..4).map(|_| Step::Blocks(Duration::from_millis(80)));
        let mut stream = SendDeadline::new(Scripted::new(steps), Duration::from_millis(100))
            .at_least(8 * 1024 * 1024);
        for fast in [false, false, true, true] {
            if fast {
                let json = crate::bridge::JsonReply::new(StatusCode::OK, b"{}".to_vec());
                write_json(
                    &mut stream,
                    json,
                    &DirectHeaders::default(),
                    true,
                    &mut Vec::new(),
                )
                .await
                .unwrap();
            } else {
                write_response(
                    &mut stream,
                    Response::new(Body::from("ok")),
                    &DirectHeaders::default(),
                    &Method::GET,
                    Version::HTTP_11,
                    true,
                    &mut Vec::new(),
                )
                .await
                .unwrap();
            }
            assert!(
                stream.slow.is_none(),
                "a completed response retained its rate accounting"
            );
        }
    }

    #[tokio::test]
    async fn a_reader_below_the_floor_is_disconnected_and_one_above_it_is_not() {
        async fn read_at(pause: Duration, floor: u64) -> io::Result<usize> {
            let (mut client, server) = tokio::io::duplex(1024);
            let mut server = SendDeadline::new(server, Duration::from_millis(150)).at_least(floor);
            let writer = tokio::spawn(async move {
                server.write_all(&vec![b'y'; 64 * 1024]).await?;
                server.shutdown().await
            });
            let mut received = 0;
            let mut chunk = [0u8; 1024];
            loop {
                tokio::time::sleep(pause).await;
                match client.read(&mut chunk).await {
                    Ok(0) | Err(_) => break,
                    Ok(read) => received += read,
                }
            }
            writer.await.unwrap().map(|()| received)
        }
        // About 25 KiB a second against a floor of 1 MiB a second: inside
        // the idle timeout every time, and cut off all the same.
        let error = read_at(Duration::from_millis(40), 1 << 20)
            .await
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("too slowly"), "{error}");
        // The same reader against a floor it meets takes its 2.5 seconds.
        assert_eq!(
            read_at(Duration::from_millis(40), 4096).await.unwrap(),
            64 * 1024
        );
    }

    #[tokio::test]
    async fn large_exact_length_bodies_are_written_as_frames_arrive() {
        let (mut client, server) = tokio::io::duplex(1 << 20);
        let mut server = timed(server);
        let first = Bytes::from(vec![b'x'; 64 * 1024]);
        let body = Body::new(Stalled(Some(first.clone()), 4 * 1024 * 1024));
        let writer = tokio::spawn(async move {
            let _ = write_response(
                &mut server,
                Response::new(body),
                &DirectHeaders::default(),
                &Method::GET,
                Version::HTTP_11,
                true,
                &mut Vec::new(),
            )
            .await;
        });
        let mut received = Vec::new();
        let mut buffer = vec![0; 1 << 16];
        let read = async {
            while !received.ends_with(&first[..]) {
                let read = client.read(&mut buffer).await.unwrap();
                assert!(read > 0);
                received.extend_from_slice(&buffer[..read]);
            }
        };
        tokio::time::timeout(Duration::from_secs(5), read)
            .await
            .expect("the first frame arrives before the body completes");
        let text = String::from_utf8_lossy(&received);
        assert!(text.contains("content-length: 4194304\r\n"), "{text}");
        writer.abort();
    }

    async fn written(response: Response<Body>, direct: &DirectHeaders) -> String {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let mut server = timed(server);
        write_response(
            &mut server,
            response,
            direct,
            &Method::GET,
            Version::HTTP_11,
            true,
            &mut Vec::new(),
        )
        .await
        .unwrap();
        drop(server);
        let mut output = Vec::new();
        client.read_to_end(&mut output).await.unwrap();
        String::from_utf8(output).unwrap()
    }

    async fn written_json(json: crate::bridge::JsonReply, direct: &DirectHeaders) -> String {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let mut server = timed(server);
        let len = json.body.len();
        let mut out = Vec::new();
        let next = write_json(&mut server, json, direct, true, &mut out)
            .await
            .unwrap();
        assert!(matches!(next, Next::KeepAlive));
        drop(server);
        let mut output = Vec::new();
        client.read_to_end(&mut output).await.unwrap();
        if len > JSON_REPLY_COPY_LIMIT {
            assert_eq!(out, output[..output.len() - len]);
        }
        String::from_utf8(output).unwrap()
    }

    fn without_date(text: String) -> String {
        text.lines()
            .filter(|line| !line.starts_with("date: "))
            .collect::<Vec<_>>()
            .join("\n")
    }

    #[tokio::test(start_paused = true)]
    async fn compact_json_reports_delivery_and_abandonment_to_background_work() {
        use pyo3::prelude::*;
        Python::initialize();
        for (delivered, stalled_flush) in [(true, false), (false, false), (false, true)] {
            let (json, events) = Python::attach(|py| {
                let module = PyModule::from_code(
                    py,
                    c"events = []\nclass Done:\n def add_done_callback(self, callback): callback(self)\ndef start(handles, sent):\n events.append(sent)\n return Done()\n",
                    c"delivery_test.py",
                    c"delivery_test",
                ).unwrap();
                let mut json = crate::bridge::JsonReply::new(StatusCode::OK, b"{}".to_vec());
                json.after = Some(crate::deferred::AfterResponse::new(
                    module.getattr("start").unwrap().unbind(),
                    Vec::new(),
                    None,
                ));
                (json, module.getattr("events").unwrap().unbind())
            });
            Python::attach(|py| assert_eq!(events.bind(py).len().unwrap(), 0));
            if delivered {
                written_json(json, &DirectHeaders::default()).await;
            } else if stalled_flush {
                // The transport accepts every plaintext byte but the final
                // flush times out. The task must still observe abandonment.
                let mut server = SendDeadline::new(
                    Draining {
                        left: 100,
                        delay: Duration::from_secs(60),
                    },
                    Duration::from_secs(1),
                );
                let result = write_json(
                    &mut server,
                    json,
                    &DirectHeaders::default(),
                    true,
                    &mut Vec::new(),
                )
                .await;
                assert!(matches!(result, Err(error) if error.kind() == io::ErrorKind::TimedOut));
            } else {
                let (client, server) = tokio::io::duplex(1 << 16);
                let mut server = timed(server);
                drop(client);
                assert!(
                    write_json(
                        &mut server,
                        json,
                        &DirectHeaders::default(),
                        true,
                        &mut Vec::new()
                    )
                    .await
                    .is_err()
                );
            }
            Python::attach(|py| {
                assert_eq!(
                    events.bind(py).extract::<Vec<bool>>().unwrap(),
                    vec![delivered]
                );
            });
        }
    }

    #[tokio::test]
    async fn json_replies_are_written_as_the_general_path_writes_them() {
        for direct in [
            DirectHeaders::default(),
            DirectHeaders {
                request_id: Some(HeaderValue::from_static("rid-1")),
                security: true,
                fast: None,
                ..DirectHeaders::default()
            },
        ] {
            for (status, body) in [
                (StatusCode::OK, &b"{\"ok\":true}"[..]),
                (StatusCode::CREATED, b"[1,2,3]"),
                (StatusCode::NOT_FOUND, b"{\"detail\":\"x\"}"),
                (StatusCode::IM_A_TEAPOT, &[b'1'; JSON_REPLY_COPY_LIMIT]),
                (StatusCode::IM_A_TEAPOT, &[b'1'; JSON_REPLY_COPY_LIMIT + 1]),
            ] {
                let general = written(
                    crate::bridge::JsonReply::new(status, body.to_vec()).into_response(),
                    &direct,
                )
                .await;
                let fast = written_json(
                    crate::bridge::JsonReply::new(status, body.to_vec()),
                    &direct,
                )
                .await;
                assert_eq!(without_date(fast), without_date(general));
            }
        }
    }

    #[tokio::test]
    async fn closing_json_replies_match_the_general_writer() {
        for with_headers in [false, true] {
            let make_reply = || {
                let mut json =
                    crate::bridge::JsonReply::new(StatusCode::CREATED, b"{\"ok\":true}".to_vec());
                if with_headers {
                    json.headers = Some(Box::new(axum::http::HeaderMap::from_iter([
                        (
                            header::CONTENT_TYPE,
                            HeaderValue::from_static("application/json"),
                        ),
                        (header::SET_COOKIE, HeaderValue::from_static("a=1")),
                        (header::SET_COOKIE, HeaderValue::from_static("b=2")),
                    ])));
                }
                json
            };
            let direct = DirectHeaders {
                security: true,
                request_id: Some(HeaderValue::from_static("closing-1")),
                ..DirectHeaders::default()
            };
            let mut outputs = Vec::new();
            for fast in [false, true] {
                let (mut client, server) = tokio::io::duplex(1 << 16);
                let mut server = timed(server);
                let mut out = Vec::new();
                let next = if fast {
                    write_json(&mut server, make_reply(), &direct, false, &mut out).await
                } else {
                    write_response(
                        &mut server,
                        make_reply().into_response(),
                        &direct,
                        &Method::GET,
                        Version::HTTP_11,
                        false,
                        &mut out,
                    )
                    .await
                }
                .unwrap();
                assert!(matches!(next, Next::Close));
                drop(server);
                let mut bytes = Vec::new();
                client.read_to_end(&mut bytes).await.unwrap();
                outputs.push(without_date(String::from_utf8(bytes).unwrap()));
            }
            assert_eq!(outputs[0], outputs[1]);
            assert!(outputs[1].contains("connection: close"));
        }
    }

    #[tokio::test]
    async fn a_prompt_response_leaves_the_clock_reading_for_the_next_head_wait() {
        WRITTEN_AT.set(None);
        let before = std::time::Instant::now();
        let output = written(Response::new(Body::from("ok")), &DirectHeaders::default()).await;
        assert!(output.contains("date: "), "{output}");
        let at = WRITTEN_AT.take().expect("a reading is left");
        assert!(at >= before && at <= std::time::Instant::now());
        assert_eq!(WRITTEN_AT.take(), None, "taken once");
    }

    #[tokio::test]
    async fn a_prompt_json_reply_leaves_the_clock_reading_for_the_next_head_wait() {
        WRITTEN_AT.set(None);
        let before = std::time::Instant::now();
        let output = written_json(
            crate::bridge::JsonReply::new(StatusCode::OK, b"{}".to_vec()),
            &DirectHeaders::default(),
        )
        .await;
        assert!(output.contains("date: "), "{output}");
        let at = WRITTEN_AT.take().expect("a reading is left");
        assert!(at >= before && at <= std::time::Instant::now());
    }

    #[tokio::test]
    async fn a_response_that_waited_leaves_no_clock_reading() {
        // A client that does not read: the write blocks on a full pipe, so
        // the reading from before the wait must not start the next head wait.
        WRITTEN_AT.set(None);
        let (mut client, server) = tokio::io::duplex(64);
        let mut server = timed(server);
        let mut body = vec![b'x'; 4096];
        body.shrink_to_fit();
        let writer = tokio::spawn(async move {
            write_response(
                &mut server,
                Response::new(Body::from(body)),
                &DirectHeaders::default(),
                &Method::GET,
                Version::HTTP_11,
                true,
                &mut Vec::new(),
            )
            .await
            .unwrap();
            WRITTEN_AT.take()
        });
        tokio::time::sleep(Duration::from_millis(20)).await;
        let mut sink = Vec::new();
        client.read_to_end(&mut sink).await.unwrap();
        assert!(sink.len() > 4096);
        assert_eq!(writer.await.unwrap(), None);
    }

    #[tokio::test]
    async fn a_streamed_response_leaves_no_clock_reading() {
        WRITTEN_AT.set(None);
        let (mut client, server) = tokio::io::duplex(1 << 20);
        let mut server = timed(server);
        let size = 2 * GATHER_LIMIT as usize;
        let writer = tokio::spawn(async move {
            write_response(
                &mut server,
                Response::new(Body::from(vec![b'x'; size])),
                &DirectHeaders::default(),
                &Method::GET,
                Version::HTTP_11,
                true,
                &mut Vec::new(),
            )
            .await
            .unwrap();
            WRITTEN_AT.take()
        });
        let mut sink = Vec::new();
        while sink.len() < size {
            let mut chunk = vec![0; 1 << 16];
            let read = client.read(&mut chunk).await.unwrap();
            assert!(read > 0);
            sink.extend_from_slice(&chunk[..read]);
        }
        assert_eq!(writer.await.unwrap(), None);
    }

    #[tokio::test]
    async fn coalesced_stream_frames_hold_byte_permits_until_written() {
        for ready_with_head in [true, false] {
            let budget = crate::budget::ByteBudget::new(1024);
            let (sender, receiver) = mpsc::channel(2);
            let body = Body::new(StreamedBody {
                receiver,
                demand: mpsc::channel(1).0,
                size: None,
                done: false,
            });
            let (mut client, server) = tokio::io::duplex(256);
            let mut writer = Box::pin(async move {
                write_response(
                    &mut timed(server),
                    Response::new(body),
                    &DirectHeaders::default(),
                    &Method::GET,
                    Version::HTTP_11,
                    true,
                    &mut Vec::new(),
                )
                .await
            });
            if !ready_with_head {
                // The whole head fits. The writer is waiting for its first frame.
                assert!(
                    std::future::poll_fn(|cx| Poll::Ready(writer.as_mut().poll(cx)))
                        .await
                        .is_pending()
                );
            }
            for byte in *b"ab" {
                sender
                    .try_send(Ok(budget.own(vec![byte; 512]).unwrap()))
                    .unwrap();
            }
            // Both frames have moved from the body into the blocked write.
            assert!(
                std::future::poll_fn(|cx| Poll::Ready(writer.as_mut().poll(cx)))
                    .await
                    .is_pending()
            );
            assert_eq!(sender.capacity(), 2);
            assert_eq!(budget.available(), 0);
            drop(sender);
            let mut received = Vec::new();
            let (written, read) = tokio::join!(writer, client.read_to_end(&mut received));
            written.unwrap();
            read.unwrap();
            assert!(received.ends_with(b"\r\n0\r\n\r\n"));
            assert_eq!(budget.available(), 1024);
        }
    }

    #[tokio::test]
    async fn large_stream_frames_do_not_grow_the_http1_output_buffer() {
        for version in [Version::HTTP_10, Version::HTTP_11] {
            let (sender, receiver) = mpsc::channel(2);
            let large = Bytes::from(vec![b'x'; 4 * INLINE_BODY]);
            sender.try_send(Ok(Bytes::from_static(b"start"))).unwrap();
            sender.try_send(Ok(large.clone())).unwrap();
            drop(sender);
            let body = Body::new(StreamedBody {
                receiver,
                demand: mpsc::channel(1).0,
                size: None,
                done: false,
            });
            let (mut client, server) = tokio::io::duplex(large.len() + 1024);
            let mut out = Vec::new();
            write_response(
                &mut timed(server),
                Response::new(body),
                &DirectHeaders::default(),
                &Method::GET,
                version,
                true,
                &mut out,
            )
            .await
            .unwrap();
            assert!(out.capacity() < INLINE_BODY);
            let mut received = Vec::new();
            client.read_to_end(&mut received).await.unwrap();
            let head_end = received.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 4;
            let mut expected = Vec::new();
            if version == Version::HTTP_11 {
                expected
                    .extend_from_slice(format!("5\r\nstart\r\n{:x}\r\n", large.len()).as_bytes());
            } else {
                expected.extend_from_slice(b"start");
            }
            expected.extend_from_slice(&large);
            if version == Version::HTTP_11 {
                expected.extend_from_slice(b"\r\n0\r\n\r\n");
            }
            assert_eq!(&received[head_end..], expected);
        }
    }

    #[tokio::test]
    async fn direct_headers_replace_the_applications_values() {
        let direct = DirectHeaders {
            request_id: Some(HeaderValue::from_static("rid-1")),
            security: true,
            fast: None,
            received: None,
            ..DirectHeaders::default()
        };
        let mut response = Response::new(Body::from("ok"));
        let headers = response.headers_mut();
        headers.insert(header::CONTENT_TYPE, HeaderValue::from_static("text/plain"));
        headers.insert(
            header::X_FRAME_OPTIONS,
            HeaderValue::from_static("SAMEORIGIN"),
        );
        headers.append(header::X_FRAME_OPTIONS, HeaderValue::from_static("ALLOW"));
        headers.insert("x-request-id", HeaderValue::from_static("from-app"));
        headers.insert("x-other", HeaderValue::from_static("kept"));
        let output = written(response, &direct).await;
        for line in [
            "content-type: text/plain\r\n",
            "x-other: kept\r\n",
            "x-request-id: rid-1\r\n",
            "x-content-type-options: nosniff\r\n",
            "x-frame-options: DENY\r\n",
            "referrer-policy: no-referrer\r\n",
            "content-length: 2\r\n",
        ] {
            assert_eq!(output.matches(line).count(), 1, "{line:?} in {output}");
        }
        assert_eq!(output.matches("x-frame-options").count(), 1, "{output}");
        assert_eq!(output.matches("x-request-id").count(), 1, "{output}");
        assert!(output.ends_with("\r\n\r\nok"), "{output}");
        // Without direct headers the application's values pass through.
        let mut response = Response::new(Body::empty());
        response.headers_mut().insert(
            header::X_FRAME_OPTIONS,
            HeaderValue::from_static("SAMEORIGIN"),
        );
        let output = written(response, &DirectHeaders::default()).await;
        assert!(
            output.contains("x-frame-options: SAMEORIGIN\r\n"),
            "{output}"
        );
        assert!(!output.contains("nosniff"), "{output}");
        // A 1xx final response becomes a bare 500, as before.
        let mut response = Response::new(Body::empty());
        *response.status_mut() = StatusCode::CONTINUE;
        let output = written(response, &direct).await;
        assert!(output.starts_with("HTTP/1.1 500 "), "{output}");
        assert!(!output.contains("x-frame-options"), "{output}");
    }

    #[tokio::test]
    async fn pipelined_requests_are_answered_in_order_on_one_connection() {
        let output = respond(
            "GET / HTTP/1.1\r\nhost: a\r\n\r\nPOST /echo HTTP/1.1\r\nhost: a\r\ncontent-length: 3\r\n\r\nxyz",
        )
        .await;
        let first = output.find("hello").unwrap();
        let second = output.find("\r\n\r\nxyz").unwrap();
        assert!(first < second);
        assert_eq!(output.matches("HTTP/1.1 200 OK\r\n").count(), 2);
        assert!(!output.contains("connection: close"));
    }

    #[tokio::test]
    async fn chunked_request_bodies_are_decoded() {
        let output = respond(
            "POST /echo HTTP/1.1\r\nhost: a\r\ntransfer-encoding: chunked\r\n\r\n3;ext=1\r\nabc\r\n2\r\nde\r\n0\r\ntrailer: x\r\n\r\n",
        )
        .await;
        assert!(output.starts_with("HTTP/1.1 200 OK\r\n"), "{output}");
        assert!(output.contains("content-length: 5\r\n"));
        assert!(output.ends_with("\r\n\r\nabcde"));
    }

    #[tokio::test]
    async fn bodies_of_unknown_length_are_sent_chunked() {
        let output = respond("GET /stream HTTP/1.1\r\nhost: a\r\n\r\n").await;
        assert!(
            output.contains("transfer-encoding: chunked\r\n"),
            "{output}"
        );
        assert!(output.ends_with("\r\n\r\n2\r\nab\r\n3\r\ncde\r\n0\r\n\r\n"));
        // HTTP/1.0 cannot chunk, so the body is delimited by closing instead.
        let output = respond("GET /stream HTTP/1.0\r\n\r\n").await;
        assert!(!output.contains("transfer-encoding"), "{output}");
        assert!(output.ends_with("\r\n\r\nabcde"));
        // A body that ends by closing cannot be kept alive, even on request:
        // the second request is never answered and the head does not claim
        // otherwise.
        let output =
            respond("GET /stream HTTP/1.0\r\nconnection: keep-alive\r\n\r\nGET / HTTP/1.0\r\n\r\n")
                .await;
        assert_eq!(output.matches("200 OK").count(), 1, "{output}");
        assert!(!output.contains("keep-alive"), "{output}");
        assert!(output.ends_with("\r\n\r\nabcde"));
    }

    #[tokio::test]
    async fn close_and_http10_requests_end_the_connection() {
        let output = respond(
            "GET / HTTP/1.1\r\nhost: a\r\nconnection: close\r\n\r\nGET / HTTP/1.1\r\nhost: a\r\n\r\n",
        )
        .await;
        assert_eq!(output.matches("HTTP/1.1 200 OK").count(), 1);
        assert!(output.contains("connection: close\r\n"));
        let output = respond("GET / HTTP/1.0\r\n\r\nGET / HTTP/1.0\r\n\r\n").await;
        assert_eq!(output.matches("200 OK").count(), 1);
        let output =
            respond("GET / HTTP/1.0\r\nconnection: keep-alive\r\n\r\nGET / HTTP/1.0\r\n\r\n").await;
        assert_eq!(output.matches("200 OK").count(), 2);
        assert!(output.contains("connection: keep-alive\r\n"));
    }

    #[tokio::test]
    async fn head_responses_keep_the_length_and_drop_the_body() {
        let output = respond("HEAD / HTTP/1.1\r\nhost: a\r\n\r\n").await;
        assert!(output.contains("content-length: 5\r\n"), "{output}");
        assert!(output.ends_with("\r\n\r\n"));
    }

    #[tokio::test]
    async fn expect_continue_is_answered_only_when_the_body_is_awaited() {
        // The body already arrived with the head, so no interim response is due.
        let output = respond(
            "POST /echo HTTP/1.1\r\nhost: a\r\ncontent-length: 2\r\nexpect: 100-continue\r\n\r\nok",
        )
        .await;
        assert!(output.starts_with("HTTP/1.1 200 OK"), "{output}");
        // A client that waits for permission gets it before sending the body.
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        tokio::spawn(serve(
            timed(server),
            peer,
            app(),
            config(),
            stop,
            || {},
            async |_, _| {},
        ));
        client
            .write_all(b"POST /echo HTTP/1.1\r\nhost: a\r\ncontent-length: 2\r\nexpect: 100-continue\r\n\r\n")
            .await
            .unwrap();
        let interim = b"HTTP/1.1 100 Continue\r\n\r\n";
        let mut received = vec![0; interim.len()];
        client.read_exact(&mut received).await.unwrap();
        assert_eq!(received, interim);
        client.write_all(b"ok").await.unwrap();
        client.shutdown().await.unwrap();
        let mut output = Vec::new();
        client.read_to_end(&mut output).await.unwrap();
        assert!(output.starts_with(b"HTTP/1.1 200 OK") && output.ends_with(b"\r\n\r\nok"));
    }

    #[tokio::test]
    async fn malformed_and_oversized_heads_are_rejected_and_closed() {
        let output = respond("GET / HTTP/1.1\r\nbad header\r\n\r\nGET / HTTP/1.1\r\n\r\n").await;
        assert!(
            output.starts_with("HTTP/1.1 400 Bad Request\r\n"),
            "{output}"
        );
        assert_eq!(output.matches("HTTP/1.1").count(), 1);
        let long = format!("GET / HTTP/1.1\r\nx: {}\r\n\r\n", "a".repeat(2048));
        let output = respond(&long).await;
        assert!(output.starts_with("HTTP/1.1 431 "), "{output}");
        let output = respond("GET / HTTP/1.1\r\nhost: a").await;
        assert!(output.starts_with("HTTP/1.1 400 "), "{output}");
    }

    #[tokio::test]
    async fn a_refused_head_reads_what_its_client_is_still_sending() {
        // More headers than allowed is known before the head has ended, and
        // the rest of it arrives after the answer. A connection that stopped
        // reading then was reset under it, and on Windows its client lost the
        // 431. Here the pipe holds less than the rest: a server that is not
        // reading leaves the client's write waiting, one that has gone makes
        // it fail.
        let (mut client, server) = tokio::io::duplex(256);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let task = tokio::spawn(async move {
            serve(
                timed(server),
                peer,
                app(),
                config(),
                stop,
                || {},
                async |_, _| {},
            )
            .await;
        });
        let mut head = b"GET / HTTP/1.1\r\nhost: a\r\n".to_vec();
        for _ in 0..=config().max_headers {
            head.extend_from_slice(b"x: y\r\n");
        }
        client.write_all(&head).await.unwrap();
        let mut answer = vec![0; 32];
        client.read_exact(&mut answer).await.unwrap();
        assert!(answer.starts_with(b"HTTP/1.1 431 "), "{answer:?}");
        let rest = b"z: z\r\n".repeat(200);
        tokio::time::timeout(Duration::from_millis(400), client.write_all(&rest))
            .await
            .expect("the server reads the rest of the head")
            .expect("the server is still there to read it");
        client.shutdown().await.unwrap();
        let mut output = Vec::new();
        client.read_to_end(&mut output).await.unwrap();
        task.await.unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn a_refused_head_does_not_linger_for_ever() {
        // A client that keeps the connection open and sends nothing more is
        // let go after LINGER; one that keeps sending, after LINGER_BYTES.
        for keeps_sending in [false, true] {
            let (mut client, server) = tokio::io::duplex(1 << 20);
            let (_stop, stop) = watch::channel(false);
            let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
            let task = tokio::spawn(async move {
                serve(
                    timed(server),
                    peer,
                    app(),
                    config(),
                    stop,
                    || {},
                    async |_, _| {},
                )
                .await;
            });
            client
                .write_all(b"GET / HTTP/1.1\r\nbad header\r\n\r\n")
                .await
                .unwrap();
            if keeps_sending {
                client
                    .write_all(&vec![b'a'; LINGER_BYTES + 4096])
                    .await
                    .unwrap();
            }
            let began = Instant::now();
            task.await.unwrap();
            let waited = began.elapsed();
            if keeps_sending {
                assert!(waited < LINGER, "{waited:?}");
            } else {
                assert!(waited >= LINGER && waited < LINGER * 2, "{waited:?}");
            }
            drop(client);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_request_answered_before_its_body_is_read_off_the_wire() {
        // `POST /` is refused as soon as its head is read. Closing then
        // would reset a client that is still sending, which can cost it the
        // answer, so the server reads the rest: through a pipe this small
        // the megabyte can only be written if it does.
        let (mut client, server) = tokio::io::duplex(4096);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let task = tokio::spawn(async move {
            serve(
                timed(server),
                peer,
                app(),
                config(),
                stop,
                || {},
                async |_, _| {},
            )
            .await;
        });
        client
            .write_all(b"POST / HTTP/1.1\r\nhost: a\r\ncontent-length: 1048576\r\n\r\n")
            .await
            .unwrap();
        client.write_all(&vec![b'a'; 1 << 20]).await.unwrap();
        client.shutdown().await.unwrap();
        let mut answer = Vec::new();
        client.read_to_end(&mut answer).await.unwrap();
        let answer = String::from_utf8(answer).unwrap();
        assert!(answer.starts_with("HTTP/1.1 405 "), "{answer}");
        assert!(answer.contains("connection: close\r\n"), "{answer}");
        task.await.unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn an_unread_body_is_not_read_for_ever() {
        // A client that stops sending without closing is let go after
        // LINGER, one that never stops after LINGER_BODY, and one whose
        // whole body arrived with its head is not waited for at all.
        #[derive(Clone, Copy, PartialEq)]
        enum Client {
            Silent,
            Endless,
            Complete,
        }
        for kind in [Client::Silent, Client::Endless, Client::Complete] {
            let (mut client, server) = tokio::io::duplex(4096);
            let (_stop, stop) = watch::channel(false);
            let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
            let task = tokio::spawn(async move {
                serve(
                    timed(server),
                    peer,
                    app(),
                    config(),
                    stop,
                    || {},
                    async |_, _| {},
                )
                .await;
            });
            let began = Instant::now();
            if kind == Client::Complete {
                client
                    .write_all(b"POST / HTTP/1.1\r\nhost: a\r\ncontent-length: 2\r\n\r\nab")
                    .await
                    .unwrap();
            } else {
                client
                    .write_all(b"POST / HTTP/1.1\r\nhost: a\r\ncontent-length: 1048576\r\n\r\n")
                    .await
                    .unwrap();
            }
            let (mut reading, mut writing) = tokio::io::split(client);
            let sender = tokio::spawn(async move {
                while kind == Client::Endless && writing.write_all(&[b'a'; 512]).await.is_ok() {
                    tokio::time::sleep(LINGER / 5).await;
                }
                // Kept open: only the server's own limits end the exchange.
                writing
            });
            task.await.unwrap();
            let waited = began.elapsed();
            match kind {
                Client::Silent => {
                    assert!(waited >= LINGER && waited < LINGER * 2, "{waited:?}")
                }
                Client::Endless => assert!(
                    waited >= LINGER_BODY && waited < LINGER_BODY + LINGER,
                    "{waited:?}"
                ),
                Client::Complete => assert!(waited < LINGER, "{waited:?}"),
            }
            let mut answer = Vec::new();
            reading.read_to_end(&mut answer).await.unwrap();
            assert!(answer.starts_with(b"HTTP/1.1 405 "));
            drop(sender.await.unwrap());
        }
    }

    #[tokio::test]
    async fn ambiguous_framing_is_rejected() {
        for input in [
            "POST /echo HTTP/1.1\r\nhost: a\r\ncontent-length: 1\r\ncontent-length: 2\r\n\r\nab",
            "POST /echo HTTP/1.1\r\nhost: a\r\ncontent-length: +1\r\n\r\na",
            "POST /echo HTTP/1.1\r\nhost: a\r\ntransfer-encoding: gzip\r\n\r\n",
            "POST /echo HTTP/1.1\r\nhost: a\r\ntransfer-encoding: chunked\r\ncontent-length: 3\r\n\r\n0\r\n\r\n",
            "POST /echo HTTP/1.1\r\nhost: a\r\ntransfer-encoding: chunked\r\n\r\nffffffffffffffffff\r\n",
        ] {
            let output = respond(input).await;
            assert!(output.starts_with("HTTP/1.1 400 "), "{input:?} -> {output}");
            assert_eq!(output.matches("HTTP/1.1").count(), 1, "{input:?}");
        }
    }

    #[tokio::test]
    async fn endless_blank_lines_cannot_outrun_the_header_deadline() {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let config = Config {
            header_timeout: Duration::from_millis(50),
            ..config()
        };
        let served = tokio::spawn(serve(
            timed(server),
            peer,
            app(),
            config,
            stop,
            || {},
            async |_, _| {},
        ));
        let flood = tokio::spawn(async move {
            while client.write_all(b"\r\n\r\n\r\n\r\n").await.is_ok() {
                tokio::task::yield_now().await;
            }
        });
        tokio::time::timeout(Duration::from_secs(2), served)
            .await
            .expect("the deadline closed the connection")
            .unwrap();
        flood.await.unwrap();
    }

    #[tokio::test]
    async fn upgrade_requests_are_replayed_in_full() {
        let input = b"GET /ws HTTP/1.1\r\nhost: a\r\nconnection: upgrade\r\nupgrade: websocket\r\n\r\nafter";
        let (output, upgraded) = exchange_bytes(input).await;
        assert!(output.is_empty());
        assert_eq!(upgraded.unwrap(), input);
    }

    /// Heads whose Host, Transfer-Encoding and Content-Type headers are
    /// refused by the transport (or the parser), with the exact answers
    /// recorded before the parser began to vouch for valid heads itself.
    #[tokio::test]
    async fn head_rejections_are_unchanged() {
        const CLOSE: &str = "connection: close\r\n";
        let cases: &[(&str, &str, &str)] = &[
            // Both framings: the parser's own refusal, in either order.
            (
                "POST /echo HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\nContent-Length: 3\r\n\r\n",
                "400 Bad Request",
                "",
            ),
            (
                "POST /echo HTTP/1.1\r\nHost: a\r\nContent-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n",
                "400 Bad Request",
                "",
            ),
            // `chunked` last is the parser's rule; the transport wants it alone.
            (
                "POST /echo HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n",
                "400 Bad Request",
                "Only a single chunked transfer coding is supported",
            ),
            (
                "POST /echo HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked, gzip\r\n\r\n0\r\n\r\n",
                "400 Bad Request",
                "",
            ),
            (
                "POST /echo HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
                "400 Bad Request",
                "Only a single chunked transfer coding is supported",
            ),
            (
                "GET / HTTP/1.1\r\nHost: a\r\nHost: b\r\n\r\n",
                "400 Bad Request",
                "HTTP/1.1 requires exactly one Host header",
            ),
            (
                "GET / HTTP/1.1\r\n\r\n",
                "400 Bad Request",
                "HTTP/1.1 requires exactly one Host header",
            ),
            (
                "GET / HTTP/1.1\r\nHost: bad host\r\n\r\n",
                "400 Bad Request",
                "Invalid Host header",
            ),
            (
                "GET / HTTP/1.1\r\nHost: a:99999\r\n\r\n",
                "400 Bad Request",
                "Invalid Host header",
            ),
            (
                "POST /echo HTTP/1.1\r\nHost: a\r\nContent-Type: nonsense\r\nContent-Length: 0\r\n\r\n",
                "400 Bad Request",
                "Content-Type must be a single valid media type",
            ),
            (
                "POST /echo HTTP/1.1\r\nHost: a\r\nContent-Type: text/plain\r\nContent-Type: text/plain\r\nContent-Length: 0\r\n\r\n",
                "400 Bad Request",
                "Content-Type must be a single valid media type",
            ),
            (
                "GET http://a/ HTTP/1.1\r\nHost: a\r\n\r\n",
                "400 Bad Request",
                "This server requires origin-form request targets",
            ),
        ];
        for (input, status, detail) in cases {
            let output = respond(input).await;
            assert!(
                output.starts_with(&format!("HTTP/1.1 {status}")),
                "{input:?}: {output}"
            );
            assert!(output.contains(detail), "{input:?}: {output}");
            if !detail.is_empty() {
                assert!(output.contains(CLOSE), "{input:?}: {output}");
            }
            println!("GOLDEN {input:?} => {output:?}");
        }
        // Accepted heads: HTTP/1.0 needs no Host; common media types pass.
        for input in [
            "GET / HTTP/1.0\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: example.com:8080\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: [::1]:80\r\n\r\n",
            "POST /echo HTTP/1.1\r\nHost: a\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: 2\r\n\r\n{}",
            "POST /echo HTTP/1.1\r\nHost: a\r\nContent-Type: multipart/form-data; boundary=x\r\nContent-Length: 2\r\n\r\n{}",
            "POST /echo HTTP/1.1\r\nHost: a\r\nTransfer-Encoding:  Chunked \r\n\r\n2\r\n{}\r\n0\r\n\r\n",
        ] {
            let output = respond(input).await;
            assert!(output.contains(" 200 OK\r\n"), "{input:?}: {output}");
        }
    }

    /// Repeated headers keep the order they were sent in.
    #[tokio::test]
    async fn repeated_headers_keep_their_order() {
        let (mut buffer, config) = (
            BytesMut::from(
                &b"GET / HTTP/1.1\r\nHost: a\r\nX-Tag: 1\r\nCookie: a=1\r\nx-tag: 2\r\nX-Other: z\r\nX-TAG: 3\r\nCookie: b=2\r\n\r\n"[..],
            ),
            config(),
        );
        let parsed = parse_head(&mut buffer, &config, &mut CheckedHost::default())
            .unwrap()
            .unwrap();
        let headers = parsed.request.headers();
        let tags: Vec<_> = headers
            .get_all("x-tag")
            .iter()
            .map(|v| v.to_str().unwrap())
            .collect();
        assert_eq!(tags, ["1", "2", "3"]);
        let cookies: Vec<_> = headers
            .get_all("cookie")
            .iter()
            .map(|v| v.to_str().unwrap())
            .collect();
        assert_eq!(cookies, ["a=1", "b=2"]);
        let names: Vec<_> = headers.keys().map(|n| n.as_str()).collect();
        assert_eq!(names, ["host", "x-tag", "cookie", "x-other"]);
        assert!(parsed.head_checked);
    }

    /// Header positions are kept inline up to a count and in a list beyond
    /// it: heads on either side of that count keep every header, in order.
    #[test]
    fn heads_keep_every_header_whatever_their_number() {
        let config = Config {
            header_timeout: Duration::from_secs(1),
            max_headers: 100,
            max_header_size: 16 * 1024,
        };
        for count in [
            0,
            1,
            Offsets::INLINE - 2,
            Offsets::INLINE - 1,
            Offsets::INLINE,
            Offsets::INLINE + 1,
            Offsets::INLINE + 2,
            99,
        ] {
            // The Host header first, then `count` more: some repeated, with
            // values that tell them apart.
            let mut head = String::from("POST /p?q=1 HTTP/1.1\r\nHost: example.com\r\n");
            let mut expected = vec![("host".to_owned(), "example.com".to_owned())];
            for index in 0..count {
                let name = format!("x-header-{}", index % 7);
                let value = format!("value {index}");
                head.push_str(&format!("{name}: {value}\r\n"));
                expected.push((name, value));
            }
            head.push_str("\r\nrest");
            let mut buffer = BytesMut::from(head.as_str());
            let parsed = parse_head(&mut buffer, &config, &mut CheckedHost::default())
                .unwrap()
                .unwrap();
            assert_eq!(&buffer[..], b"rest");
            // The map keeps each name's values in the order they came.
            for (name, _) in &expected {
                let sent: Vec<&str> = expected
                    .iter()
                    .filter(|(other, _)| other == name)
                    .map(|(_, value)| value.as_str())
                    .collect();
                let kept: Vec<&str> = parsed
                    .request
                    .headers()
                    .get_all(name.as_str())
                    .iter()
                    .map(|value| value.to_str().unwrap())
                    .collect();
                assert_eq!(kept, sent, "{count} headers, {name}");
            }
            assert_eq!(parsed.request.headers().len(), expected.len());
            assert_eq!(parsed.request.uri(), "/p?q=1");
            assert!(parsed.head_checked);
        }
    }

    #[test]
    fn date_cache_rolls_over_at_the_second_boundary() {
        let base = std::time::Instant::now();
        // 2024-05-01 12:00:00.750 UTC, as the injected wall clock.
        let wall = SystemTime::UNIX_EPOCH + Duration::new(1_714_564_800, 750_000_000);
        let wall_reads = std::cell::Cell::new(0);
        let read_wall = |at: Duration| {
            wall_reads.set(wall_reads.get() + 1);
            wall + at
        };
        let mut cache = None;
        let text = |bytes: [u8; 29]| String::from_utf8(bytes.to_vec()).unwrap();

        let first = date_at(&mut cache, base, || read_wall(Duration::ZERO));
        assert_eq!(text(first), "Wed, 01 May 2024 12:00:00 GMT");
        // The rest of the second is served from the cache without a wall read.
        let still = date_at(&mut cache, base + Duration::from_millis(249), || {
            unreachable!("inside the same second")
        });
        assert_eq!(still, first);
        assert_eq!(wall_reads.get(), 1);
        // 250 ms after the first reading the wall clock reaches :01.000.
        let next = date_at(&mut cache, base + Duration::from_millis(250), || {
            read_wall(Duration::from_millis(250))
        });
        assert_eq!(text(next), "Wed, 01 May 2024 12:00:01 GMT");
        assert_eq!(wall_reads.get(), 2);
        // A long idle gap lands in a later second and is formatted afresh.
        let later = date_at(&mut cache, base + Duration::from_secs(90), || {
            read_wall(Duration::from_secs(90))
        });
        assert_eq!(text(later), "Wed, 01 May 2024 12:01:30 GMT");
        assert_eq!(wall_reads.get(), 3);
    }

    #[test]
    fn written_date_header_is_the_current_second() {
        let mut out = Vec::new();
        write_date(&mut out);
        let line = String::from_utf8(out).unwrap();
        let value = line
            .strip_prefix("date: ")
            .and_then(|rest| rest.strip_suffix("\r\n"))
            .unwrap();
        let sent = httpdate::parse_http_date(value).unwrap();
        let skew = SystemTime::now()
            .duration_since(sent)
            .unwrap_or_else(|error| error.duration());
        assert!(skew < Duration::from_secs(2), "{value} is {skew:?} off");
    }

    #[tokio::test]
    async fn a_head_sent_in_two_reads_is_timed_from_the_first_byte() {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let config = Config {
            header_timeout: Duration::from_millis(300),
            ..config()
        };
        let served = tokio::spawn(serve(
            timed(server),
            peer,
            app(),
            config,
            stop,
            || {},
            async |_, _| {},
        ));
        // The second read arrives inside the timeout and completes the head.
        client.write_all(b"GET / HTTP/1.1\r\nhost").await.unwrap();
        tokio::time::sleep(Duration::from_millis(100)).await;
        client.write_all(b": a\r\n\r\n").await.unwrap();
        let mut seen = vec![0; 12];
        client.read_exact(&mut seen).await.unwrap();
        assert_eq!(&seen, b"HTTP/1.1 200");
        // A head that trickles in is not given a fresh deadline by each read.
        let started = std::time::Instant::now();
        client.write_all(b"GET / HTTP/1.1\r\nx-a: ").await.unwrap();
        let mut garbage = 0;
        let outcome = tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                tokio::time::sleep(Duration::from_millis(40)).await;
                if client.write_all(b"b").await.is_err() {
                    return;
                }
                garbage += 1;
            }
        })
        .await;
        assert!(outcome.is_ok(), "the header deadline never closed it");
        served.await.unwrap();
        let waited = started.elapsed();
        assert!(
            garbage > 1 && waited < Duration::from_millis(500),
            "{waited:?}"
        );
    }

    #[tokio::test]
    async fn a_flood_of_blank_lines_is_cut_off_by_the_header_timeout() {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let config = Config {
            header_timeout: Duration::from_millis(200),
            ..config()
        };
        let served = tokio::spawn(serve(
            timed(server),
            peer,
            app(),
            config,
            stop,
            || {},
            async |_, _| {},
        ));
        let started = std::time::Instant::now();
        let flood = tokio::time::timeout(Duration::from_secs(5), async {
            let chunk = b"\r\n".repeat(512);
            loop {
                if client.write_all(&chunk).await.is_err() {
                    return;
                }
                tokio::task::yield_now().await;
            }
        })
        .await;
        assert!(flood.is_ok(), "the header deadline never closed it");
        served.await.unwrap();
        let waited = started.elapsed();
        assert!(
            waited >= Duration::from_millis(150) && waited < Duration::from_millis(700),
            "{waited:?}"
        );
    }

    #[tokio::test]
    async fn the_header_deadline_still_fires_after_renewals_were_skipped() {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        let (_stop, stop) = watch::channel(false);
        let peer = SocketAddr::from(([127, 0, 0, 1], 5000));
        let config = Config {
            header_timeout: Duration::from_millis(150),
            ..config()
        };
        let served = tokio::spawn(serve(
            timed(server),
            peer,
            app(),
            config,
            stop,
            || {},
            async |_, _| {},
        ));
        // Back-to-back requests renew the deadline within the timer's
        // resolution, which `reset_coarse` skips.
        for _ in 0..50 {
            client
                .write_all(b"GET / HTTP/1.1\r\nhost: a\r\n\r\n")
                .await
                .unwrap();
            let mut response = vec![0; 12];
            client.read_exact(&mut response).await.unwrap();
            let mut rest = vec![0; 1];
            // Drain the rest of the response (headers and "hello").
            let mut tail = Vec::new();
            while !tail.ends_with(b"hello") {
                client.read_exact(&mut rest).await.unwrap();
                tail.push(rest[0]);
            }
        }
        let idle = std::time::Instant::now();
        tokio::time::timeout(Duration::from_secs(2), served)
            .await
            .expect("the header deadline closed the idle connection")
            .unwrap();
        let waited = idle.elapsed();
        assert!(
            waited >= Duration::from_millis(100) && waited < Duration::from_millis(400),
            "{waited:?}"
        );
    }

    #[test]
    fn coarse_reset_moves_a_timer_only_past_its_resolution() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap();
        let _guard = runtime.enter();
        let start = Instant::now();
        let mut sleep = Box::pin(tokio::time::sleep_until(start + Duration::from_secs(10)));
        reset_coarse(sleep.as_mut(), start + Duration::from_micros(10_000_500));
        assert_eq!(sleep.deadline(), start + Duration::from_secs(10), "kept");
        reset_coarse(sleep.as_mut(), start + Duration::from_millis(10_002));
        assert_eq!(sleep.deadline(), start + Duration::from_millis(10_002));
        // Skipped renewals do not add up: the target is compared with the
        // deadline the timer holds.
        reset_coarse(sleep.as_mut(), start + Duration::from_micros(10_002_900));
        assert_eq!(sleep.deadline(), start + Duration::from_millis(10_002));
        reset_coarse(sleep.as_mut(), start + Duration::from_micros(10_003_100));
        assert_eq!(sleep.deadline(), start + Duration::from_micros(10_003_100));
    }
}
