//! Native WebSocket (RFC 6455) handshake, framing and session management.
//!
//! The frame codec is implemented here: masking, fragmentation, UTF-8
//! validation, ping/pong and the close handshake never reach Python. Python
//! sees whole messages, delivered in batches through one loop wake-up per
//! batch, and sends through a queue drained by a writer that coalesces queued
//! frames into one socket write. Inbound flow is credit based (Python acks
//! each consumed message) and outbound flow uses high/low byte watermarks.

use axum::{
    body::Body,
    extract::Request,
    http::{HeaderMap, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
};
use hyper_util::rt::TokioIo;
use pyo3::{
    exceptions::PyRuntimeError,
    prelude::*,
    pybacked::PyBackedBytes,
    types::{PyBytes, PyCFunction, PyDict, PyList, PyString, PyTuple},
};
use std::{
    collections::VecDeque,
    pin::Pin,
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    task::{Context, Poll, ready},
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt, ReadBuf},
    sync::{Notify, Semaphore, SemaphorePermit, mpsc, oneshot, watch},
};

const GUID: &[u8] = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
/// Messages delivered to Python but not yet consumed by the handler.
const INBOUND_CREDIT: usize = 64;
/// The least number of unread payload bytes at which the reader stops taking
/// messages, so sessions with a small message limit still batch.
const INBOUND_BYTES_FLOOR: usize = 64 * 1024;
/// Outbound bytes queued before `send` starts waiting for the writer.
const HIGH_WATER: usize = 1 << 20;
const LOW_WATER: usize = 256 * 1024;

const TEXT: u8 = 0x1;
const BINARY: u8 = 0x2;
const CLOSE: u8 = 0x8;
const PING: u8 = 0x9;
const PONG: u8 = 0xA;
/// What one queued message costs against the watermarks: its payload plus a
/// fixed charge for the frame header and queue entry, so a stream of empty
/// messages still reaches the high watermark and applies backpressure.
const MESSAGE_OVERHEAD: usize = 64;

fn queued_cost(length: usize) -> usize {
    length + MESSAGE_OVERHEAD
}

/// How long the peer has to answer our close frame, and the writer to flush it.
const CLOSE_WAIT: Duration = Duration::from_secs(5);

/// Per-connection context inserted by the transport so an upgraded session keeps
/// its connection slot and observes server shutdown.
#[derive(Clone)]
pub(crate) struct ConnectionContext {
    pub(crate) _slot: Arc<crate::transport::ConnectionSlot>,
    pub(crate) stop: watch::Receiver<bool>,
    /// For a handler on an HTTP/2 stream: its admission to the connection,
    /// and the stream counted as open so the connection is not closed as
    /// idle, both held until the handler has finished.
    pub(crate) _stream: Option<Arc<dyn std::any::Any + Send + Sync>>,
}

/// Marks a WebSocket opened by HTTP/2 extended CONNECT (RFC 8441) rather than
/// an HTTP/1.1 upgrade. The transport rewrites the method to GET so the
/// request reaches the same route.
#[derive(Clone, Copy)]
pub(crate) struct Http2Connect;

fn base64(input: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut output = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let word = (chunk[0] as u32) << 16
            | (*chunk.get(1).unwrap_or(&0) as u32) << 8
            | *chunk.get(2).unwrap_or(&0) as u32;
        for index in 0..4 {
            if index <= chunk.len() {
                output.push(ALPHABET[(word >> (18 - 6 * index) & 63) as usize] as char);
            } else {
                output.push('=');
            }
        }
    }
    output
}

pub(crate) fn accept_key(key: &[u8]) -> String {
    let mut context = ring::digest::Context::new(&ring::digest::SHA1_FOR_LEGACY_USE_ONLY);
    context.update(key);
    context.update(GUID);
    base64(context.finish().as_ref())
}

fn token_list_contains(headers: &HeaderMap, name: header::HeaderName, token: &str) -> bool {
    headers.get_all(name).iter().any(|value| {
        value.to_str().is_ok_and(|value| {
            value
                .split(',')
                .any(|item| item.trim().eq_ignore_ascii_case(token))
        })
    })
}

/// Validate the client handshake and return the `Sec-WebSocket-Key`, which
/// an HTTP/2 extended CONNECT handshake does not carry.
pub(crate) fn handshake_key(request: &Request) -> Result<Option<HeaderValue>, &'static str> {
    if request.method() != axum::http::Method::GET {
        return Err("WebSocket handshakes must use GET");
    }
    let headers = request.headers();
    if request.extensions().get::<Http2Connect>().is_some() {
        if headers
            .get(header::SEC_WEBSOCKET_VERSION)
            .is_none_or(|value| value != "13")
        {
            return Err("Unsupported WebSocket version");
        }
        return Ok(None);
    }
    if !token_list_contains(headers, header::UPGRADE, "websocket")
        || !token_list_contains(headers, header::CONNECTION, "upgrade")
    {
        return Err("Expected a WebSocket upgrade request");
    }
    if headers
        .get(header::SEC_WEBSOCKET_VERSION)
        .is_none_or(|value| value != "13")
    {
        return Err("Unsupported WebSocket version");
    }
    let mut keys = headers.get_all(header::SEC_WEBSOCKET_KEY).iter();
    let key = keys.next().ok_or("Missing Sec-WebSocket-Key")?;
    if keys.next().is_some()
        || crate::jwt::base64url(
            &key.as_bytes()
                .iter()
                .map(|byte| match byte {
                    b'+' => b'-',
                    b'/' => b'_',
                    other => *other,
                })
                .filter(|byte| *byte != b'=')
                .collect::<Vec<_>>(),
        )
        .is_none_or(|value| value.len() != 16)
    {
        return Err("Invalid Sec-WebSocket-Key");
    }
    Ok(Some(key.clone()))
}

enum Outbound {
    Message(u8, PyBackedBytes),
    Control(u8, Vec<u8>),
    /// Answer the latest ping held in `Shared::pong`.
    Pong,
}

struct Shared {
    outbound: mpsc::UnboundedSender<Outbound>,
    queued: AtomicUsize,
    closed: AtomicBool,
    close_sent: AtomicBool,
    credit: Semaphore,
    /// Messages read from the socket that the handler has not consumed.
    unread: Mutex<Unread>,
    /// Signalled when the handler consumes a message.
    room: Notify,
    deliver: Mutex<Option<Py<PyAny>>>,
    /// The latest unanswered ping payload. Pings are coalesced so a peer that
    /// pings without reading can queue at most one pong.
    pong: Mutex<Option<Vec<u8>>>,
    /// Every send currently waiting for the queue to drain.
    drain_waiters: Mutex<Vec<Py<PyAny>>>,
    /// Signalled when the application starts the close handshake.
    close_started: Notify,
    /// A valid UTF-8 reason sent with the peer's close frame.
    peer_reason: OnceLock<String>,
    /// A write failed: nothing more can be sent, but what the peer sent
    /// before it went is still read and delivered.
    write_failed: AtomicBool,
    /// Signalled once when a write fails, for a reader that is waiting.
    write_failure: Notify,
}

/// Payload sizes of the messages waiting for the handler, oldest first, and
/// their total. Message credit alone would let 64 messages of the largest
/// size wait; this bounds the bytes a handler that is not reading can hold.
#[derive(Default)]
struct Unread {
    sizes: VecDeque<usize>,
    bytes: usize,
}

impl Unread {
    fn push(&mut self, size: usize) {
        self.sizes.push_back(size);
        self.bytes += size;
    }

    /// The handler consumed its `count` oldest messages.
    fn consume(&mut self, count: usize) {
        for _ in 0..count {
            let Some(size) = self.sizes.pop_front() else {
                break;
            };
            self.bytes -= size;
        }
    }
}

/// The unread payload bytes at which the reader stops taking messages. One
/// more message can be in flight, so a session holds less than this plus
/// `max_message`.
fn unread_limit(max_message: usize) -> usize {
    max_message.max(INBOUND_BYTES_FLOOR)
}

/// Wait until the handler has consumed enough to take another message.
async fn room(shared: &Shared, limit: usize) {
    loop {
        // Created before the check: an ack between the check and the wait
        // leaves a stored wake-up.
        let consumed = shared.room.notified();
        if shared.unread.lock().unwrap().bytes < limit {
            return;
        }
        consumed.await;
    }
}

impl Shared {
    fn new(outbound: mpsc::UnboundedSender<Outbound>) -> Self {
        Self {
            outbound,
            queued: AtomicUsize::new(0),
            closed: AtomicBool::new(false),
            close_sent: AtomicBool::new(false),
            credit: Semaphore::new(INBOUND_CREDIT),
            unread: Mutex::new(Unread::default()),
            room: Notify::new(),
            deliver: Mutex::new(None),
            pong: Mutex::new(None),
            drain_waiters: Mutex::new(Vec::new()),
            close_started: Notify::new(),
            peer_reason: OnceLock::new(),
            write_failed: AtomicBool::new(false),
            write_failure: Notify::new(),
        }
    }

    /// Drop the Python callbacks. The delivery callback references the Python
    /// `WebSocket`, which owns the channel and so this `Shared`: clearing it
    /// breaks that cycle once the session is over.
    fn release_callbacks(&self) {
        // Wake a send blocked on backpressure; it then sees the closed channel.
        notify_drain(self);
        let deliver = self.deliver.lock().unwrap().take();
        if deliver.is_some() {
            Python::attach(|_| drop(deliver));
        }
    }
}

enum HandshakeReply {
    Accept(Option<String>, HeaderMap),
    Deny(Response),
}

struct Handshake {
    sender: oneshot::Sender<HandshakeReply>,
    http2: bool,
    max_response_size: usize,
    budget: crate::budget::ByteBudget,
    denial: Option<Box<Denial>>,
}

/// A denial may arrive as several ASGI body messages. Charge the bytes as
/// they arrive, and transfer the reservation to Hyper with the final body.
struct Denial {
    status: StatusCode,
    headers: HeaderMap,
    body: Vec<u8>,
    permit: crate::budget::BytePermit,
}

impl Denial {
    fn finish(self) -> Response {
        let bytes = crate::budget::ByteBudget::own_reserved(self.body, self.permit);
        let mut response = Body::from(bytes).into_response();
        *response.status_mut() = self.status;
        *response.headers_mut() = self.headers;
        response
    }
}

fn handshake_closed() -> PyErr {
    PyRuntimeError::new_err("WebSocket already accepted or closed")
}

fn handshake_headers(
    headers: Option<Vec<(Vec<u8>, Vec<u8>)>>,
    denial: bool,
) -> PyResult<HeaderMap> {
    let mut extra_headers = HeaderMap::new();
    if let Some(raw_headers) = headers {
        if raw_headers.len() > 128 {
            return Err(PyRuntimeError::new_err("too many WebSocket headers"));
        }
        for (name_bytes, value_bytes) in raw_headers {
            if name_bytes.is_empty() || name_bytes.len() > 256 || value_bytes.len() > 8192 {
                return Err(PyRuntimeError::new_err("invalid WebSocket header"));
            }
            let name = header::HeaderName::from_bytes(&name_bytes)
                .map_err(|_| PyRuntimeError::new_err("invalid WebSocket header name"))?;
            let value = HeaderValue::from_bytes(&value_bytes)
                .map_err(|_| PyRuntimeError::new_err("invalid WebSocket header value"))?;
            // Response classes add Content-Length. Let Hyper calculate it
            // from the final body, never from an application-supplied size.
            if denial && name == header::CONTENT_LENGTH {
                continue;
            }
            if matches!(
                name.as_str(),
                "upgrade"
                    | "connection"
                    | "sec-websocket-accept"
                    | "sec-websocket-extensions"
                    | "sec-websocket-protocol"
                    | "sec-websocket-version"
                    | "sec-websocket-key"
                    | "content-length"
                    | "transfer-encoding"
                    | "keep-alive"
                    | "proxy-connection"
                    | "te"
                    | "trailer"
            ) {
                return Err(PyRuntimeError::new_err(
                    "forbidden WebSocket handshake header",
                ));
            }
            extra_headers.append(name, value);
        }
    }
    Ok(extra_headers)
}

/// The native side of one WebSocket, owned by the Python `WebSocket` object.
#[pyclass(module = "bessemer._native", name = "WebSocketChannel", frozen)]
pub(crate) struct Channel {
    shared: Arc<Shared>,
    handshake: Mutex<Option<Handshake>>,
}

#[pymethods]
impl Channel {
    /// Complete the handshake. `deliver(batch)` must be thread-safe; it receives
    /// lists of `(kind, payload)` with kind 1 text, 2 bytes and 8 close.
    #[pyo3(signature = (deliver, subprotocol=None, headers=None))]
    fn accept(
        &self,
        deliver: Py<PyAny>,
        subprotocol: Option<String>,
        headers: Option<Vec<(Vec<u8>, Vec<u8>)>>,
    ) -> PyResult<()> {
        if let Some(value) = &subprotocol
            && (value.is_empty()
                || !value
                    .bytes()
                    .all(|byte| byte.is_ascii_graphic() && !b"()<>@,;:\\\"/[]?={}".contains(&byte)))
        {
            return Err(PyRuntimeError::new_err("invalid WebSocket subprotocol"));
        }
        let extra_headers = handshake_headers(headers, false)?;
        let sender = {
            let mut pending = self.handshake.lock().unwrap();
            if pending.as_ref().is_some_and(|state| state.denial.is_some()) {
                return Err(PyRuntimeError::new_err("WebSocket denial already started"));
            }
            pending.take().ok_or_else(handshake_closed)?.sender
        };
        *self.shared.deliver.lock().unwrap() = Some(deliver);
        sender
            .send(HandshakeReply::Accept(subprotocol, extra_headers))
            .map_err(|_| {
                self.shared.release_callbacks();
                PyRuntimeError::new_err("WebSocket handshake was abandoned")
            })
    }

    fn deny_start(&self, status: u16, headers: Vec<(Vec<u8>, Vec<u8>)>) -> PyResult<()> {
        let headers = handshake_headers(Some(headers), true)?;
        let mut pending = self.handshake.lock().unwrap();
        let state = pending.as_mut().ok_or_else(handshake_closed)?;
        if state.denial.is_some() {
            return Err(PyRuntimeError::new_err("WebSocket denial already started"));
        }
        // A 2xx response to an HTTP/2 CONNECT opens a tunnel.
        let status = StatusCode::from_u16(status)
            .ok()
            .filter(|s| (200..600).contains(&s.as_u16()) && !(state.http2 && s.is_success()))
            .ok_or_else(|| PyRuntimeError::new_err("invalid WebSocket denial status"))?;
        state.denial = Some(Box::new(Denial {
            status,
            headers,
            body: Vec::new(),
            permit: crate::budget::BytePermit::default(),
        }));
        Ok(())
    }

    fn deny_body(&self, body: &Bound<'_, PyBytes>, more: bool) -> PyResult<()> {
        let mut pending = self.handshake.lock().unwrap();
        let state = pending.as_mut().ok_or_else(handshake_closed)?;
        let denial = state
            .denial
            .as_mut()
            .ok_or_else(|| PyRuntimeError::new_err("WebSocket denial has not started"))?;
        let chunk = body.as_bytes();
        let error = if !chunk.is_empty() && matches!(denial.status.as_u16(), 204 | 205 | 304) {
            Some((
                StatusCode::INTERNAL_SERVER_ERROR,
                "WebSocket denial status forbids a body",
            ))
        } else if chunk.len() > state.max_response_size - denial.body.len() {
            Some((
                StatusCode::INTERNAL_SERVER_ERROR,
                "WebSocket denial exceeds max_response_size",
            ))
        } else if denial.permit.extend(&state.budget, chunk.len()).is_err() {
            Some((
                StatusCode::SERVICE_UNAVAILABLE,
                "WebSocket denial exceeds the response byte budget",
            ))
        } else {
            denial.body.extend_from_slice(chunk);
            if more {
                return Ok(());
            }
            None
        };
        let state = pending.take().expect("pending denial");
        drop(pending);
        self.shared.closed.store(true, Ordering::Release);
        let response = match error {
            Some((status, _)) => crate::error(status, status.canonical_reason().unwrap()),
            None => state.denial.expect("pending denial").finish(),
        };
        state
            .sender
            .send(HandshakeReply::Deny(response))
            .map_err(|_| PyRuntimeError::new_err("WebSocket handshake was abandoned"))?;
        if let Some((_, message)) = error {
            return Err(PyRuntimeError::new_err(message));
        }
        Ok(())
    }

    /// Queue a text (1) or binary (2) message. Returns true when the caller
    /// should wait for `on_drain` before sending more.
    fn send(&self, opcode: u8, data: PyBackedBytes) -> PyResult<bool> {
        if opcode != TEXT && opcode != BINARY {
            return Err(PyRuntimeError::new_err("invalid WebSocket opcode"));
        }
        if self.shared.closed.load(Ordering::Acquire)
            || self.shared.close_sent.load(Ordering::Acquire)
        {
            return Err(PyRuntimeError::new_err("WebSocket is closed"));
        }
        let length = queued_cost(data.len());
        let queued = self.shared.queued.fetch_add(length, Ordering::AcqRel) + length;
        if self
            .shared
            .outbound
            .send(Outbound::Message(opcode, data))
            .is_err()
        {
            // The writer has stopped (a write failed): nothing was queued.
            self.shared.queued.fetch_sub(length, Ordering::AcqRel);
            return Err(PyRuntimeError::new_err("WebSocket is closed"));
        }
        Ok(queued > HIGH_WATER)
    }

    /// Start the close handshake. Idempotent.
    #[pyo3(signature = (code=1000, reason=""))]
    fn close(&self, code: u16, reason: &str) -> PyResult<()> {
        if !valid_close_code(code) || reason.len() > 123 {
            return Err(PyRuntimeError::new_err(
                "invalid WebSocket close code or reason",
            ));
        }
        if self.handshake.lock().unwrap().take().is_some() {
            // Closing before accept denies the handshake.
            return Ok(());
        }
        if !self.shared.close_sent.swap(true, Ordering::AcqRel) {
            let mut payload = code.to_be_bytes().to_vec();
            payload.extend_from_slice(reason.as_bytes());
            let _ = self.shared.outbound.send(Outbound::Control(CLOSE, payload));
            self.shared.close_started.notify_one();
        }
        Ok(())
    }

    /// Return consumed-message credit to the reader.
    fn ack(&self, count: usize) {
        let count = count.min(INBOUND_CREDIT);
        self.shared.unread.lock().unwrap().consume(count);
        self.shared.room.notify_one();
        self.shared.credit.add_permits(count);
    }

    fn queued(&self) -> usize {
        self.shared.queued.load(Ordering::Acquire)
    }

    /// Register a thread-safe callable invoked once queued bytes fall below the
    /// low watermark or the connection closes.
    fn on_drain(&self, callback: Py<PyAny>) {
        self.shared.drain_waiters.lock().unwrap().push(callback);
        if self.shared.queued.load(Ordering::Acquire) < LOW_WATER
            || self.shared.closed.load(Ordering::Acquire)
        {
            notify_drain(&self.shared);
        }
    }
}

fn notify_drain(shared: &Shared) {
    // Release the lock before taking the GIL: `on_drain` holds the GIL while
    // it locks, so holding both in the other order deadlocks.
    let callbacks = std::mem::take(&mut *shared.drain_waiters.lock().unwrap());
    if !callbacks.is_empty() {
        Python::attach(|py| {
            for callback in callbacks {
                let _ = callback.bind(py).call0();
            }
        });
    }
}

fn valid_close_code(code: u16) -> bool {
    matches!(code, 1000..=1003 | 1007..=1014 | 3000..=4999)
}

enum Inbound {
    Text(String),
    Binary(Vec<u8>),
    Close(u16),
}

fn deliver(shared: &Shared, batch: Vec<Inbound>) -> bool {
    Python::attach(|py| {
        // One attach: the callback is read and called under the same one.
        let Some(callback) = shared
            .deliver
            .lock()
            .unwrap()
            .as_ref()
            .map(|value| value.clone_ref(py))
        else {
            return Err(None);
        };
        let items = batch
            .into_iter()
            .map(|item| -> PyResult<Bound<'_, PyTuple>> {
                match item {
                    Inbound::Text(text) => (TEXT, PyString::new(py, &text)).into_pyobject(py),
                    Inbound::Binary(data) => (BINARY, PyBytes::new(py, &data)).into_pyobject(py),
                    Inbound::Close(code) => {
                        if let Some(reason) = shared.peer_reason.get() {
                            (CLOSE, (code, reason.as_str())).into_pyobject(py)
                        } else {
                            (CLOSE, code).into_pyobject(py)
                        }
                    }
                }
            });
        let list = PyList::empty(py);
        for item in items {
            list.append(item?)?;
        }
        callback.bind(py).call1((list,)).map_err(Some)?;
        Ok::<_, Option<PyErr>>(())
    })
    .is_ok()
}

#[derive(Debug)]
enum Failure {
    /// Close with this status code.
    Protocol(u16),
    /// The transport ended without a close frame.
    Gone,
}

fn unmask(data: &mut [u8], mask: [u8; 4]) {
    let word = u64::from_ne_bytes([
        mask[0], mask[1], mask[2], mask[3], mask[0], mask[1], mask[2], mask[3],
    ]);
    let (chunks, remainder) = data.as_chunks_mut::<8>();
    for chunk in chunks {
        let value = u64::from_ne_bytes(*chunk) ^ word;
        chunk.copy_from_slice(&value.to_ne_bytes());
    }
    for (index, byte) in remainder.iter_mut().enumerate() {
        *byte ^= mask[index & 3];
    }
}

struct Frame {
    fin: bool,
    /// RSV1: the message this frame starts is compressed (RFC 7692).
    compressed: bool,
    opcode: u8,
    payload: Vec<u8>,
}

/// Whether `buffer` already holds a whole frame, so reading it cannot block.
fn frame_buffered(buffer: &[u8]) -> bool {
    let [_, second, rest @ ..] = buffer else {
        return false;
    };
    let (length, rest) = match second & 0x7F {
        126 if rest.len() >= 2 => (u16::from_be_bytes([rest[0], rest[1]]) as u64, &rest[2..]),
        127 if rest.len() >= 8 => (
            u64::from_be_bytes(rest[..8].try_into().unwrap()),
            &rest[8..],
        ),
        126 | 127 => return false,
        length => (u64::from(length), rest),
    };
    let mask = if second & 0x80 != 0 { 4 } else { 0 };
    (rest.len() as u64) >= mask + length
}

async fn read_frame<R: AsyncRead + Unpin>(
    reader: &mut R,
    max_payload: usize,
) -> Result<Frame, Failure> {
    let mut head = [0u8; 2];
    reader
        .read_exact(&mut head)
        .await
        .map_err(|_| Failure::Gone)?;
    let fin = head[0] & 0x80 != 0;
    // RSV2 and RSV3 have no negotiated meaning; RSV1 is checked by the caller,
    // which knows whether compression was agreed.
    if head[0] & 0x30 != 0 {
        return Err(Failure::Protocol(1002));
    }
    let compressed = head[0] & 0x40 != 0;
    let opcode = head[0] & 0x0f;
    if head[1] & 0x80 == 0 {
        // Client frames must be masked.
        return Err(Failure::Protocol(1002));
    }
    let mut length = (head[1] & 0x7f) as u64;
    if length == 126 {
        let mut extended = [0u8; 2];
        reader
            .read_exact(&mut extended)
            .await
            .map_err(|_| Failure::Gone)?;
        length = u16::from_be_bytes(extended) as u64;
    } else if length == 127 {
        let mut extended = [0u8; 8];
        reader
            .read_exact(&mut extended)
            .await
            .map_err(|_| Failure::Gone)?;
        length = u64::from_be_bytes(extended);
        if length >> 63 != 0 {
            return Err(Failure::Protocol(1002));
        }
    }
    if opcode & 0x8 != 0 && (length > 125 || !fin) {
        return Err(Failure::Protocol(1002));
    }
    if length > max_payload as u64 {
        return Err(Failure::Protocol(1009));
    }
    let mut mask = [0u8; 4];
    reader
        .read_exact(&mut mask)
        .await
        .map_err(|_| Failure::Gone)?;
    let mut payload = vec![0u8; length as usize];
    reader
        .read_exact(&mut payload)
        .await
        .map_err(|_| Failure::Gone)?;
    unmask(&mut payload, mask);
    Ok(Frame {
        fin,
        compressed,
        opcode,
        payload,
    })
}

fn encode_frame(output: &mut Vec<u8>, opcode: u8, payload: &[u8]) {
    encode_frame_with(output, 0x80 | opcode, payload);
}

/// Encode a final frame whose first byte (FIN, RSV bits, opcode) is `first`.
fn encode_frame_with(output: &mut Vec<u8>, first: u8, payload: &[u8]) {
    output.push(first);
    let length = payload.len();
    if length < 126 {
        output.push(length as u8);
    } else if length <= u16::MAX as usize {
        output.push(126);
        output.extend_from_slice(&(length as u16).to_be_bytes());
    } else {
        output.push(127);
        output.extend_from_slice(&(length as u64).to_be_bytes());
    }
    output.extend_from_slice(payload);
}

/// A session's buffered transport. Like `BufReader`, but while the reader
/// waits for credit or room it can top up the same fixed buffer, so a peer
/// that has gone (end of stream or a transport error) is noticed without
/// buffering more than the buffer holds.
struct Input<R> {
    inner: R,
    buffer: Box<[u8]>,
    start: usize,
    end: usize,
    /// The transport has ended: what is buffered is all that is left.
    ended: bool,
}

impl<R: AsyncRead + Unpin> Input<R> {
    fn new(inner: R, capacity: usize) -> Self {
        Self {
            inner,
            buffer: vec![0; capacity].into_boxed_slice(),
            start: 0,
            end: 0,
            ended: false,
        }
    }

    fn buffer(&self) -> &[u8] {
        &self.buffer[self.start..self.end]
    }

    /// Whether `poll_fill` can read more: the transport has not ended and
    /// the buffer has free space.
    fn can_fill(&self) -> bool {
        !self.ended && self.end - self.start < self.buffer.len()
    }

    /// Read more of the transport into the buffer's free space, recording
    /// the end of the stream or an error as its end. Cancel safe.
    fn poll_fill(&mut self, cx: &mut Context<'_>) -> Poll<()> {
        if !self.can_fill() {
            return Poll::Ready(());
        }
        if self.start > 0 {
            self.buffer.copy_within(self.start..self.end, 0);
            self.end -= self.start;
            self.start = 0;
        }
        let mut free = ReadBuf::new(&mut self.buffer[self.end..]);
        match ready!(Pin::new(&mut self.inner).poll_read(cx, &mut free)) {
            Ok(()) if !free.filled().is_empty() => self.end += free.filled().len(),
            _ => self.ended = true,
        }
        Poll::Ready(())
    }
}

impl<R: AsyncRead + Unpin> AsyncRead for Input<R> {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        output: &mut ReadBuf<'_>,
    ) -> Poll<std::io::Result<()>> {
        let this = self.get_mut();
        if this.start == this.end {
            if this.ended {
                return Poll::Ready(Ok(()));
            }
            // Large reads bypass the buffer, as with `BufReader`.
            if output.remaining() >= this.buffer.len() {
                let before = output.filled().len();
                let result = ready!(Pin::new(&mut this.inner).poll_read(cx, output));
                if result.is_err() || output.filled().len() == before {
                    this.ended = true;
                }
                return Poll::Ready(result);
            }
            ready!(this.poll_fill(cx));
        }
        let count = output.remaining().min(this.end - this.start);
        output.put_slice(&this.buffer[this.start..this.start + count]);
        this.start += count;
        if this.start == this.end {
            this.start = 0;
            this.end = 0;
        }
        Poll::Ready(Ok(()))
    }
}

/// Wait for credit for the next message and, when the handler holds `limit`
/// unread bytes, for it to consume some. Meanwhile keep reading the transport
/// into the input buffer's free space (never beyond it, and not at all once
/// it is full) so that a peer that has gone is noticed even though the
/// handler is not receiving. Once it has gone, what is buffered is kept for a
/// handler that consumes at least one message every `CLOSE_WAIT`; when it
/// does not, or nothing whole is buffered, the session is over and `Err`
/// carries the code to report.
async fn credit<'a, R: AsyncRead + Unpin>(
    shared: &'a Shared,
    reader: &mut Input<R>,
    full: bool,
    limit: usize,
) -> Result<SemaphorePermit<'a>, Option<u16>> {
    if !full && let Ok(permit) = shared.credit.try_acquire() {
        return Ok(permit);
    }
    loop {
        if reader.ended && !frame_buffered(reader.buffer()) {
            return Err(Some(1006));
        }
        // After a failed write the peer may still have sent things; the
        // handler gets them as after the end of the stream, consuming at
        // least one every close wait.
        let failed = shared.write_failed.load(Ordering::Acquire);
        tokio::select! {
            biased;
            permit = async {
                let permit = shared.credit.acquire().await;
                if full {
                    room(shared, limit).await;
                }
                permit
            } => return permit.map_err(|_| None),
            () = std::future::poll_fn(|cx| reader.poll_fill(cx)), if reader.can_fill() => {}
            () = tokio::time::sleep(CLOSE_WAIT), if reader.ended || failed => return Err(Some(1006)),
            () = shared.write_failure.notified(), if !failed => {}
        }
    }
}

/// Read the next frame. Once a write has failed, the transport is read only
/// while it keeps giving data: a wait of the close wait for the rest of a
/// frame ends the session, so a failed session drains what the peer sent
/// and then ends rather than waiting for ever.
async fn next_frame<R: AsyncRead + Unpin>(
    shared: &Shared,
    reader: &mut Input<R>,
    max_payload: usize,
) -> Result<Frame, Failure> {
    if frame_buffered(reader.buffer()) {
        return read_frame(reader, max_payload).await;
    }
    let read = read_frame(reader, max_payload);
    tokio::pin!(read);
    if !shared.write_failed.load(Ordering::Acquire) {
        tokio::select! {
            biased;
            frame = &mut read => return frame,
            () = shared.write_failure.notified() => {}
        }
    }
    tokio::time::timeout(CLOSE_WAIT, read)
        .await
        .unwrap_or(Err(Failure::Gone))
}

/// Read messages and deliver them in batches until close or failure.
async fn read_loop<R: AsyncRead + Unpin>(
    mut reader: Input<R>,
    shared: Arc<Shared>,
    max_message: usize,
    mut inflater: Option<crate::permessage_deflate::Inflater>,
) -> Option<u16> {
    let mut batch = Vec::new();
    let mut partial: Option<(u8, Vec<u8>, bool)> = None;
    let limit = unread_limit(max_message);
    let outcome = loop {
        let full = shared.unread.lock().unwrap().bytes >= limit;
        // Flush what we have before blocking on the socket, on credit or on
        // the handler consuming what it already has.
        if !batch.is_empty()
            && (full || !frame_buffered(reader.buffer()) || shared.credit.available_permits() == 0)
            && !deliver(&shared, std::mem::take(&mut batch))
        {
            break None;
        }
        let permit = match credit(&shared, &mut reader, full, limit).await {
            Ok(permit) => permit,
            Err(code) => break code,
        };
        let frame = match next_frame(&shared, &mut reader, max_message).await {
            Ok(frame) => frame,
            Err(Failure::Gone) => break Some(1006),
            Err(Failure::Protocol(code)) => {
                send_close(&shared, code);
                break Some(code);
            }
        };
        // RSV1 is only valid on the first frame of a data message, and only
        // once compression was negotiated.
        if frame.compressed && (inflater.is_none() || !matches!(frame.opcode, TEXT | BINARY)) {
            send_close(&shared, 1002);
            break Some(1002);
        }
        match frame.opcode {
            PING => {
                // RFC 6455 lets an endpoint answer only the most recent ping.
                if shared.pong.lock().unwrap().replace(frame.payload).is_none() {
                    let _ = shared.outbound.send(Outbound::Pong);
                }
                continue;
            }
            PONG => continue,
            CLOSE => {
                let code = match frame.payload.len() {
                    0 => 1005,
                    1 => {
                        send_close(&shared, 1002);
                        break Some(1002);
                    }
                    _ => {
                        let code = u16::from_be_bytes([frame.payload[0], frame.payload[1]]);
                        if !valid_close_code(code) {
                            send_close(&shared, 1002);
                            break Some(1002);
                        }
                        let Ok(reason) = std::str::from_utf8(&frame.payload[2..]) else {
                            send_close(&shared, 1002);
                            break Some(1002);
                        };
                        if !reason.is_empty() {
                            let _ = shared.peer_reason.set(reason.to_owned());
                        }
                        code
                    }
                };
                // Echo the close (with the peer's code) unless one was already sent.
                send_close(&shared, if code == 1005 { 1000 } else { code });
                break Some(code);
            }
            0 => {
                let Some((_, buffer, _)) = partial.as_mut() else {
                    send_close(&shared, 1002);
                    break Some(1002);
                };
                if buffer.len() + frame.payload.len() > max_message {
                    send_close(&shared, 1009);
                    break Some(1009);
                }
                buffer.extend_from_slice(&frame.payload);
            }
            TEXT | BINARY => {
                if partial.is_some() {
                    send_close(&shared, 1002);
                    break Some(1002);
                }
                partial = Some((frame.opcode, frame.payload, frame.compressed));
            }
            _ => {
                send_close(&shared, 1002);
                break Some(1002);
            }
        }
        if !frame.fin {
            continue;
        }
        let (opcode, mut payload, compressed) = partial.take().unwrap();
        if compressed && let Some(inflater) = inflater.as_mut() {
            use crate::permessage_deflate::InflateError;
            match inflater.inflate(&payload, max_message) {
                Ok(inflated) => payload = inflated,
                Err(error) => {
                    let code = match error {
                        InflateError::TooBig => 1009,
                        InflateError::Invalid => 1007,
                    };
                    send_close(&shared, code);
                    break Some(code);
                }
            }
        }
        let message = if opcode == TEXT {
            match String::from_utf8(payload) {
                Ok(text) => Inbound::Text(text),
                Err(_) => {
                    send_close(&shared, 1007);
                    break Some(1007);
                }
            }
        } else {
            Inbound::Binary(payload)
        };
        let size = match &message {
            Inbound::Text(text) => text.len(),
            Inbound::Binary(data) => data.len(),
            Inbound::Close(_) => 0,
        };
        shared.unread.lock().unwrap().push(size);
        // The permit and the bytes are returned by the Python handler's ack.
        permit.forget();
        batch.push(message);
    };
    if !batch.is_empty() {
        deliver(&shared, batch);
    }
    outcome
}

fn send_close(shared: &Shared, code: u16) {
    if !shared.close_sent.swap(true, Ordering::AcqRel) {
        let _ = shared
            .outbound
            .send(Outbound::Control(CLOSE, code.to_be_bytes().to_vec()));
    }
}

/// A session's read buffer: room for many small frames per read.
const READ_BUFFER: usize = 16 * 1024;

/// Write queued frames, coalescing everything already queued into one write.
/// Returns true when a write failed: the peer is gone.
async fn write_loop<W: tokio::io::AsyncWrite + Unpin>(
    mut writer: W,
    mut receiver: mpsc::UnboundedReceiver<Outbound>,
    shared: Arc<Shared>,
    deflate: Option<crate::permessage_deflate::Agreement>,
) -> bool {
    let mut failed = false;
    let mut output = Vec::with_capacity(16 * 1024);
    while let Some(first) = receiver.recv().await {
        let mut released = 0usize;
        let mut closing = false;
        let mut item = Some(first);
        while let Some(next) = item.take() {
            match next {
                Outbound::Message(opcode, data) => {
                    match deflate.as_ref().and_then(|deflate| deflate.compress(&data)) {
                        Some(compressed) => {
                            encode_frame_with(&mut output, 0x80 | 0x40 | opcode, &compressed)
                        }
                        None => encode_frame(&mut output, opcode, &data),
                    }
                    released += queued_cost(data.len());
                }
                Outbound::Control(opcode, payload) => {
                    encode_frame(&mut output, opcode, &payload);
                    closing |= opcode == CLOSE;
                }
                Outbound::Pong => {
                    let payload = shared.pong.lock().unwrap().take();
                    if let Some(payload) = payload {
                        encode_frame(&mut output, PONG, &payload);
                    }
                }
            }
            if closing || output.len() >= 256 * 1024 {
                break;
            }
            item = receiver.try_recv().ok();
        }
        failed = writer.write_all(&output).await.is_err() || writer.flush().await.is_err();
        output.clear();
        if output.capacity() > 1 << 20 {
            output.shrink_to(16 * 1024);
        }
        let remaining = shared.queued.fetch_sub(released, Ordering::AcqRel) - released;
        if remaining < LOW_WATER {
            notify_drain(&shared);
        }
        if failed || closing {
            break;
        }
    }
    let _ = writer.shutdown().await;
    failed
}

/// Run an accepted session over an upgraded connection.
#[allow(clippy::too_many_arguments)]
async fn session(
    upgrade: hyper::upgrade::OnUpgrade,
    shared: Arc<Shared>,
    receiver: mpsc::UnboundedReceiver<Outbound>,
    mut finished: oneshot::Receiver<()>,
    invocation: crate::CancelOnDrop,
    context: Option<ConnectionContext>,
    max_message: usize,
    deflate: Option<crate::permessage_deflate::Agreement>,
) {
    let Ok(upgraded) = upgrade.await else {
        shared.closed.store(true, Ordering::Release);
        deliver(&shared, vec![Inbound::Close(1006)]);
        shared.release_callbacks();
        settle_handler(finished, invocation).await;
        drop(context);
        return;
    };
    let (read_half, write_half) = tokio::io::split(TokioIo::new(upgraded));
    let inflater = deflate.as_ref().map(|deflate| deflate.inflater());
    let mut writer = tokio::spawn(write_loop(write_half, receiver, shared.clone(), deflate));
    let mut stop = context.as_ref().map(|context| context.stop.clone());
    let reader = read_loop(
        // The buffer is zero-filled for every session; frames larger than it
        // are read straight into their payload, bypassing it.
        Input::new(read_half, READ_BUFFER),
        shared.clone(),
        max_message,
        inflater,
    );
    tokio::pin!(reader);
    let mut handler_done = false;
    let mut writer_done = false;
    // Once any close is sent, the peer gets a bounded time to answer it.
    let closing = tokio::time::sleep(Duration::from_secs(86_400 * 365));
    tokio::pin!(closing);
    let mut armed = false;
    let mut arm = |closing: std::pin::Pin<&mut tokio::time::Sleep>| {
        if !armed {
            armed = true;
            closing.reset(tokio::time::Instant::now() + CLOSE_WAIT);
        }
    };
    let code = loop {
        tokio::select! {
            code = &mut reader => break code,
            written = &mut writer, if !writer_done => {
                writer_done = true;
                // The writer also stops once it has sent a close frame; then
                // the peer's answer is awaited as usual. A failed write means
                // nothing more can be sent, not that what the peer sent
                // before it went is void: the reader goes on, delivering
                // what it can still read, and ends the session as at the
                // end of the stream (with the peer's close code if its
                // close frame is among it). A reader waiting for a handler
                // that does not receive then has the close wait, as after
                // the end of the stream, so it is released either way.
                if !matches!(written, Ok(false)) {
                    shared.write_failed.store(true, Ordering::Release);
                    shared.write_failure.notify_one();
                }
            }
            _ = &mut finished, if !handler_done => {
                // The handler returned: close normally if it did not already.
                handler_done = true;
                send_close(&shared, 1000);
                arm(closing.as_mut());
            }
            () = shared.close_started.notified() => arm(closing.as_mut()),
            _ = async { match stop.as_mut() { Some(stop) => { let _ = stop.wait_for(|value| *value).await; } None => std::future::pending().await } } => {
                send_close(&shared, 1001);
                stop = None;
                arm(closing.as_mut());
            }
            () = &mut closing => break Some(1006),
        }
    };
    shared.closed.store(true, Ordering::Release);
    if let Some(code) = code {
        deliver(&shared, vec![Inbound::Close(code)]);
    }
    shared.release_callbacks();
    // Give the writer a bounded moment to flush the closing frame.
    // The writer stops after writing a close frame. Without one queued (the
    // peer vanished) it would wait forever on a channel `Shared` keeps open,
    // so abort it at once; otherwise give it a bounded flush, then abort.
    let flush = if shared.close_sent.load(Ordering::Acquire) {
        CLOSE_WAIT
    } else {
        Duration::ZERO
    };
    if !writer_done && tokio::time::timeout(flush, &mut writer).await.is_err() {
        writer.abort();
        let _ = writer.await;
    }
    notify_drain(&shared);
    if handler_done {
        let mut invocation = invocation;
        invocation.armed = false;
    } else {
        settle_handler(finished, invocation).await;
    }
    // The slot is released only now, after the handler and its cleanup.
    drop(context);
}

/// Wait for a handler whose connection has ended: it has seen the disconnect,
/// so give it the close wait to return, then cancel it and wait for cleanup.
async fn settle_handler(mut finished: oneshot::Receiver<()>, mut invocation: crate::CancelOnDrop) {
    if tokio::time::timeout(CLOSE_WAIT, &mut finished)
        .await
        .is_ok()
    {
        invocation.armed = false;
        return;
    }
    drop(invocation);
    let _ = finished.await;
}

/// Owns a handler that has not accepted yet. If the handshake is abandoned
/// (the request future is dropped when the client disconnects, or the
/// handshake times out), the handler is cancelled and the connection slot is
/// held until its cleanup has finished, so abandoned handshakes cannot pile up
/// work beyond the connection limit.
struct PendingHandler(
    Option<(
        oneshot::Receiver<()>,
        crate::CancelOnDrop,
        Option<ConnectionContext>,
    )>,
    // An accepted handshake has installed a delivery callback that refers back
    // to this state; an abandoned one must clear it or the cycle is retained.
    Arc<Shared>,
);

impl PendingHandler {
    fn take(
        &mut self,
    ) -> (
        oneshot::Receiver<()>,
        crate::CancelOnDrop,
        Option<ConnectionContext>,
    ) {
        self.0.take().expect("pending handler taken once")
    }
}

impl Drop for PendingHandler {
    fn drop(&mut self) {
        let Some((finished, invocation, context)) = self.0.take() else {
            return;
        };
        let shared = self.1.clone();
        shared.closed.store(true, Ordering::Release);
        drop(invocation);
        match tokio::runtime::Handle::try_current() {
            Ok(runtime) => {
                runtime.spawn(async move {
                    let _ = finished.await;
                    shared.release_callbacks();
                    drop(context);
                });
            }
            Err(_) => {
                shared.release_callbacks();
                drop(context);
            }
        }
    }
}

/// A rejected handshake's handler may still be cleaning up while holding the
/// connection's slot. Close the connection so the client cannot start another
/// handshake on the same slot and pile up handlers beyond the limit.
/// Close an HTTP/1.1 connection after a refused handshake. An HTTP/2 refusal
/// only ends its stream; HTTP/2 has no Connection header.
fn closing(mut response: Response, http2: bool) -> Response {
    if !http2 {
        response
            .headers_mut()
            .insert(header::CONNECTION, HeaderValue::from_static("close"));
    }
    response
}

/// Handle a WebSocket route: dispatch the Python handler, wait for it to accept
/// or deny, then complete the upgrade.
pub(crate) async fn handle(
    state: &crate::ServerState,
    route_id: usize,
    mut request: Request,
    metadata: impl FnOnce(Python<'_>) -> PyResult<Py<PyDict>>,
    timeout: Duration,
    max_message: usize,
    compression: bool,
) -> Response {
    let http2 = request.extensions().get::<Http2Connect>().is_some();
    let deflate = compression
        .then(|| {
            crate::permessage_deflate::negotiate(
                request
                    .headers()
                    .get_all(header::SEC_WEBSOCKET_EXTENSIONS)
                    .iter()
                    .filter_map(|value| value.to_str().ok()),
            )
        })
        .flatten();
    let key = match handshake_key(&request) {
        Ok(key) => key,
        Err(detail) => {
            let mut response = crate::error(StatusCode::BAD_REQUEST, detail);
            response.headers_mut().insert(
                header::SEC_WEBSOCKET_VERSION,
                HeaderValue::from_static("13"),
            );
            return response;
        }
    };
    let Some(upgrade) = request
        .extensions_mut()
        .remove::<hyper::upgrade::OnUpgrade>()
    else {
        return crate::error(StatusCode::BAD_REQUEST, "Connection cannot be upgraded");
    };
    let context = request.extensions().get::<ConnectionContext>().cloned();
    let (outbound, receiver) = mpsc::unbounded_channel();
    let shared = Arc::new(Shared::new(outbound));
    let (accept_sender, accept_receiver) = oneshot::channel();
    let (finished_sender, finished) = oneshot::channel();
    let submitted = Python::attach(|py| -> PyResult<crate::CancelOnDrop> {
        let channel = Py::new(
            py,
            Channel {
                shared: shared.clone(),
                handshake: Mutex::new(Some(Handshake {
                    sender: accept_sender,
                    http2,
                    max_response_size: state.max_response_size,
                    budget: state.response_bytes.clone(),
                    denial: None,
                })),
            },
        )?;
        let arguments = PyDict::new(py);
        arguments.set_item("__bessemer_request__", metadata(py)?)?;
        arguments.set_item("__bessemer_websocket__", channel.clone_ref(py))?;
        let future = state.dispatch.bind(py).call1((route_id, arguments))?;
        let finished_sender = Mutex::new(Some(finished_sender));
        let callback = PyCFunction::new_closure(
            py,
            None,
            None,
            move |_: &Bound<'_, PyTuple>, _: Option<&Bound<'_, PyDict>>| -> PyResult<()> {
                // A handler that returns without accepting denies the handshake.
                channel.get().handshake.lock().unwrap().take();
                if let Some(sender) = finished_sender.lock().unwrap().take() {
                    let _ = sender.send(());
                }
                Ok(())
            },
        )?;
        future.call_method1("add_done_callback", (callback,))?;
        // Cancel the handler if the handshake is abandoned before it accepts.
        Ok(crate::CancelOnDrop {
            target: crate::CancelTarget::Python(future.unbind()),
            armed: true,
        })
    });
    let Ok(invocation) = submitted else {
        return crate::error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error");
    };
    let mut pending = PendingHandler(Some((finished, invocation, context)), shared.clone());
    let (subprotocol, extra_headers) = match tokio::time::timeout(timeout, accept_receiver).await {
        Ok(Ok(HandshakeReply::Accept(subprotocol, headers))) => (subprotocol, headers),
        Ok(denied) => {
            // Denied (or returned without accepting). The handler may still be
            // running or cleaning up: keep ownership and the slot until it ends.
            let (finished, invocation, context) = pending.take();
            tokio::spawn(async move {
                settle_handler(finished, invocation).await;
                drop(context);
            });
            let response = match denied {
                Ok(HandshakeReply::Deny(response)) => response,
                _ => crate::error(StatusCode::FORBIDDEN, "WebSocket connection denied"),
            };
            return closing(response, http2);
        }
        Err(_) => {
            // Dropping `pending` cancels the handler and keeps the connection
            // slot until its cleanup has finished.
            drop(pending);
            return closing(
                crate::error(StatusCode::GATEWAY_TIMEOUT, "WebSocket handshake timed out"),
                http2,
            );
        }
    };
    // The session now owns the handler: it cancels it if the connection ends
    // first, and keeps the slot until the handler's cleanup has finished.
    let (finished, invocation, context) = pending.take();
    tokio::spawn(session(
        upgrade,
        shared,
        receiver,
        finished,
        invocation,
        context,
        max_message,
        deflate.clone(),
    ));
    let mut response = Body::empty().into_response();
    *response.headers_mut() = extra_headers;
    // HTTP/2 accepts the CONNECT with 200 and the stream becomes the
    // WebSocket; HTTP/1.1 switches the connection's protocol.
    if let Some(key) = key {
        *response.status_mut() = StatusCode::SWITCHING_PROTOCOLS;
        let headers = response.headers_mut();
        headers.insert(header::UPGRADE, HeaderValue::from_static("websocket"));
        headers.insert(header::CONNECTION, HeaderValue::from_static("Upgrade"));
        headers.insert(
            header::SEC_WEBSOCKET_ACCEPT,
            HeaderValue::from_str(&accept_key(key.as_bytes())).unwrap(),
        );
    }
    let headers = response.headers_mut();
    if let Some(deflate) = &deflate
        && let Ok(value) = HeaderValue::from_str(&deflate.response)
    {
        headers.insert(header::SEC_WEBSOCKET_EXTENSIONS, value);
    }
    if let Some(subprotocol) = subprotocol
        && let Ok(value) = HeaderValue::from_str(&subprotocol)
    {
        headers.insert(header::SEC_WEBSOCKET_PROTOCOL, value);
    }
    response
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pending_channel(
        budget: &crate::budget::ByteBudget,
    ) -> (Channel, oneshot::Receiver<HandshakeReply>) {
        let (sender, receiver) = oneshot::channel();
        let (outbound, _messages) = mpsc::unbounded_channel();
        let channel = Channel {
            shared: Arc::new(Shared::new(outbound)),
            handshake: Mutex::new(Some(Handshake {
                sender,
                http2: true,
                max_response_size: 32,
                budget: budget.clone(),
                denial: None,
            })),
        };
        (channel, receiver)
    }

    #[test]
    fn denial_holds_its_budget_until_the_http_body_is_released() {
        let budget = crate::budget::ByteBudget::new(32);
        let (channel, mut receiver) = pending_channel(&budget);
        // A successful CONNECT would establish a tunnel.
        assert!(channel.deny_start(200, vec![]).is_err());
        channel.deny_start(401, vec![]).unwrap();
        Python::attach(|py| {
            let part = PyBytes::new(py, b"abc");
            channel.deny_body(&part, true).unwrap();
            assert_eq!(budget.available(), 29);
            channel.deny_body(&part, false).unwrap();
            assert!(channel.deny_body(&part, false).is_err());
        });
        let HandshakeReply::Deny(response) = receiver.try_recv().unwrap() else {
            panic!("unexpected acceptance");
        };
        let response = closing(response, true);
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        assert!(!response.headers().contains_key(header::CONNECTION));
        assert_eq!(budget.available(), 26);
        drop(response);
        assert_eq!(budget.available(), 32);
    }

    #[test]
    fn denial_releases_incomplete_chunks_on_abort_and_budget_exhaustion() {
        let budget = crate::budget::ByteBudget::new(32);
        let (first, _first_reply) = pending_channel(&budget);
        let (second, mut second_reply) = pending_channel(&budget);
        first.deny_start(401, vec![]).unwrap();
        second.deny_start(403, vec![]).unwrap();
        Python::attach(|py| {
            let part = PyBytes::new(py, &[0; 12]);
            first.deny_body(&part, true).unwrap();
            second.deny_body(&part, true).unwrap();
            assert_eq!(budget.available(), 8);
            assert!(second.deny_body(&part, false).is_err());
        });
        let HandshakeReply::Deny(response) = second_reply.try_recv().unwrap() else {
            panic!("unexpected acceptance");
        };
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(budget.available(), 20);
        first.close(1008, "").unwrap();
        assert_eq!(budget.available(), 32);
    }

    #[test]
    fn accept_key_matches_rfc_6455_example() {
        assert_eq!(
            accept_key(b"dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
        );
    }

    #[test]
    fn unmask_matches_bytewise_xor() {
        for length in 0..40 {
            let original: Vec<u8> = (0..length).map(|value: u32| (value * 7) as u8).collect();
            let mask = [0x12, 0x34, 0x56, 0x78];
            let mut data = original.clone();
            unmask(&mut data, mask);
            for (index, byte) in data.iter().enumerate() {
                assert_eq!(*byte, original[index] ^ mask[index % 4]);
            }
        }
    }

    fn masked(fin: bool, opcode: u8, payload: &[u8]) -> Vec<u8> {
        let mask = [1, 2, 3, 4];
        let mut output = vec![(if fin { 0x80 } else { 0 }) | opcode];
        if payload.len() < 126 {
            output.push(0x80 | payload.len() as u8);
        } else {
            output.push(0x80 | 126);
            output.extend_from_slice(&(payload.len() as u16).to_be_bytes());
        }
        output.extend_from_slice(&mask);
        output.extend(
            payload
                .iter()
                .enumerate()
                .map(|(index, byte)| byte ^ mask[index % 4]),
        );
        output
    }

    #[tokio::test]
    async fn pings_are_coalesced_into_one_pending_pong() {
        let (outbound, mut receiver) = mpsc::unbounded_channel();
        let shared = Arc::new(Shared::new(outbound));
        let mut input = Vec::new();
        for index in 0..1000u16 {
            input.extend(masked(true, PING, &index.to_be_bytes()));
        }
        // The input ends without a close, as if the peer vanished.
        let code = read_loop(
            Input::new(&input[..], READ_BUFFER),
            shared.clone(),
            1024,
            None,
        )
        .await;
        assert_eq!(code, Some(1006));
        let mut pongs = 0;
        while let Ok(item) = receiver.try_recv() {
            assert!(matches!(item, Outbound::Pong));
            pongs += 1;
        }
        assert_eq!(pongs, 1);
        assert_eq!(
            shared.pong.lock().unwrap().as_deref(),
            Some(&999u16.to_be_bytes()[..])
        );
    }

    fn test_shared() -> Arc<Shared> {
        let (outbound, receiver) = mpsc::unbounded_channel();
        std::mem::forget(receiver);
        Arc::new(Shared::new(outbound))
    }

    /// A session whose deliveries are appended to a Python list, standing in
    /// for the handler's queue.
    fn collecting_shared() -> (Arc<Shared>, Py<PyList>) {
        let shared = test_shared();
        let messages = Python::attach(|py| {
            let messages = PyList::empty(py);
            *shared.deliver.lock().unwrap() = Some(messages.getattr("extend").unwrap().unbind());
            messages.unbind()
        });
        (shared, messages)
    }

    fn delivered(messages: &Py<PyList>) -> Vec<String> {
        Python::attach(|py| {
            messages
                .bind(py)
                .iter()
                .map(|item| item.get_item(1).unwrap().to_string())
                .collect()
        })
    }

    /// What `Channel::ack` does when the handler consumes `count` messages.
    fn ack(shared: &Shared, count: usize) {
        shared.unread.lock().unwrap().consume(count);
        shared.room.notify_one();
        shared.credit.add_permits(count);
    }

    fn text_frames(count: usize) -> Vec<u8> {
        (0..count)
            .flat_map(|index| masked(true, TEXT, index.to_string().as_bytes()))
            .collect()
    }

    #[tokio::test(start_paused = true)]
    async fn a_peer_that_leaves_while_the_reader_waits_for_credit_ends_the_session() {
        // The peer sends more messages than there is credit for and leaves
        // while the handler is not reading. The reader gives the handler the
        // close wait to make room for what is still buffered, then reports
        // the connection lost.
        let (shared, messages) = collecting_shared();
        let (mut client, server) = tokio::io::duplex(64 * 1024);
        client.write_all(&text_frames(70)).await.unwrap();
        drop(client);
        let started = tokio::time::Instant::now();
        let input = Input::new(server, READ_BUFFER);
        let code = read_loop(input, shared.clone(), 1024, None).await;
        assert_eq!(code, Some(1006));
        assert_eq!(started.elapsed(), CLOSE_WAIT);
        assert_eq!(delivered(&messages).len(), INBOUND_CREDIT);

        // With nothing whole left to deliver it ends at once.
        let (shared, messages) = collecting_shared();
        let (mut client, server) = tokio::io::duplex(64 * 1024);
        let mut bytes = text_frames(INBOUND_CREDIT);
        bytes.extend_from_slice(&masked(true, TEXT, b"cut short")[..5]);
        client.write_all(&bytes).await.unwrap();
        drop(client);
        let started = tokio::time::Instant::now();
        let input = Input::new(server, READ_BUFFER);
        let code = read_loop(input, shared.clone(), 1024, None).await;
        assert_eq!(code, Some(1006));
        assert_eq!(started.elapsed(), Duration::ZERO);
        assert_eq!(delivered(&messages).len(), INBOUND_CREDIT);
    }

    #[tokio::test(start_paused = true)]
    async fn a_handler_that_reads_later_gets_everything_sent_before_the_peer_left() {
        let (shared, messages) = collecting_shared();
        let (mut client, server) = tokio::io::duplex(64 * 1024);
        let mut bytes = text_frames(70);
        bytes.extend(masked(true, CLOSE, &4001u16.to_be_bytes()));
        client.write_all(&bytes).await.unwrap();
        drop(client);
        let input = Input::new(server, READ_BUFFER);
        let reader = tokio::spawn(read_loop(input, shared.clone(), 1024, None));
        // The handler starts reading a second later, one message at a time,
        // each taking longer than the close wait would allow in one go.
        tokio::time::sleep(Duration::from_secs(1)).await;
        let mut consumed = 0;
        while !reader.is_finished() {
            if delivered(&messages).len() > consumed {
                ack(&shared, 1);
                consumed += 1;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        assert_eq!(reader.await.unwrap(), Some(4001));
        let expected: Vec<String> = (0..70).map(|index| index.to_string()).collect();
        assert_eq!(delivered(&messages), expected);
    }

    /// What the session does when the writer reports a failed write.
    fn fail_writes(shared: &Shared) {
        shared.write_failed.store(true, Ordering::Release);
        shared.write_failure.notify_one();
    }

    #[tokio::test(start_paused = true)]
    async fn after_a_failed_write_what_the_peer_sent_is_still_delivered() {
        // The peer sent 70 messages and its close, then went; a reply had
        // already failed. A handler that reads slowly gets every message and
        // the peer's own close code.
        let (shared, messages) = collecting_shared();
        let (mut client, server) = tokio::io::duplex(64 * 1024);
        let mut bytes = text_frames(70);
        bytes.extend(masked(true, CLOSE, &4001u16.to_be_bytes()));
        client.write_all(&bytes).await.unwrap();
        let reader = tokio::spawn(read_loop(
            Input::new(server, READ_BUFFER),
            shared.clone(),
            1024,
            None,
        ));
        tokio::time::sleep(Duration::from_millis(10)).await;
        fail_writes(&shared);
        let mut consumed = 0;
        while !reader.is_finished() {
            if delivered(&messages).len() > consumed {
                ack(&shared, 1);
                consumed += 1;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert_eq!(reader.await.unwrap(), Some(4001));
        let expected: Vec<String> = (0..70).map(|index| index.to_string()).collect();
        assert_eq!(delivered(&messages), expected);
        drop(client);

        // Without a close frame, and with the transport still open (a peer
        // that stopped reading but not its connection): everything sent is
        // delivered, then the session ends after the close wait as a lost
        // connection, rather than waiting for ever.
        let (shared, messages) = collecting_shared();
        let (mut client, server) = tokio::io::duplex(64 * 1024);
        client.write_all(&text_frames(70)).await.unwrap();
        let reader = tokio::spawn(read_loop(
            Input::new(server, READ_BUFFER),
            shared.clone(),
            1024,
            None,
        ));
        tokio::time::sleep(Duration::from_millis(10)).await;
        fail_writes(&shared);
        let mut consumed = 0;
        while !reader.is_finished() {
            if delivered(&messages).len() > consumed {
                ack(&shared, 1);
                consumed += 1;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert_eq!(reader.await.unwrap(), Some(1006));
        assert_eq!(delivered(&messages).len(), 70);
        drop(client);

        // A handler that never receives, with the reader parked behind a
        // full buffer: released a close wait after the write failed.
        let (shared, messages) = collecting_shared();
        let (mut client, server) = tokio::io::duplex(1024);
        let filler = masked(true, BINARY, &[0; 100]);
        let sender = tokio::spawn(async move {
            client
                .write_all(&text_frames(INBOUND_CREDIT))
                .await
                .unwrap();
            loop {
                client.write_all(&filler).await.unwrap();
            }
        });
        let reader = tokio::spawn(read_loop(
            Input::new(server, READ_BUFFER),
            shared.clone(),
            1024,
            None,
        ));
        tokio::time::sleep(Duration::from_secs(60)).await;
        assert!(!reader.is_finished());
        let failed = tokio::time::Instant::now();
        fail_writes(&shared);
        assert_eq!(reader.await.unwrap(), Some(1006));
        assert_eq!(failed.elapsed(), CLOSE_WAIT);
        assert_eq!(delivered(&messages).len(), INBOUND_CREDIT);
        sender.abort();
    }

    #[tokio::test(start_paused = true)]
    async fn a_waiting_reader_buffers_no_more_than_its_input_buffer() {
        // A peer that stays connected and keeps sending while the handler is
        // not reading is not disconnected, and fills only the input buffer.
        let (shared, messages) = collecting_shared();
        let (mut client, server) = tokio::io::duplex(1024);
        let frames = text_frames(INBOUND_CREDIT);
        let chunk = masked(true, BINARY, &[0; 100]);
        let sent = Arc::new(AtomicUsize::new(0));
        let sender = {
            let sent = sent.clone();
            tokio::spawn(async move {
                client.write_all(&frames).await.unwrap();
                loop {
                    client.write_all(&chunk).await.unwrap();
                    sent.fetch_add(chunk.len(), Ordering::Relaxed);
                }
            })
        };
        let input = Input::new(server, READ_BUFFER);
        let reader = tokio::spawn(read_loop(input, shared.clone(), 1024, None));
        tokio::time::sleep(Duration::from_secs(60)).await;
        assert!(!reader.is_finished());
        assert_eq!(delivered(&messages).len(), INBOUND_CREDIT);
        // The input buffer, the pipe and one partly written frame at most.
        let sent = sent.load(Ordering::Relaxed);
        assert!(sent <= READ_BUFFER + 1024 + 106, "{sent} bytes accepted");
        // The handler resumes reading and the reader carries on.
        ack(&shared, INBOUND_CREDIT);
        tokio::time::sleep(Duration::from_secs(1)).await;
        assert!(!reader.is_finished());
        assert_eq!(delivered(&messages).len(), 2 * INBOUND_CREDIT);
        sender.abort();
        reader.abort();
    }

    #[test]
    fn unread_bytes_follow_the_handler_in_arrival_order() {
        let mut unread = Unread::default();
        for size in [10, 200, 3000] {
            unread.push(size);
        }
        assert_eq!(unread.bytes, 3210);
        unread.consume(1);
        assert_eq!(unread.bytes, 3200);
        // More acknowledgements than messages (a close is never counted)
        // cannot take the total below zero.
        unread.consume(5);
        assert_eq!((unread.bytes, unread.sizes.len()), (0, 0));
        assert_eq!(unread_limit(16), INBOUND_BYTES_FLOOR);
        assert_eq!(unread_limit(1 << 20), 1 << 20);
    }

    #[tokio::test]
    async fn the_reader_waits_for_room_until_the_handler_consumes() {
        let shared = test_shared();
        let limit = unread_limit(1024);
        shared.unread.lock().unwrap().push(limit);
        let waiting = {
            let shared = shared.clone();
            tokio::spawn(async move { room(&shared, limit).await })
        };
        tokio::time::sleep(Duration::from_millis(20)).await;
        assert!(
            !waiting.is_finished(),
            "no room until a message is consumed"
        );
        // What `Channel::ack` does for one consumed message.
        shared.unread.lock().unwrap().consume(1);
        shared.room.notify_one();
        tokio::time::timeout(Duration::from_secs(2), waiting)
            .await
            .expect("an acknowledgement makes room")
            .unwrap();
    }

    /// A masked frame with RSV1 set on its first byte.
    fn compressed(fin: bool, opcode: u8, payload: &[u8]) -> Vec<u8> {
        let mut frame = masked(fin, opcode, payload);
        frame[0] |= 0x40;
        frame
    }

    #[tokio::test]
    async fn compressed_frames_are_checked_against_the_agreement() {
        let agreement = crate::permessage_deflate::negotiate(std::iter::once("permessage-deflate"));
        let agreement = agreement.unwrap();
        let text = "compress me please ".repeat(40);
        let deflated = agreement.compress(text.as_bytes()).unwrap();
        let bomb = agreement.compress(&vec![b'a'; 1 << 16]).unwrap();
        let cases: Vec<(Vec<u8>, bool, Option<u16>)> = vec![
            // RSV1 without negotiation is a protocol error.
            (compressed(true, TEXT, &deflated), false, Some(1002)),
            // Control frames and continuations never carry RSV1.
            (compressed(true, PING, b""), true, Some(1002)),
            (
                [
                    masked(false, TEXT, &deflated[..4]),
                    compressed(true, 0, &deflated[4..]),
                ]
                .concat(),
                true,
                Some(1002),
            ),
            // Not a DEFLATE stream.
            (compressed(true, BINARY, &[0xff; 8]), true, Some(1007)),
            // Small on the wire, too big once inflated.
            (compressed(true, BINARY, &bomb), true, Some(1009)),
            // A valid compressed message (split over two frames) is accepted;
            // with no handler attached delivery stops the loop without a code.
            (
                [
                    compressed(false, TEXT, &deflated[..5]),
                    masked(true, 0, &deflated[5..]),
                ]
                .concat(),
                true,
                None,
            ),
        ];
        for (index, (input, negotiated, expected)) in cases.into_iter().enumerate() {
            let inflater = negotiated.then(|| agreement.inflater());
            let code = read_loop(
                Input::new(&input[..], READ_BUFFER),
                test_shared(),
                4096,
                inflater,
            )
            .await;
            assert_eq!(code, expected, "case {index}");
        }
    }

    #[tokio::test]
    async fn frames_are_parsed_and_protocol_errors_detected() {
        let mut input = masked(true, TEXT, b"hello");
        input.extend(masked(true, BINARY, &[7u8; 300]));
        let mut reader = &input[..];
        let frame = read_frame(&mut reader, 1024).await.unwrap();
        assert_eq!(
            (frame.fin, frame.opcode, &frame.payload[..]),
            (true, TEXT, &b"hello"[..])
        );
        let frame = read_frame(&mut reader, 1024).await.unwrap();
        assert_eq!(frame.payload, vec![7u8; 300]);
        assert!(matches!(
            read_frame(&mut reader, 1024).await,
            Err(Failure::Gone)
        ));
        // Unmasked, reserved-bit, oversized and fragmented control frames.
        // RSV1 depends on negotiation and is checked by the read loop.
        for (bytes, code) in [
            (vec![0x81, 0x00], 1002),
            (vec![0xA1, 0x80, 0, 0, 0, 0], 1002),
            (vec![0x91, 0x80, 0, 0, 0, 0], 1002),
            (masked(true, BINARY, &[0; 300]), 1009),
            (masked(false, PING, b""), 1002),
        ] {
            let result = read_frame(&mut &bytes[..], 256).await;
            assert!(matches!(result, Err(Failure::Protocol(value)) if value == code));
        }
    }

    #[test]
    fn frame_buffered_requires_the_whole_frame() {
        let frame = masked(true, TEXT, &[b'x'; 300]);
        assert!(frame_buffered(&frame));
        for cut in [0, 1, 3, 7, frame.len() - 1] {
            assert!(!frame_buffered(&frame[..cut]), "cut at {cut}");
        }
        let short = masked(true, TEXT, b"hi");
        assert!(frame_buffered(&short));
        assert!(!frame_buffered(&short[..short.len() - 1]));
    }

    #[test]
    fn server_frames_use_minimal_lengths() {
        for (length, header) in [(5usize, 2usize), (126, 4), (70_000, 10)] {
            let mut output = Vec::new();
            encode_frame(&mut output, BINARY, &vec![0; length]);
            assert_eq!(output.len(), header + length);
            assert_eq!(output[0], 0x82);
        }
    }
}
