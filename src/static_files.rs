//! Native static file serving: `app.static("/assets", directory=...)`.
//!
//! Files are resolved under one canonical root (symlinks that leave it are
//! refused), validated with `ETag` and `Last-Modified`, answered with `304`
//! for conditional requests, sliced for single byte ranges, and served from
//! precompressed `.br` or `.gz` siblings when the client accepts them. Bodies
//! stream from disk in fixed-size chunks, so memory per response is bounded
//! whatever the file size.
//!
//! A body, a mount's or a route's `FileResponse`, reads its file through the
//! process's [`OpenFiles`] table: one descriptor per distinct file being
//! sent, shared by every response sending it and read by position.

use crate::{
    budget::{ByteBudget, BytePermit, FileChunk, FileChunkWait, FileChunks, WholeFile},
    compression::{Preview, Representation, Reselect},
};
use axum::{
    body::{Body, Bytes},
    http::{HeaderMap, HeaderValue, Method, StatusCode, Uri, header},
    response::Response,
};
use http_body::{Frame, SizeHint};
use std::{
    collections::HashMap,
    fs::File,
    future::Future,
    path::{Component, Path, PathBuf},
    pin::Pin,
    sync::{
        Arc, LazyLock, Mutex, PoisonError, Weak,
        atomic::{AtomicUsize, Ordering},
    },
    task::{Context, Poll, ready},
    time::{SystemTime, UNIX_EPOCH},
};

const CHUNK: usize = 64 * 1024;

/// The files with a response body in progress, each held open once.
///
/// Static responses run no handler, and a `FileResponse` body outlives its
/// handler's admission, so without a bound HTTP/2 streams that stop reading
/// could each hold a descriptor and exhaust the process's with a handful of
/// connections. A body holds its file's entry rather than a descriptor of its
/// own, so a hundred streams sending one file cost one descriptor, and the
/// bound is on distinct files: a body for a file that is not open yet is
/// refused with `503` while `capacity` files are. The capacity is the
/// server's `max_connections` ([`limit_open_files`]): HTTP/1.1 sends one
/// response at a time per connection, so it never reaches the bound, and
/// HTTP/2 cannot hold more files open than HTTP/1.1 connections could.
///
/// HTTP/1 prefetches a first chunk when this table has a place. HTTP/2 holds
/// an owned chunk permit for prefetches and later reads.
pub(crate) struct OpenFiles {
    capacity: AtomicUsize,
    files: Mutex<HashMap<FileKey, Weak<SharedFile>>>,
    /// Bodies holding a first chunk that nothing has asked for yet.
    first_chunks: AtomicUsize,
}

/// One table per process, since descriptors are a per-process resource.
static OPEN_FILES: LazyLock<Arc<OpenFiles>> = LazyLock::new(|| OpenFiles::new(1024));

/// Size the process's table of open files; called with `max_connections`
/// when a server is built.
pub(crate) fn limit_open_files(max_connections: usize) {
    OPEN_FILES
        .capacity
        .store(max_connections.max(1), Ordering::Relaxed);
}

impl OpenFiles {
    fn new(capacity: usize) -> Arc<Self> {
        Arc::new(Self {
            capacity: AtomicUsize::new(capacity.max(1)),
            files: Mutex::new(HashMap::new()),
            first_chunks: AtomicUsize::new(0),
        })
    }

    /// Take a place for a first chunk read ahead of its body's first poll,
    /// if fewer than `capacity` bodies hold one.
    fn hold_first_chunk(&self) -> bool {
        let capacity = self.capacity.load(Ordering::Relaxed);
        self.first_chunks
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |held| {
                (held < capacity).then_some(held + 1)
            })
            .is_ok()
    }

    /// The shared entry for the file just opened as `file`, or `None` when
    /// that file is not open yet and the table is full. When it is open
    /// already, `file` is closed and the open descriptor used: both name the
    /// same inode, so they read the same bytes.
    fn share(
        self: &Arc<Self>,
        file: File,
        metadata: &std::fs::Metadata,
    ) -> Option<Arc<SharedFile>> {
        let key = file_key(metadata);
        let mut files = self.files.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(shared) = files.get(&key).and_then(Weak::upgrade) {
            return Some(shared);
        }
        let capacity = self.capacity.load(Ordering::Relaxed);
        if files.len() >= capacity {
            // An entry whose last body is being dropped can linger briefly.
            files.retain(|_, entry| entry.strong_count() > 0);
            if files.len() >= capacity {
                return None;
            }
        }
        let shared = Arc::new(SharedFile {
            file,
            key,
            table: self.clone(),
        });
        files.insert(key, Arc::downgrade(&shared));
        Some(shared)
    }

    #[cfg(test)]
    fn open(&self) -> usize {
        let files = self.files.lock().unwrap();
        files
            .values()
            .filter(|entry| entry.strong_count() > 0)
            .count()
    }

    #[cfg(test)]
    fn first_chunks(&self) -> usize {
        self.first_chunks.load(Ordering::Relaxed)
    }
}

/// A body's first chunk. For HTTP/1 the table counts it until it is handed
/// over or dropped. For HTTP/2 the bytes own a transport-lifetime permit.
struct FirstChunk {
    bytes: Bytes,
    table: Option<Arc<OpenFiles>>,
}

impl Drop for FirstChunk {
    fn drop(&mut self) {
        if let Some(table) = &self.table {
            table.first_chunks.fetch_sub(1, Ordering::Relaxed);
        }
    }
}

/// An open file in [`OpenFiles`], closed with its last body.
struct SharedFile {
    file: File,
    key: FileKey,
    table: Arc<OpenFiles>,
}

#[derive(Clone)]
pub(crate) struct FileProbe {
    file: Arc<SharedFile>,
    length: usize,
}

impl FileProbe {
    pub(crate) fn length(&self) -> usize {
        self.length
    }

    pub(crate) fn read(&self) -> std::io::Result<Bytes> {
        let bytes = read_chunk(&self.file.file, 0, self.length)?;
        if bytes.len() != self.length {
            return Err(std::io::ErrorKind::UnexpectedEof.into());
        }
        Ok(bytes)
    }
}

enum OpenedFile {
    Owned(File),
    Shared(Arc<SharedFile>),
}

impl OpenedFile {
    fn share(self, open: &Arc<OpenFiles>, metadata: &std::fs::Metadata) -> Option<Arc<SharedFile>> {
        match self {
            Self::Owned(file) => open.share(file, metadata),
            Self::Shared(file) => Some(file),
        }
    }
}

impl Drop for SharedFile {
    fn drop(&mut self) {
        let mut files = self
            .table
            .files
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        // Unless a new open of the same file has replaced this entry.
        if files
            .get(&self.key)
            .is_some_and(|entry| entry.strong_count() == 0)
        {
            files.remove(&self.key);
        }
    }
}

/// A file's identity: its device and inode, taken from the opened
/// descriptor, so a path replaced by another file is a new entry while the
/// responses already sending the old one finish with the old one.
#[cfg(unix)]
type FileKey = (u64, u64);

#[cfg(unix)]
fn file_key(metadata: &std::fs::Metadata) -> FileKey {
    use std::os::unix::fs::MetadataExt;
    (metadata.dev(), metadata.ino())
}

/// Without a portable file identity each body is its own entry, so the
/// bound counts responses rather than files.
#[cfg(not(unix))]
type FileKey = u64;

#[cfg(not(unix))]
fn file_key(_: &std::fs::Metadata) -> FileKey {
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    NEXT.fetch_add(1, Ordering::Relaxed)
}

#[cfg(unix)]
fn read_at(file: &File, buffer: &mut [u8], offset: u64) -> std::io::Result<usize> {
    std::os::unix::fs::FileExt::read_at(file, buffer, offset)
}

#[cfg(windows)]
fn read_at(file: &File, buffer: &mut [u8], offset: u64) -> std::io::Result<usize> {
    std::os::windows::fs::FileExt::seek_read(file, buffer, offset)
}

/// Up to `want` bytes at `offset`; fewer only at the end of the file.
fn read_chunk(file: &File, offset: u64, want: usize) -> std::io::Result<Bytes> {
    let mut buffer = vec![0; want];
    let mut filled = 0;
    while filled < want {
        match read_at(file, &mut buffer[filled..], offset + filled as u64) {
            Ok(0) => break,
            Ok(read) => filled += read,
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
    buffer.truncate(filled);
    Ok(Bytes::from(buffer))
}

fn chunk_len(remaining: u64) -> usize {
    usize::try_from(remaining).map_or(CHUNK, |left| left.min(CHUNK))
}

/// The request headers a file response depends on, copied for the blocking
/// pool.
fn conditions(headers: &HeaderMap) -> HeaderMap {
    let mut kept = HeaderMap::new();
    for name in [
        header::IF_NONE_MATCH,
        header::IF_MODIFIED_SINCE,
        header::RANGE,
        header::IF_RANGE,
        header::ACCEPT_ENCODING,
    ] {
        for value in headers.get_all(&name) {
            kept.append(name.clone(), value.clone());
        }
    }
    kept
}

fn capacity_full() -> Response {
    crate::capacity_response("Static file capacity is full", false)
}

fn internal_error() -> Response {
    crate::error(StatusCode::INTERNAL_SERVER_ERROR, "Internal Server Error")
}

pub(crate) struct StaticDir {
    root_path: String,
    root: PathBuf,
    root_fd: Arc<RootHandle>,
    html: bool,
    cache_control: Option<HeaderValue>,
    /// The process's table of open files, shared with every other mount and
    /// with `FileResponse` bodies.
    open: Arc<OpenFiles>,
}

pub(crate) struct FileRequest {
    headers: HeaderMap,
    method: Method,
    chunks: Option<FileChunks>,
    preview: Option<Preview>,
}

impl FileRequest {
    pub(crate) fn new(headers: &HeaderMap, method: &Method, chunks: Option<&FileChunks>) -> Self {
        Self {
            headers: conditions(headers),
            method: method.clone(),
            chunks: chunks.cloned(),
            preview: None,
        }
    }

    pub(crate) fn with_preview(mut self, preview: Option<Preview>) -> Self {
        self.preview = preview;
        self
    }

    fn wants_probe(&self, response: &Response, length: u64) -> bool {
        self.preview.is_some_and(|preview| {
            preview.needs_probe(response, length, self.method == Method::HEAD)
        })
    }
}

impl StaticDir {
    pub(crate) fn new(
        directory: &str,
        html: bool,
        cache_control: Option<&str>,
        root_path: &str,
    ) -> Result<Self, String> {
        let root = std::fs::canonicalize(directory)
            .map_err(|_| format!("static directory does not exist: {directory}"))?;
        if !root.is_dir() {
            return Err(format!("static directory is not a directory: {directory}"));
        }
        let root_fd = pinned_directory(&root)
            .map_err(|_| format!("static directory cannot be opened: {directory}"))?;
        let cache_control = cache_control
            .map(HeaderValue::from_str)
            .transpose()
            .map_err(|_| "static cache_control is not a valid header value".to_owned())?;
        Ok(Self {
            root,
            root_fd: Arc::new(root_fd),
            root_path: root_path.to_owned(),
            html,
            cache_control,
            open: OPEN_FILES.clone(),
        })
    }

    pub(crate) async fn serve(
        self: &Arc<Self>,
        relative: &str,
        uri: &Uri,
        request: FileRequest,
    ) -> Response {
        let Some(cleaned) = clean(relative) else {
            return not_found();
        };
        // Relative links in an index page resolve against its directory, so
        // the URL must end in a slash before the index is served.
        let needs_slash = !relative.is_empty() && !relative.ends_with('/');
        let files = self.clone();
        let uri = uri.clone();
        // Resolving, probing siblings, opening, validating and the first
        // read are one trip to the blocking pool.
        tokio::task::spawn_blocking(move || files.respond(cleaned, needs_slash, uri, request, None))
            .await
            .unwrap_or_else(|_| internal_error())
    }

    /// `exact` is as for [`not_modified`]. Runs on the blocking pool.
    fn respond(
        self: &Arc<Self>,
        cleaned: PathBuf,
        needs_slash: bool,
        uri: Uri,
        request: FileRequest,
        exact: Option<bool>,
    ) -> Response {
        let mut response = self.select(&cleaned, needs_slash, &uri, &request, exact);
        // A 304 chosen by comparing If-None-Match weakly may stand for another
        // representation than the one this client is sent; compression,
        // which knows, can have it selected again.
        if exact.is_none()
            && response.status() == StatusCode::NOT_MODIFIED
            && request.headers.contains_key(header::IF_NONE_MATCH)
            && let Some(representation) = response.extensions_mut().get_mut::<Representation>()
        {
            let files = self.clone();
            representation.reselect = Some(Reselect::new(move |weak| {
                files.respond(cleaned, needs_slash, uri, request, Some(weak))
            }));
        }
        response
    }

    fn select(
        &self,
        cleaned: &Path,
        needs_slash: bool,
        uri: &Uri,
        request: &FileRequest,
        exact: Option<bool>,
    ) -> Response {
        let headers = &request.headers;
        let Some((identity, metadata, directory, logical)) = self.resolve(cleaned) else {
            return not_found();
        };
        if directory && needs_slash {
            return redirect_to_directory(uri, &self.root_path);
        }
        let mut response_headers = HeaderMap::new();
        response_headers.insert(header::CONTENT_TYPE, content_type(&logical));
        if let Some(cache_control) = &self.cache_control {
            response_headers.insert(header::CACHE_CONTROL, cache_control.clone());
        }

        // Choose the representation first: validators, Vary and the body all
        // belong to it, and conditional requests are judged against it. A
        // `304` carries Vary too, so siblings are probed before validators
        // are compared.
        let (variants_exist, encoded) = self.precompressed(&logical, headers);
        let has_encoding = encoded.is_some();
        if variants_exist {
            response_headers.append(header::VARY, HeaderValue::from_static("Accept-Encoding"));
        }
        let (file, metadata, etag) = match encoded {
            Some((coding, sibling, sibling_metadata)) => {
                response_headers.insert(header::CONTENT_ENCODING, HeaderValue::from_static(coding));
                // Each encoding is its own representation, validated by the
                // sibling's own metadata, so regenerating it changes its tag.
                let tag = entity_tag(sibling_metadata.len(), sibling_metadata.modified().ok());
                let mut tag = tag.as_bytes()[..tag.len() - 1].to_vec();
                tag.extend_from_slice(format!("-{coding}\"").as_bytes());
                (
                    sibling,
                    sibling_metadata,
                    HeaderValue::from_bytes(&tag).unwrap(),
                )
            }
            None => {
                let tag = entity_tag(metadata.len(), metadata.modified().ok());
                (identity, metadata, tag)
            }
        };
        let length = metadata.len();
        let modified = metadata.modified().ok();
        if let Some(value) = modified
            .and_then(file_http_date)
            .and_then(|value| HeaderValue::from_str(&value).ok())
        {
            response_headers.insert(header::LAST_MODIFIED, value);
        }
        response_headers.insert(header::ETAG, etag.clone());
        if not_modified(headers, &etag, modified, exact) {
            let representation = Representation {
                content_type: response_headers.remove(header::CONTENT_TYPE),
                length,
                encoded: response_headers.remove(header::CONTENT_ENCODING).is_some(),
                reselect: None,
            };
            let mut response =
                with_headers(StatusCode::NOT_MODIFIED, response_headers, Body::empty());
            response.extensions_mut().insert(representation);
            if request.wants_probe(&response, length) {
                let Some(shared) = self.open.share(file, &metadata) else {
                    return capacity_full();
                };
                response.extensions_mut().insert(FileProbe {
                    file: shared,
                    length: length as usize,
                });
            }
            return response;
        }
        let mut status = StatusCode::OK;
        let (mut start, mut size) = (0, length);
        if !has_encoding {
            // Byte ranges are offered on the identity representation only.
            response_headers.insert(header::ACCEPT_RANGES, HeaderValue::from_static("bytes"));
            let range = headers
                .get(header::RANGE)
                .filter(|_| if_range_matches(headers, &etag, modified))
                .and_then(|value| value.to_str().ok());
            if let Some(range) = range.filter(|_| request.method == Method::GET) {
                match parse_range(range, length) {
                    Range::Satisfiable(first, last) => {
                        response_headers.insert(
                            header::CONTENT_RANGE,
                            HeaderValue::from_str(&format!("bytes {first}-{last}/{length}"))
                                .unwrap(),
                        );
                        status = StatusCode::PARTIAL_CONTENT;
                        (start, size) = (first, last - first + 1);
                    }
                    Range::Unsatisfiable => {
                        response_headers.remove(header::CONTENT_TYPE);
                        response_headers.insert(
                            header::CONTENT_RANGE,
                            HeaderValue::from_str(&format!("bytes */{length}")).unwrap(),
                        );
                        return with_headers(
                            StatusCode::RANGE_NOT_SATISFIABLE,
                            response_headers,
                            Body::empty(),
                        );
                    }
                    Range::Ignored => {}
                }
            }
        }
        let representation = (status == StatusCode::PARTIAL_CONTENT).then(|| Representation {
            content_type: response_headers.get(header::CONTENT_TYPE).cloned(),
            length,
            encoded: false,
            reselect: None,
        });
        let body = if request.method == Method::HEAD {
            // The length the GET would send, as a header compression can read.
            response_headers.insert(header::CONTENT_LENGTH, HeaderValue::from(size));
            Body::new(Unsent(size))
        } else {
            Body::empty()
        };
        let mut response = with_headers(status, response_headers, body);
        if request.method != Method::HEAD {
            let Some(shared) = self.open.share(file, &metadata) else {
                return capacity_full();
            };
            FileBody::attach(&mut response, shared, start, size, request.chunks.clone());
        } else if request.wants_probe(&response, length) {
            let Some(shared) = self.open.share(file, &metadata) else {
                return capacity_full();
            };
            response.extensions_mut().insert(FileProbe {
                file: shared,
                length: length as usize,
            });
        }
        if status == StatusCode::OK {
            response.extensions_mut().insert(crate::budget::Unreserved);
        }
        if let Some(representation) = representation {
            response.extensions_mut().insert(representation);
        }
        response
    }

    /// Whether `.br`/`.gz` siblings exist, and the one the client accepts.
    fn precompressed(
        &self,
        path: &Path,
        headers: &HeaderMap,
    ) -> (bool, Option<(&'static str, File, std::fs::Metadata)>) {
        let mut variants_exist = false;
        for (coding, suffix) in [("br", ".br"), ("gzip", ".gz")] {
            let mut sibling = path.to_path_buf().into_os_string();
            sibling.push(suffix);
            let sibling = PathBuf::from(sibling);
            let Some(canonical) = self.canonical_contained(&sibling) else {
                continue;
            };
            let Ok((file, metadata)) = self.open_file(&canonical) else {
                continue;
            };
            variants_exist = true;
            if accepts(headers, coding) {
                return (true, Some((coding, file, metadata)));
            }
        }
        (variants_exist, None)
    }

    /// The canonical file for a cleaned relative path, inside the root.
    /// Returns the canonical file (for access and containment), its metadata,
    /// whether a directory index was chosen, and the logical path as requested
    /// (for the media type and precompressed siblings), since a symlink's
    /// target may carry a different name. Runs on the blocking pool.
    fn resolve(&self, relative: &Path) -> Option<(File, std::fs::Metadata, bool, PathBuf)> {
        let mut logical = self.root.join(relative);
        let mut path = std::fs::canonicalize(&logical).ok()?;
        if !self.serves(&path) {
            return None;
        }
        let directory = std::fs::metadata(&path).ok()?.is_dir();
        if directory {
            if !self.html {
                return None;
            }
            logical.push("index.html");
            path = std::fs::canonicalize(path.join("index.html")).ok()?;
            if !self.serves(&path) {
                return None;
            }
        }
        let (file, metadata) = self.open_file(&path).ok()?;
        Some((file, metadata, directory, logical))
    }

    /// A canonical path is servable when it lies under the root and no part
    /// of it below the root is hidden, so a visible symlink cannot expose a
    /// dotfile such as `.env` or a `.git` directory.
    fn serves(&self, canonical: &Path) -> bool {
        canonical.strip_prefix(&self.root).is_ok_and(|inside| {
            inside
                .components()
                .all(|part| !part.as_os_str().as_encoded_bytes().starts_with(b"."))
        })
    }

    fn canonical_contained(&self, path: &Path) -> Option<PathBuf> {
        std::fs::canonicalize(path)
            .ok()
            .filter(|path| self.serves(path))
    }

    /// Open a checked canonical path beneath the pinned root.
    fn open_file(&self, path: &Path) -> std::io::Result<(File, std::fs::Metadata)> {
        let relative = path
            .strip_prefix(&self.root)
            .map_err(std::io::Error::other)?;
        open_beneath(&self.root_fd, relative)
    }
}

/// Only plain, visible path segments; anything else is treated as absent.
fn clean(relative: &str) -> Option<PathBuf> {
    if relative.contains(['\0', '\\']) {
        return None;
    }
    let mut cleaned = PathBuf::new();
    for component in Path::new(relative).components() {
        match component {
            Component::Normal(segment) => {
                // Dotfiles such as .env and .git are never served.
                if segment.as_encoded_bytes().first() == Some(&b'.') {
                    return None;
                }
                cleaned.push(segment);
            }
            Component::CurDir => {}
            _ => return None,
        }
    }
    Some(cleaned)
}

fn with_headers(status: StatusCode, headers: HeaderMap, body: Body) -> Response {
    let mut response = Response::new(body);
    *response.status_mut() = status;
    *response.headers_mut() = headers;
    response
}

pub(crate) fn redirect_to_directory(uri: &Uri, root_path: &str) -> Response {
    // A Location starting `//`, or `/\` which browsers read the same way, is
    // a protocol-relative URL that would send the client to another host.
    if protocol_relative(uri.path()) || protocol_relative(root_path) {
        return not_found();
    }
    let mut location = format!("{root_path}{}/", uri.path());
    if let Some(query) = uri.query() {
        location.push('?');
        location.push_str(query);
    }
    let mut response = Response::new(Body::empty());
    *response.status_mut() = StatusCode::TEMPORARY_REDIRECT;
    if let Ok(value) = HeaderValue::from_str(&location) {
        response.headers_mut().insert(header::LOCATION, value);
    }
    response
}

/// Whether a browser would resolve `path`, used as a Location, against
/// another host.
pub(crate) fn protocol_relative(path: &str) -> bool {
    matches!(path.as_bytes().get(1), Some(b'/' | b'\\'))
}

fn not_found() -> Response {
    crate::error(StatusCode::NOT_FOUND, "Not Found")
}

type RawFileHeaders = Vec<(Vec<u8>, Vec<u8>)>;

enum Pending {
    /// Opened when the handler's response became its envelope. The length
    /// left to read is set once `prepare` has chosen the representation, on
    /// the ASGI path; the native path takes the file while it is still unset.
    Open(File, std::fs::Metadata, Option<u64>),
    Closed,
}

/// A file returned from Python's `FileResponse` to be served natively.
#[derive(Clone)]
#[pyo3::pyclass(module = "bessemer._native", name = "_ResponseFile", from_py_object)]
pub(crate) struct PendingFile(Arc<Mutex<Pending>>);

impl PendingFile {
    /// The opened file to serve on the native path; `None` once it was
    /// taken, closed, or prepared for the ASGI path.
    pub(crate) fn take(&self) -> Option<(File, std::fs::Metadata)> {
        let mut pending = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        match std::mem::replace(&mut *pending, Pending::Closed) {
            Pending::Open(file, metadata, None) => Some((file, metadata)),
            other => {
                *pending = other;
                None
            }
        }
    }
}

/// Open a `FileResponse` path for reading without waiting on anything that
/// is not a regular file: with `O_NONBLOCK`, opening a FIFO returns at once,
/// and the type is checked on the opened descriptor, so a path replaced after
/// `FileResponse` checked it is refused rather than read.
fn open_regular(path: &Path) -> std::io::Result<(File, std::fs::Metadata)> {
    #[cfg(unix)]
    let file = {
        use rustix::fs::{Mode, OFlags, open};
        File::from(open(
            path,
            OFlags::RDONLY | OFlags::NONBLOCK | OFlags::CLOEXEC,
            Mode::empty(),
        )?)
    };
    #[cfg(not(unix))]
    let file = File::open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    Ok((file, metadata))
}

#[pyo3::pymethods]
impl PendingFile {
    /// Open the file now, when the handler's response becomes its envelope,
    /// not when the response is written: cleanup that runs in between (a
    /// `yield` dependency removing the temporary file it made) must not take
    /// the file away. The open cannot wait (see `open_regular`), the
    /// interpreter is released for it, and reading is left to the blocking
    /// pool.
    #[new]
    fn py_new(py: pyo3::Python<'_>, path: &str) -> pyo3::PyResult<Self> {
        let path = PathBuf::from(path);
        let (file, metadata) = py.detach(|| open_regular(&path)).map_err(|error| {
            pyo3::exceptions::PyRuntimeError::new_err(
                if error.kind() == std::io::ErrorKind::InvalidData {
                    "file response path is not a regular file"
                } else {
                    "file response cannot be opened"
                },
            )
        })?;
        Ok(Self(Arc::new(Mutex::new(Pending::Open(
            file, metadata, None,
        )))))
    }

    fn prepare(
        &self,
        py: pyo3::Python<'_>,
        status: u16,
        headers: RawFileHeaders,
        request_headers: RawFileHeaders,
        method: &str,
    ) -> pyo3::PyResult<(u16, RawFileHeaders)> {
        py.detach(|| {
            let parse = |headers: RawFileHeaders| -> pyo3::PyResult<HeaderMap> {
                let mut result = HeaderMap::new();
                for (name, value) in headers {
                    let name = header::HeaderName::from_bytes(&name)
                        .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
                    let value = HeaderValue::from_bytes(&value)
                        .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
                    result.append(name, value);
                }
                Ok(result)
            };
            let mut response = Response::new(Body::empty());
            *response.status_mut() = StatusCode::from_u16(status)
                .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
            *response.headers_mut() = parse(headers)?;
            let mut guard = self.0.lock().unwrap_or_else(PoisonError::into_inner);
            let Pending::Open(file, metadata, remaining) = &mut *guard else {
                return Err(pyo3::exceptions::PyRuntimeError::new_err(
                    "file response is closed",
                ));
            };
            let method = Method::from_bytes(method.as_bytes())
                .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
            let (mut response, selected) =
                select_response_file(metadata, response, &parse(request_headers)?, &method, None);
            *remaining = Some(0);
            if let Some((start, length)) = selected {
                use std::io::{Seek, SeekFrom};
                file.seek(SeekFrom::Start(start))
                    .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e.to_string()))?;
                *remaining = Some(length);
                response
                    .headers_mut()
                    .insert(header::CONTENT_LENGTH, HeaderValue::from(length));
            }
            Ok((
                response.status().as_u16(),
                response
                    .headers()
                    .iter()
                    .map(|(name, value)| {
                        (name.as_str().as_bytes().to_vec(), value.as_bytes().to_vec())
                    })
                    .collect(),
            ))
        })
    }

    fn read_chunk(&self, py: pyo3::Python<'_>) -> pyo3::PyResult<Vec<u8>> {
        py.detach(|| {
            use std::io::Read;
            let mut guard = self.0.lock().unwrap_or_else(PoisonError::into_inner);
            let Pending::Open(file, _, remaining) = &mut *guard else {
                return Ok(Vec::new());
            };
            let length = remaining.map_or(CHUNK, |n| n.min(CHUNK as u64) as usize);
            let mut buf = vec![0u8; length];
            let n = file
                .read(&mut buf)
                .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e.to_string()))?;
            if let Some(remaining) = remaining {
                *remaining -= n as u64;
            }
            buf.truncate(n);
            Ok(buf)
        })
    }

    fn close(&self, py: pyo3::Python<'_>) {
        py.detach(|| {
            *self.0.lock().unwrap_or_else(PoisonError::into_inner) = Pending::Closed;
        });
    }
}

/// Serve a route handler's `FileResponse` on the native static-file path,
/// supporting `If-None-Match`, `If-Modified-Since`, `If-Range`, and single
/// byte ranges (`206 Partial Content`, `416 Range Not Satisfiable`). The file
/// was opened and checked when the response was created; it is first read on
/// the blocking pool, and its body shares the process's table of open files
/// with the static mounts.
pub(crate) async fn serve_response_file(
    file: File,
    metadata: std::fs::Metadata,
    response: Response,
    request: FileRequest,
) -> Response {
    respond_with_file(&OPEN_FILES, move || Ok((file, metadata)), response, request).await
}

/// `source` yields the opened, checked file; it runs on the blocking pool.
async fn respond_with_file(
    open: &Arc<OpenFiles>,
    source: impl FnOnce() -> std::io::Result<(File, std::fs::Metadata)> + Send + 'static,
    response: Response,
    request: FileRequest,
) -> Response {
    let open = open.clone();
    tokio::task::spawn_blocking(move || {
        let Ok((file, metadata)) = source() else {
            return internal_error();
        };
        file_response(
            open,
            OpenedFile::Owned(file),
            metadata,
            response,
            request,
            None,
        )
    })
    .await
    .unwrap_or_else(|_| internal_error())
}

/// Select and start a file response; runs on the blocking pool. `exact` is
/// as for [`not_modified`].
fn file_response(
    open: Arc<OpenFiles>,
    file: OpenedFile,
    metadata: std::fs::Metadata,
    response: Response,
    request: FileRequest,
    exact: Option<bool>,
) -> Response {
    // What the application sent, kept in case a 304 is to be selected again
    // (see `StaticDir::respond`).
    let original = (exact.is_none() && request.headers.contains_key(header::IF_NONE_MATCH))
        .then(|| (response.status(), response.headers().clone()));
    let (mut response, selected) = select_response_file(
        &metadata,
        response,
        &request.headers,
        &request.method,
        exact,
    );
    if let Some((start, length)) = selected {
        let Some(shared) = file.share(&open, &metadata) else {
            return capacity_full();
        };
        FileBody::attach(&mut response, shared, start, length, request.chunks);
        response.extensions_mut().insert(crate::budget::Unreserved);
        return response;
    }
    let file = if request.wants_probe(&response, metadata.len()) {
        let Some(shared) = file.share(&open, &metadata) else {
            return capacity_full();
        };
        response.extensions_mut().insert(FileProbe {
            file: shared.clone(),
            length: metadata.len() as usize,
        });
        OpenedFile::Shared(shared)
    } else {
        file
    };
    if response.status() == StatusCode::NOT_MODIFIED
        && let Some((status, headers)) = original
        && let Some(representation) = response.extensions_mut().get_mut::<Representation>()
    {
        representation.reselect = Some(Reselect::new(move |weak| {
            let mut again = Response::new(Body::empty());
            *again.status_mut() = status;
            *again.headers_mut() = headers;
            file_response(open, file, metadata, again, request, Some(weak))
        }));
    }
    response
}

/// The same representation selection is used before native and ASGI headers.
/// A `304` or `206` it makes carries the [`Representation`] of the `200` it
/// stands for. `exact` is as for [`not_modified`].
fn select_response_file(
    metadata: &std::fs::Metadata,
    mut response: Response,
    request_headers: &HeaderMap,
    method: &Method,
    exact: Option<bool>,
) -> (Response, Option<(u64, u64)>) {
    let head = method == Method::HEAD;
    let retrieval = head || method == Method::GET;
    if matches!(response.status().as_u16(), 204 | 205 | 304) {
        let headers = response.headers_mut();
        headers.remove(header::CONTENT_TYPE);
        headers.remove(header::CONTENT_LENGTH);
        return (response, None);
    }
    let length = metadata.len();
    let file_modified = metadata.modified().ok();
    let response_headers = response.headers_mut();
    if !response_headers.contains_key(header::LAST_MODIFIED)
        && let Some(value) = file_modified
            .and_then(file_http_date)
            .and_then(|value| HeaderValue::from_str(&value).ok())
    {
        response_headers.insert(header::LAST_MODIFIED, value);
    }
    let modified = response_headers
        .get(header::LAST_MODIFIED)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| httpdate::parse_http_date(value).ok())
        .or(file_modified);
    let etag = match response_headers.get(header::ETAG).cloned() {
        Some(etag) => etag,
        None => {
            let etag = entity_tag(length, file_modified);
            response_headers.insert(header::ETAG, etag.clone());
            etag
        }
    };
    if response.status() == StatusCode::OK
        && (retrieval || request_headers.contains_key(header::IF_NONE_MATCH))
        && not_modified(request_headers, &etag, modified, exact)
    {
        let response_headers = response.headers_mut();
        let representation = Representation {
            content_type: response_headers.remove(header::CONTENT_TYPE),
            length,
            encoded: response_headers.remove(header::CONTENT_ENCODING).is_some(),
            reselect: None,
        };
        response_headers.remove(header::CONTENT_LENGTH);
        if !retrieval {
            *response.status_mut() = StatusCode::PRECONDITION_FAILED;
            return (response, None);
        }
        *response.status_mut() = StatusCode::NOT_MODIFIED;
        response.extensions_mut().insert(representation);
        return (response, None);
    }
    let has_encoding = response.headers().contains_key(header::CONTENT_ENCODING);
    if !has_encoding {
        response
            .headers_mut()
            .entry(header::ACCEPT_RANGES)
            .or_insert(HeaderValue::from_static("bytes"));
        if response.status() == StatusCode::OK && method == Method::GET {
            let range = request_headers
                .get(header::RANGE)
                .filter(|_| if_range_matches(request_headers, &etag, modified))
                .and_then(|value| value.to_str().ok());
            if let Some(range) = range {
                match parse_range(range, length) {
                    Range::Satisfiable(start, end) => {
                        let slice_len = end - start + 1;
                        let response_headers = response.headers_mut();
                        response_headers.remove(header::CONTENT_LENGTH);
                        response_headers.insert(
                            header::CONTENT_RANGE,
                            HeaderValue::from_str(&format!("bytes {start}-{end}/{length}"))
                                .unwrap(),
                        );
                        *response.status_mut() = StatusCode::PARTIAL_CONTENT;
                        let representation = Representation {
                            content_type: response.headers().get(header::CONTENT_TYPE).cloned(),
                            length,
                            encoded: false,
                            reselect: None,
                        };
                        response.extensions_mut().insert(representation);
                        return (response, Some((start, slice_len)));
                    }
                    Range::Unsatisfiable => {
                        let response_headers = response.headers_mut();
                        response_headers.remove(header::CONTENT_TYPE);
                        response_headers.remove(header::CONTENT_LENGTH);
                        response_headers.insert(
                            header::CONTENT_RANGE,
                            HeaderValue::from_str(&format!("bytes */{length}")).unwrap(),
                        );
                        *response.status_mut() = StatusCode::RANGE_NOT_SATISFIABLE;
                        return (response, None);
                    }
                    Range::Ignored => {}
                }
            }
        }
    }
    response.headers_mut().remove(header::CONTENT_LENGTH);
    if head {
        crate::set_head_length(response.headers_mut(), length as usize);
    }
    (response, (!head).then_some((0, length)))
}

/// The served root, held open on Unix so later opens resolve beneath it
/// without following symlinks. Windows has no `openat`, so there the root is
/// its canonical path and files are opened by path after the containment
/// check, as before.
#[cfg(unix)]
type RootHandle = File;
#[cfg(not(unix))]
type RootHandle = PathBuf;

#[cfg(not(unix))]
fn pinned_directory(path: &Path) -> std::io::Result<RootHandle> {
    Ok(path.to_path_buf())
}

#[cfg(not(unix))]
fn open_beneath(root: &RootHandle, relative: &Path) -> std::io::Result<(File, std::fs::Metadata)> {
    if !relative
        .components()
        .all(|component| matches!(component, Component::Normal(_)))
    {
        return Err(std::io::ErrorKind::InvalidInput.into());
    }
    let file = File::open(root.join(relative))?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    Ok((file, metadata))
}

#[cfg(unix)]
fn pinned_directory(path: &Path) -> std::io::Result<File> {
    use rustix::fs::{Mode, OFlags, open, openat};
    let flags =
        OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC | OFlags::NONBLOCK;
    let mut directory = File::from(open("/", flags, Mode::empty())?);
    for component in path.components() {
        match component {
            Component::RootDir => {}
            Component::Normal(name) => {
                directory = File::from(openat(&directory, name, flags, Mode::empty())?);
            }
            _ => return Err(std::io::ErrorKind::InvalidInput.into()),
        }
    }
    Ok(directory)
}

#[cfg(unix)]
fn open_beneath(root: &File, relative: &Path) -> std::io::Result<(File, std::fs::Metadata)> {
    use rustix::fs::{Mode, OFlags, openat};
    let mut components = relative.components().peekable();
    let mut current: Option<File> = None;
    while let Some(component) = components.next() {
        let Component::Normal(name) = component else {
            return Err(std::io::ErrorKind::InvalidInput.into());
        };
        let mut flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC | OFlags::NONBLOCK;
        if components.peek().is_some() {
            flags |= OFlags::DIRECTORY;
        }
        current = Some(File::from(openat(
            current.as_ref().unwrap_or(root),
            name,
            flags,
            Mode::empty(),
        )?));
    }
    let file = current.ok_or(std::io::ErrorKind::InvalidInput)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    Ok((file, metadata))
}

fn file_http_date(time: SystemTime) -> Option<String> {
    (time.duration_since(UNIX_EPOCH).ok()?.as_secs() < 253_402_300_800)
        .then(|| httpdate::fmt_http_date(time))
}

fn entity_tag(length: u64, modified: Option<SystemTime>) -> HeaderValue {
    let stamp = modified.map_or(0, |time| match time.duration_since(UNIX_EPOCH) {
        Ok(elapsed) => elapsed.as_nanos() as i128,
        Err(early) => -(early.duration().as_nanos() as i128),
    });
    let sign = if stamp < 0 { "-" } else { "" };
    HeaderValue::from_str(&format!("\"{length:x}-{sign}{:x}\"", stamp.unsigned_abs())).unwrap()
}

/// Compare each If-None-Match field, including lists of entity tags.
/// A comma inside an opaque tag is data. Backslashes do not escape quotes
/// in entity tags (RFC 9110 section 8.8.3).
pub(crate) fn lists_tag<'a>(
    fields: impl IntoIterator<Item = &'a HeaderValue>,
    etag: &HeaderValue,
    exact: Option<bool>,
) -> bool {
    let tag = etag.as_bytes();
    let opaque = tag.strip_prefix(b"W/").unwrap_or(tag);
    let expected_weak = exact.map(|weak| weak || opaque.len() != tag.len());
    fields.into_iter().any(|field| {
        let mut quoted = false;
        field
            .as_bytes()
            .split(|byte| {
                if *byte == b'"' {
                    quoted = !quoted;
                }
                !quoted && *byte == b','
            })
            .any(|candidate| {
                let candidate = candidate.trim_ascii();
                let weak = candidate.strip_prefix(b"W/");
                candidate == b"*"
                    || (expected_weak.is_none_or(|expected| expected == weak.is_some())
                        && weak.unwrap_or(candidate) == opaque)
            })
    })
}

fn whole_seconds(time: SystemTime) -> u64 {
    time.duration_since(UNIX_EPOCH)
        .map_or(0, |duration| duration.as_secs())
}

/// `exact` is `None` to compare `If-None-Match` weakly, as RFC 9110 has it;
/// with compression, which serves one file as more than one representation,
/// the file is selected again with `Some(weak)` to match only the tag the
/// client is sent: `etag`, or its weak form when `weak`.
fn not_modified(
    headers: &HeaderMap,
    etag: &HeaderValue,
    modified: Option<SystemTime>,
    exact: Option<bool>,
) -> bool {
    if headers.contains_key(header::IF_NONE_MATCH) {
        // If-None-Match takes precedence over If-Modified-Since.
        return lists_tag(headers.get_all(header::IF_NONE_MATCH), etag, exact);
    }
    let (Some(since), Some(modified)) = (
        headers
            .get(header::IF_MODIFIED_SINCE)
            .and_then(|value| value.to_str().ok())
            .and_then(|value| httpdate::parse_http_date(value).ok()),
        modified,
    ) else {
        return false;
    };
    whole_seconds(modified) <= whole_seconds(since)
}

fn if_range_matches(headers: &HeaderMap, etag: &HeaderValue, modified: Option<SystemTime>) -> bool {
    let Some(value) = headers.get(header::IF_RANGE) else {
        return true;
    };
    let bytes = value.as_bytes();
    if bytes.starts_with(b"\"") {
        // A strong comparison: a weak tag never matches.
        return bytes == etag.as_bytes();
    }
    match (
        value
            .to_str()
            .ok()
            .and_then(|v| httpdate::parse_http_date(v).ok()),
        modified,
    ) {
        (Some(date), Some(modified)) => whole_seconds(modified) == whole_seconds(date),
        _ => false,
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Range {
    Satisfiable(u64, u64),
    Unsatisfiable,
    /// Malformed or multi-range requests get the whole file, as RFC 9110 allows.
    Ignored,
}

fn parse_range(value: &str, length: u64) -> Range {
    let Some(spec) = value.trim().strip_prefix("bytes=") else {
        return Range::Ignored;
    };
    if spec.contains(',') {
        return Range::Ignored;
    }
    let Some((start, end)) = spec.trim().split_once('-') else {
        return Range::Ignored;
    };
    let (start, end) = (start.trim(), end.trim());
    let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    if start.is_empty() {
        // A suffix range: the last N bytes.
        if !digits(end) {
            return Range::Ignored;
        }
        let Ok(suffix) = end.parse::<u64>() else {
            return Range::Ignored;
        };
        if suffix == 0 || length == 0 {
            return Range::Unsatisfiable;
        }
        return Range::Satisfiable(length.saturating_sub(suffix), length - 1);
    }
    if !digits(start) || !(end.is_empty() || digits(end)) {
        return Range::Ignored;
    }
    let Ok(start) = start.parse::<u64>() else {
        return Range::Unsatisfiable;
    };
    if start >= length {
        return Range::Unsatisfiable;
    }
    let end = if end.is_empty() {
        length - 1
    } else {
        match end.parse::<u64>() {
            Ok(end) if end >= start => end.min(length - 1),
            Ok(_) => return Range::Ignored,
            Err(_) => length - 1,
        }
    };
    Range::Satisfiable(start, end)
}

/// Whether `Accept-Encoding` allows a coding with a nonzero quality.
fn accepts(headers: &HeaderMap, coding: &str) -> bool {
    let mut explicit = None;
    let mut any = None;
    for value in headers.get_all(header::ACCEPT_ENCODING) {
        let Ok(value) = value.to_str() else { continue };
        for item in value.split(',') {
            let mut parts = item.split(';');
            let name = parts.next().unwrap_or("").trim();
            let quality = parts
                .filter_map(|parameter| {
                    let parameter = parameter.trim();
                    parameter
                        .strip_prefix("q=")
                        .or_else(|| parameter.strip_prefix("Q="))
                })
                .next_back()
                .map_or(1.0, |raw| raw.trim().parse::<f32>().unwrap_or(0.0));
            if name.eq_ignore_ascii_case(coding) {
                explicit = Some(quality);
            } else if name == "*" {
                any = Some(quality);
            }
        }
    }
    explicit.or(any).is_some_and(|quality| quality > 0.0)
}

/// Media types by extension; a small table instead of a MIME database crate.
fn content_type(path: &Path) -> HeaderValue {
    let extension = path
        .extension()
        .and_then(|value| value.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    HeaderValue::from_static(match extension.as_str() {
        "html" | "htm" => "text/html; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "js" | "mjs" => "text/javascript; charset=utf-8",
        "json" | "map" => "application/json",
        "webmanifest" => "application/manifest+json",
        "txt" => "text/plain; charset=utf-8",
        "md" => "text/markdown; charset=utf-8",
        "csv" => "text/csv; charset=utf-8",
        "xml" => "application/xml",
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "avif" => "image/avif",
        "ico" => "image/x-icon",
        "woff" => "font/woff",
        "woff2" => "font/woff2",
        "ttf" => "font/ttf",
        "otf" => "font/otf",
        "wasm" => "application/wasm",
        "pdf" => "application/pdf",
        "zip" => "application/zip",
        "gz" => "application/gzip",
        "mp4" => "video/mp4",
        "webm" => "video/webm",
        "mp3" => "audio/mpeg",
        "ogg" => "audio/ogg",
        "wav" => "audio/wav",
        _ => "application/octet-stream",
    })
}

/// A file body read in fixed-size chunks by position from a shared
/// descriptor, with an exact length.
struct FileBody {
    file: Arc<SharedFile>,
    /// The next byte to read.
    offset: u64,
    /// Bytes not yet sent, `ready` included.
    remaining: u64,
    ready: Option<FirstChunk>,
    reading: Option<tokio::task::JoinHandle<std::io::Result<Bytes>>>,
    http2: Option<Http2File>,
}

struct Http2File {
    chunks: FileChunks,
    wait: FileChunkWait,
    whole: WholeFile,
}

enum ReadPermit {
    Chunk { _slot: FileChunk },
    Whole { _permit: Arc<BytePermit> },
}

impl Http2File {
    fn poll_permit(&mut self, cx: &mut Context<'_>) -> Poll<ReadPermit> {
        if let Some(permit) = self.whole.permit() {
            return Poll::Ready(ReadPermit::Whole {
                _permit: permit.clone(),
            });
        }
        self.chunks
            .poll_take(&mut self.wait, cx)
            .map(|slot| ReadPermit::Chunk { _slot: slot })
    }
}

impl FileBody {
    fn attach(
        response: &mut Response,
        file: Arc<SharedFile>,
        start: u64,
        length: u64,
        chunks: Option<FileChunks>,
    ) {
        let http2 = chunks.map(|chunks| {
            let whole = WholeFile::default();
            response.extensions_mut().insert(whole.clone());
            Http2File {
                chunks,
                wait: None,
                whole,
            }
        });
        *response.body_mut() = Body::new(Self::start(file, start, length, http2));
    }

    /// Called on the blocking thread that opened the file, which reads the
    /// first chunk too, so a small file is sent without another trip to the
    /// blocking pool. If no place is available, the first poll reads it.
    fn start(file: Arc<SharedFile>, start: u64, length: u64, http2: Option<Http2File>) -> Self {
        let want = chunk_len(length);
        let ready = if want == 0 {
            None
        } else if let Some(http2) = &http2 {
            http2.chunks.try_take().map(|slot| FirstChunk {
                bytes: ByteBudget::own_reserved(
                    read_chunk(&file.file, start, want).unwrap_or_default(),
                    slot,
                ),
                table: None,
            })
        } else if file.table.hold_first_chunk() {
            Some(FirstChunk {
                bytes: read_chunk(&file.file, start, want).unwrap_or_default(),
                table: Some(file.table.clone()),
            })
        } else {
            None
        };
        let ready = ready.filter(|first| !first.bytes.is_empty());
        let offset = start + ready.as_ref().map_or(0, |first| first.bytes.len() as u64);
        Self {
            file,
            offset,
            remaining: length,
            ready,
            reading: None,
            http2,
        }
    }

    fn poll_read(&mut self, cx: &mut Context<'_>) -> Poll<std::io::Result<Bytes>> {
        if self.reading.is_none() {
            let permit = match &mut self.http2 {
                Some(http2) => Some(ready!(http2.poll_permit(cx))),
                None => None,
            };
            let (file, offset, want) = (self.file.clone(), self.offset, chunk_len(self.remaining));
            self.reading = Some(tokio::task::spawn_blocking(move || {
                let data = read_chunk(&file.file, offset, want)?;
                Ok(match permit {
                    Some(permit) => ByteBudget::own_reserved(data, permit),
                    None => data,
                })
            }));
        }
        let result = ready!(Pin::new(self.reading.as_mut().unwrap()).poll(cx));
        self.reading = None;
        Poll::Ready(
            result
                .map_err(std::io::Error::other)
                .and_then(|value| value),
        )
    }
}

impl http_body::Body for FileBody {
    type Data = Bytes;
    type Error = std::io::Error;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        let this = &mut *self;
        if this.remaining == 0 {
            return Poll::Ready(None);
        }
        let chunk = match this.ready.take() {
            // HTTP/1 gives up the prefetch place here. HTTP/2 keeps a place
            // on the Bytes itself until the transport no longer owns it.
            Some(mut first) => std::mem::take(&mut first.bytes),
            None => match ready!(this.poll_read(cx)) {
                Ok(chunk) => {
                    this.offset += chunk.len() as u64;
                    chunk
                }
                Err(error) => return Poll::Ready(Some(Err(error))),
            },
        };
        if chunk.is_empty() {
            // The file shrank after its length was read; end with an error
            // rather than a short body that claims to be complete.
            return Poll::Ready(Some(Err(std::io::Error::new(
                std::io::ErrorKind::UnexpectedEof,
                "static file truncated while serving",
            ))));
        }
        this.remaining -= chunk.len() as u64;
        Poll::Ready(Some(Ok(Frame::data(chunk))))
    }

    fn is_end_stream(&self) -> bool {
        self.remaining == 0
    }

    fn size_hint(&self) -> SizeHint {
        SizeHint::with_exact(self.remaining)
    }
}

/// A HEAD response's body: it reports the length a GET would send, and the
/// router replaces it with an empty body before anything is written.
struct Unsent(u64);

impl http_body::Body for Unsent {
    type Data = Bytes;
    type Error = std::io::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        _: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        Poll::Ready(
            (self.0 > 0).then(|| Err(std::io::Error::other("a HEAD response sends no body"))),
        )
    }

    fn is_end_stream(&self) -> bool {
        self.0 == 0
    }

    fn size_hint(&self) -> SizeHint {
        SizeHint::with_exact(self.0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use http_body_util::BodyExt;

    #[tokio::test]
    async fn whole_file_budget_allows_collecting_multiple_h2_chunks() {
        use std::time::Duration;
        use tokio::sync::Semaphore;

        let root = scratch("buffered-h2-file");
        let path = root.join("item");
        let data = vec![b'x'; 3 * CHUNK + 1];
        std::fs::write(&path, &data).unwrap();
        let (file, metadata) = open_regular(&path).unwrap();
        let shared = OpenFiles::new(1).share(file, &metadata).unwrap();
        let connection = Arc::new(Semaphore::new(1)).try_acquire_owned().unwrap();
        let chunks = FileChunks::new(Arc::new(Semaphore::new(0)), Arc::new(connection.into()));
        let budget = ByteBudget::new(data.len());
        let mut response = Response::new(Body::empty());
        FileBody::attach(&mut response, shared, 0, data.len() as u64, Some(chunks));
        let reservation = response
            .extensions_mut()
            .remove::<WholeFile>()
            .unwrap()
            .reserve(budget.acquire(data.len()).unwrap());
        let collected = tokio::time::timeout(Duration::from_secs(3), collect(response))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(collected, data);
        assert_eq!(budget.available(), 0);
        drop(reservation);
        assert_eq!(budget.available(), data.len());
        std::fs::remove_dir_all(root).unwrap();
    }

    fn scratch(name: &str) -> PathBuf {
        let unique = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root =
            std::env::temp_dir().join(format!("bessemer-{name}-{}-{unique}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        root
    }

    fn mount(root: &Path, open: &Arc<OpenFiles>) -> Arc<StaticDir> {
        let mut files = StaticDir::new(root.to_str().unwrap(), false, None, "").unwrap();
        files.open = open.clone();
        Arc::new(files)
    }

    async fn get(files: &Arc<StaticDir>, name: &str, headers: &HeaderMap) -> Response {
        let uri: Uri = format!("/{name}").parse().unwrap();
        files
            .serve(name, &uri, FileRequest::new(headers, &Method::GET, None))
            .await
    }

    async fn collect(response: Response) -> Result<Vec<u8>, axum::Error> {
        Ok(response.into_body().collect().await?.to_bytes().to_vec())
    }

    /// Descriptors this process holds on `path`.
    #[cfg(target_os = "linux")]
    fn descriptors(path: &Path) -> usize {
        std::fs::read_dir("/proc/self/fd")
            .unwrap()
            .filter_map(|entry| std::fs::read_link(entry.ok()?.path()).ok())
            .filter(|target| target == path)
            .count()
    }

    #[tokio::test]
    async fn bodies_share_one_descriptor_per_file_and_distinct_files_are_bounded() {
        let root = scratch("open-files");
        for name in ["a", "b", "c"] {
            std::fs::write(root.join(name), name.repeat(100_000)).unwrap();
        }
        let open = OpenFiles::new(2);
        let files = mount(&root, &open);
        let headers = HeaderMap::new();
        // A hundred bodies of one file, none sent yet, hold one descriptor.
        let mut held = Vec::new();
        for _ in 0..100 {
            let response = get(&files, "a", &headers).await;
            assert_eq!(response.status(), StatusCode::OK);
            held.push(response);
        }
        assert_eq!(open.open(), 1);
        #[cfg(target_os = "linux")]
        assert_eq!(descriptors(&root.canonicalize().unwrap().join("a")), 1);
        // A second file takes the second entry. A third is refused while
        // both are open, but more bodies of an open file are not.
        let second = get(&files, "b", &headers).await;
        assert_eq!(second.status(), StatusCode::OK);
        let refused = get(&files, "c", &headers).await;
        assert_eq!(refused.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(refused.headers()[header::RETRY_AFTER], "1");
        assert_eq!(get(&files, "b", &headers).await.status(), StatusCode::OK);
        // A missing file, HEAD, a conditional hit and an unsatisfiable range
        // open nothing, so they are answered while the table is full.
        assert_eq!(
            get(&files, "missing", &headers).await.status(),
            StatusCode::NOT_FOUND
        );
        let head = files
            .serve(
                "c",
                &"/c".parse().unwrap(),
                FileRequest::new(&headers, &Method::HEAD, None),
            )
            .await;
        assert_eq!(head.status(), StatusCode::OK);
        assert_eq!(
            http_body::Body::size_hint(head.body()).exact(),
            Some(100_000)
        );
        let mut conditional = HeaderMap::new();
        conditional.insert(header::IF_NONE_MATCH, head.headers()[header::ETAG].clone());
        assert_eq!(
            get(&files, "c", &conditional).await.status(),
            StatusCode::NOT_MODIFIED
        );
        let mut range = HeaderMap::new();
        range.insert(header::RANGE, HeaderValue::from_static("bytes=200000-"));
        assert_eq!(
            get(&files, "c", &range).await.status(),
            StatusCode::RANGE_NOT_SATISFIABLE
        );
        assert_eq!(open.open(), 2);
        // A body that was sent or abandoned gives its file back.
        drop(held);
        assert_eq!(open.open(), 1);
        let third = get(&files, "c", &headers).await;
        assert_eq!(third.status(), StatusCode::OK);
        assert_eq!(collect(third).await.unwrap(), b"c".repeat(100_000));
        range.insert(header::RANGE, HeaderValue::from_static("bytes=99990-"));
        let partial = get(&files, "b", &range).await;
        assert_eq!(partial.status(), StatusCode::PARTIAL_CONTENT);
        assert_eq!(collect(partial).await.unwrap(), b"b".repeat(10));
        drop(second);
        assert_eq!(open.open(), 0);
        #[cfg(target_os = "linux")]
        assert_eq!(descriptors(&root.canonicalize().unwrap().join("a")), 0);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn bodyless_file_responses_say_what_their_200_would_be() {
        use crate::compression::{Coding, Compression};
        let root = scratch("representation");
        let path = root.join("notes.txt");
        std::fs::write(&path, "notes ".repeat(1000)).unwrap();
        let open = OpenFiles::new(4);
        let files = mount(&root, &open);
        let compression = Compression::parse(&serde_json::json!({})).unwrap();
        let file_response = |headers: HeaderMap| {
            let path = path.clone();
            async move {
                let (file, metadata) = open_regular(&path).unwrap();
                let mut response = Response::new(Body::empty());
                response
                    .headers_mut()
                    .insert(header::CONTENT_TYPE, HeaderValue::from_static("text/plain"));
                serve_response_file(
                    file,
                    metadata,
                    response,
                    FileRequest::new(&headers, &Method::GET, None),
                )
                .await
            }
        };
        for from_route in [false, true] {
            let full = if from_route {
                file_response(HeaderMap::new()).await
            } else {
                get(&files, "notes.txt", &HeaderMap::new()).await
            };
            let strong = full.headers()[header::ETAG].clone();
            let conditional = |gzip: bool| {
                let mut headers = HeaderMap::new();
                headers.insert(header::IF_NONE_MATCH, strong.clone());
                if gzip {
                    headers.insert(header::ACCEPT_ENCODING, HeaderValue::from_static("gzip"));
                }
                headers
            };
            // An identity client holding the identity representation: a 304
            // with the 200's tag and Vary.
            let identity = if from_route {
                file_response(conditional(false)).await
            } else {
                get(&files, "notes.txt", &conditional(false)).await
            };
            assert_eq!(identity.status(), StatusCode::NOT_MODIFIED);
            let representation = identity.extensions().get::<Representation>().unwrap();
            assert_eq!(representation.length, 6000);
            assert!(!representation.encoded);
            assert!(representation.reselect.is_some());
            let budget = ByteBudget::new(1024 * 1024);
            let identity = compression
                .complete(None, Some(&strong), identity, &budget)
                .await;
            assert_eq!(identity.status(), StatusCode::NOT_MODIFIED);
            assert_eq!(identity.headers()[header::ETAG], strong);
            assert_eq!(identity.headers()[header::VARY], "Accept-Encoding");
            // A client that accepts gzip is sent the compressed variant, whose
            // tag it did not list: the file is selected again, in full.
            let held = if from_route {
                file_response(conditional(true)).await
            } else {
                get(&files, "notes.txt", &conditional(true)).await
            };
            assert_eq!(held.status(), StatusCode::NOT_MODIFIED);
            let again = compression
                .complete(Some(Coding::Gzip(6)), Some(&strong), held, &budget)
                .await;
            assert_eq!(again.status(), StatusCode::OK, "{from_route}");
            assert!(
                again
                    .extensions()
                    .get::<crate::budget::Unreserved>()
                    .is_some()
            );
            assert_eq!(collect(again).await.unwrap().len(), 6000);
        }
        // A range says what the whole file is, and is never selected again.
        let mut range = HeaderMap::new();
        range.insert(header::RANGE, HeaderValue::from_static("bytes=0-9"));
        let partial = get(&files, "notes.txt", &range).await;
        assert_eq!(partial.status(), StatusCode::PARTIAL_CONTENT);
        let representation = partial.extensions().get::<Representation>().unwrap();
        assert_eq!(representation.length, 6000);
        assert!(representation.reselect.is_none());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn replaced_and_resized_files_keep_each_response_consistent() {
        let root = scratch("resized");
        let path = root.join("item");
        let old = vec![b'o'; 150_000];
        std::fs::write(&path, &old).unwrap();
        let open = OpenFiles::new(4);
        let files = mount(&root, &open);
        let headers = HeaderMap::new();

        // A file replaced while being sent: the response under way finishes
        // with the file its headers describe, and a new one gets the new file.
        let first = get(&files, "item", &headers).await;
        std::fs::write(root.join("item.new"), b"new").unwrap();
        std::fs::rename(root.join("item.new"), &path).unwrap();
        let second = get(&files, "item", &headers).await;
        assert_eq!(open.open(), 2);
        assert_eq!(collect(first).await.unwrap(), old);
        assert_eq!(collect(second).await.unwrap(), b"new");
        assert_eq!(open.open(), 0);

        // Truncated in place while being sent: the body ends with an error
        // rather than short.
        std::fs::write(&path, vec![b'x'; 200_000]).unwrap();
        let shrinking = get(&files, "item", &headers).await;
        File::options()
            .write(true)
            .open(&path)
            .unwrap()
            .set_len(10)
            .unwrap();
        assert!(collect(shrinking).await.is_err());

        // Grown in place: the body sends the length its headers announced.
        std::fs::write(&path, vec![b'g'; 100]).unwrap();
        let growing = get(&files, "item", &headers).await;
        {
            use std::io::Write;
            let mut appending = File::options().append(true).open(&path).unwrap();
            appending.write_all(&[b'h'; 1000]).unwrap();
        }
        assert_eq!(collect(growing).await.unwrap(), vec![b'g'; 100]);
        assert_eq!(open.open(), 0);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn file_responses_share_the_table_and_refuse_what_is_not_a_file() {
        let root = scratch("file-response");
        for name in ["a", "b", "c"] {
            std::fs::write(root.join(name), name.repeat(100_000)).unwrap();
        }
        let open = OpenFiles::new(2);
        let headers = HeaderMap::new();
        let respond = |name: &str, head: bool| {
            let path = root.join(name);
            respond_with_file(
                &open,
                move || open_regular(&path),
                Response::new(Body::empty()),
                FileRequest::new(
                    &headers,
                    if head { &Method::HEAD } else { &Method::GET },
                    None,
                ),
            )
        };
        let mut held = Vec::new();
        for _ in 0..100 {
            let response = respond("a", false).await;
            assert_eq!(response.status(), StatusCode::OK);
            held.push(response);
        }
        assert_eq!(open.open(), 1);
        // A hundred bodies nobody has asked for share one descriptor, and
        // only as many as the table allows hold a chunk read in advance.
        assert_eq!(open.first_chunks(), 2);
        // One of the others reads its first chunk when asked, and sends the
        // same bytes.
        let unread = held.pop().unwrap();
        assert_eq!(collect(unread).await.unwrap(), b"a".repeat(100_000));
        assert_eq!(open.first_chunks(), 2);
        // One that held a chunk gives its place up as the chunk is taken.
        let first = held.remove(0);
        assert_eq!(collect(first).await.unwrap(), b"a".repeat(100_000));
        assert_eq!(open.first_chunks(), 1);
        #[cfg(target_os = "linux")]
        assert_eq!(descriptors(&root.canonicalize().unwrap().join("a")), 1);
        let second = respond("b", false).await;
        assert_eq!(second.status(), StatusCode::OK);
        assert_eq!(
            respond("c", false).await.status(),
            StatusCode::SERVICE_UNAVAILABLE
        );
        let head = respond("c", true).await;
        assert_eq!(head.status(), StatusCode::OK);
        assert_eq!(head.headers()[header::CONTENT_LENGTH], "100000");
        drop(held);
        assert_eq!(collect(second).await.unwrap(), b"b".repeat(100_000));
        assert_eq!(open.open(), 0);
        assert_eq!(open.first_chunks(), 0);

        // A path that became a FIFO is refused at once, not waited on.
        let created = std::process::Command::new("mkfifo")
            .arg(root.join("pipe"))
            .status()
            .unwrap();
        assert!(created.success());
        let refused =
            tokio::time::timeout(std::time::Duration::from_secs(5), respond("pipe", false))
                .await
                .expect("opening a FIFO must not wait for a writer");
        assert_eq!(refused.status(), StatusCode::INTERNAL_SERVER_ERROR);
        assert_eq!(
            respond("missing", false).await.status(),
            StatusCode::INTERNAL_SERVER_ERROR
        );
        assert_eq!(open.open(), 0);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn directory_redirects_never_leave_this_host() {
        // `//host` and `/\host` are protocol-relative to a browser.
        for path in ["//evil.example/%ff", "//evil.example", "/\\evil.example/x"] {
            let Ok(uri) = path.parse::<Uri>() else {
                continue;
            };
            let response = redirect_to_directory(&uri, "");
            assert_eq!(response.status(), StatusCode::NOT_FOUND, "{path}");
            assert!(response.headers().get(header::LOCATION).is_none(), "{path}");
        }
        let response = redirect_to_directory(&"/site?x=1".parse().unwrap(), "");
        assert_eq!(response.status(), StatusCode::TEMPORARY_REDIRECT);
        assert_eq!(response.headers()[header::LOCATION], "/site/?x=1");
        assert!(protocol_relative("//x"));
        assert!(protocol_relative("/\\x"));
        assert!(!protocol_relative("/x//y"));
        assert!(!protocol_relative("/"));
        assert!(!protocol_relative(""));
    }

    #[tokio::test]
    async fn replaced_static_paths_cannot_escape_the_pinned_root() {
        use std::io::Read;
        use std::os::unix::fs::symlink;

        let unique = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let base =
            std::env::temp_dir().join(format!("bessemer-static-{}-{unique}", std::process::id()));
        let root = base.join("public");
        std::fs::create_dir_all(root.join("nested")).unwrap();
        let outside = base.join("secret");
        std::fs::write(&outside, b"secret").unwrap();
        std::fs::write(root.join("item"), b"public").unwrap();
        std::fs::write(root.join("item.br"), b"compressed").unwrap();
        std::fs::write(root.join("nested/item"), b"nested").unwrap();
        let files = Arc::new(StaticDir::new(root.to_str().unwrap(), false, None, "").unwrap());

        for name in ["item", "item.br"] {
            let path = root.join(name);
            let checked = files.canonical_contained(&path).unwrap();
            std::fs::remove_file(&path).unwrap();
            symlink(&outside, &path).unwrap();
            assert!(files.open_file(&checked).is_err(), "{name}");
        }

        let checked = files
            .canonical_contained(&root.join("nested/item"))
            .unwrap();
        std::fs::rename(root.join("nested"), root.join("moved")).unwrap();
        symlink(&base, root.join("nested")).unwrap();
        assert!(files.open_file(&checked).is_err());

        symlink(root.join("moved/item"), root.join("alias")).unwrap();
        let checked = files.canonical_contained(&root.join("alias")).unwrap();
        let (mut safe, metadata) = files.open_file(&checked).unwrap();
        assert_eq!(metadata.len(), 6);
        let mut data = Vec::new();
        safe.read_to_end(&mut data).unwrap();
        assert_eq!(data, b"nested");

        std::fs::write(root.join("fresh"), b"a").unwrap();
        let checked = files.canonical_contained(&root.join("fresh")).unwrap();
        std::fs::write(root.join("fresh"), b"replacement").unwrap();
        let (_, metadata) = files.open_file(&checked).unwrap();
        assert_eq!(metadata.len(), 11);

        std::fs::write(root.join("pipe"), b"before").unwrap();
        let checked = files.canonical_contained(&root.join("pipe")).unwrap();
        std::fs::remove_file(root.join("pipe")).unwrap();
        let created = std::process::Command::new("mkfifo")
            .arg(root.join("pipe"))
            .status()
            .unwrap();
        assert!(created.success());
        let probe = files.clone();
        let attempted = tokio::time::timeout(
            std::time::Duration::from_millis(500),
            tokio::task::spawn_blocking(move || probe.open_file(&checked).is_err()),
        )
        .await;
        assert!(attempted.is_ok_and(|refused| refused.unwrap()));
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn paths_stay_plain_and_visible() {
        assert_eq!(clean("css/site.css"), Some(PathBuf::from("css/site.css")));
        assert_eq!(clean("./a/./b"), Some(PathBuf::from("a/b")));
        for bad in [
            "../secret",
            "a/../../b",
            "/etc/passwd",
            ".env",
            "a/.git/config",
            "a\\b",
            "a\0b",
        ] {
            assert_eq!(clean(bad), None, "{bad}");
        }
    }

    #[test]
    fn ranges_follow_rfc_9110() {
        assert_eq!(parse_range("bytes=0-9", 100), Range::Satisfiable(0, 9));
        assert_eq!(parse_range("bytes=90-", 100), Range::Satisfiable(90, 99));
        assert_eq!(parse_range("bytes=-10", 100), Range::Satisfiable(90, 99));
        assert_eq!(parse_range("bytes=-500", 100), Range::Satisfiable(0, 99));
        assert_eq!(parse_range("bytes=50-500", 100), Range::Satisfiable(50, 99));
        assert_eq!(parse_range("bytes=100-", 100), Range::Unsatisfiable);
        assert_eq!(parse_range("bytes=-0", 100), Range::Unsatisfiable);
        assert_eq!(parse_range("bytes=0-1,5-6", 100), Range::Ignored);
        assert_eq!(parse_range("items=0-1", 100), Range::Ignored);
        assert_eq!(parse_range("bytes=5-1", 100), Range::Ignored);
        assert_eq!(parse_range("bytes=a-b", 100), Range::Ignored);
    }

    #[test]
    fn encodings_need_a_nonzero_quality() {
        let mut headers = HeaderMap::new();
        headers.insert(
            header::ACCEPT_ENCODING,
            HeaderValue::from_static("gzip;q=0, br"),
        );
        assert!(accepts(&headers, "br"));
        assert!(!accepts(&headers, "gzip"));
        headers.insert(header::ACCEPT_ENCODING, HeaderValue::from_static("*"));
        assert!(accepts(&headers, "gzip"));
        assert!(!accepts(&HeaderMap::new(), "gzip"));
    }

    #[test]
    fn if_none_match_lists_the_tag_in_the_form_sent() {
        let strong = HeaderValue::from_static("\"v1\"");
        let weak = HeaderValue::from_static("W/\"v1\"");
        let matches =
            |value, tag, encoded| lists_tag([&HeaderValue::from_static(value)], tag, Some(encoded));
        assert!(matches("\"v1\"", &strong, false));
        assert!(!matches("W/\"v1\"", &strong, false));
        assert!(matches(" W/\"v1\" ", &strong, true));
        assert!(!matches("\"v1\"", &strong, true));
        // A tag that is weak already is sent as it is.
        assert!(matches("W/\"v1\"", &weak, false));
        assert!(!matches("\"v1\"", &weak, false));
        assert!(matches("\"a\", *", &strong, true));
        assert!(!matches("\"v10\"", &strong, false));
    }

    #[test]
    fn if_none_match_respects_quoted_commas_across_fields() {
        let mut headers = HeaderMap::new();
        headers.append(header::IF_NONE_MATCH, HeaderValue::from_static("\"a,*,b\""));
        let etag = HeaderValue::from_static("\"status,1\"");
        assert!(!not_modified(&headers, &etag, None, None));
        headers.append(
            header::IF_NONE_MATCH,
            HeaderValue::from_static("\"v1\", W/\"status,1\""),
        );
        assert!(not_modified(&headers, &etag, None, None));
        assert!(not_modified(&headers, &etag, None, Some(true)));
        assert!(!not_modified(&headers, &etag, None, Some(false)));
    }

    #[test]
    fn validators_compare_weakly_for_not_modified() {
        let etag = HeaderValue::from_static("\"10-20\"");
        let mut headers = HeaderMap::new();
        headers.insert(
            header::IF_NONE_MATCH,
            HeaderValue::from_static("\"x\", W/\"10-20\""),
        );
        assert!(not_modified(&headers, &etag, None, None));
        // Selected again for the tag the client is sent, only that form matches.
        assert!(not_modified(&headers, &etag, None, Some(true)));
        assert!(!not_modified(&headers, &etag, None, Some(false)));
        headers.insert(header::IF_NONE_MATCH, HeaderValue::from_static("\"10-20\""));
        assert!(not_modified(&headers, &etag, None, Some(false)));
        assert!(!not_modified(&headers, &etag, None, Some(true)));
        headers.insert(header::IF_NONE_MATCH, HeaderValue::from_static("*"));
        assert!(not_modified(&headers, &etag, None, Some(true)));
        headers.insert(header::IF_NONE_MATCH, HeaderValue::from_static("\"x\""));
        assert!(!not_modified(&headers, &etag, None, None));
        headers.insert(header::IF_RANGE, HeaderValue::from_static("W/\"10-20\""));
        assert!(!if_range_matches(&headers, &etag, None));
    }
}
