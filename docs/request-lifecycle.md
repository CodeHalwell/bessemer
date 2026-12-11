# HTTP request ownership

This note covers Python routes served by the installed native runtime.
Three events can occur at different times. Python finishes producing a body,
the transport flushes the response, and the worker releases request capacity.
A successful flush is the server's delivery signal. It cannot establish
whether the client application read the response.

## Admission and deadlines

[The dispatcher](../src/lib.rs) (`handle`) computes an absolute processing
deadline from receipt of the request head and the route or server timeout.
Header reads have their own timeout. The processing budget includes body
reads, dispatch and buffered post-processing such as
[compression](../src/compression.rs) via `ProcessingDeadline`. A late result
is discarded even if it was ready when the dispatcher resumed.

While waiting for body data, a request can yield its admission slot and must
regain one before dispatch. [Body buffering](../src/budget.rs) and
[upload spooling](../src/uploads.rs) account for retained data separately.
At dispatch, `Admission` groups the slot, input and spool permits, and loop
load. [`Pending`](../src/bridge.rs) owns it through Python execution.
A timeout can send a 504 and request cancellation through `CancelOnDrop`.
Dropping the armed guard signals a disconnect. Neither event releases the
admission still held by the worker.

## Python completion

In [worker.py](../python/bessemer/worker.py), `_execute_route` owns the
request's exit stack until it unwinds or transfers it. `_finish_exit`
preserves the exception, including a falsey one, and protects cleanup from
cancellation. Async exits use the acquiring task's context, including when
middleware starts a child task. Sync generators reuse their own context
and run exits on a separate bounded executor. At the Rust boundary,
`Pending::settle_deferred` moves admission to the stream or delivery guard.
For a stream with deferred work, `StreamStart::take_admission` transfers it
to the guard so iterator completion cannot release it early.

| Outcome | Who finishes the work and releases admission |
| --- | --- |
| Buffered response, no queued tasks | Python unwinds dependencies before returning. A cleanup exception can change the response. `Settled::publish` drops any remaining admission before waking the writer. |
| Stream, no queued tasks | `_ResponseStream` runs exits at end of iteration. Dropping an unfinished Rust [`Stream`](../src/streaming.rs) schedules Python close and holds admission until close completes. A failure after headers can truncate the body. |
| Queued tasks | `_defer_tasks` transfers exits to `_AfterResponse`. The Rust delivery guard holds admission until the Python completion callback. Successful delivery starts tasks, then exits. Failure skips tasks and unwinds with cancellation. A task exception ends that task list and reaches cleanup. |
| Python file response | The guard retains admission through delivery even when there are no deferred Python callbacks. |

When middleware returns a replacement, `_close_unreturned` closes the
discarded iterator without treating replacement as a disconnect. Its
non-deferred dependencies exit normally. Deferred tasks wait for delivery
of the replacement. On cancellation the worker also closes any response
that can no longer reach the writer.

## Delivery and byte permits

Each writer takes the [`AfterResponse`](../src/deferred.rs) guard when
present. Clones share a single decision. The last unresolved drop defaults
to failed delivery, including early returns. HTTP status alone never decides
whether tasks run.

| Path | Delivery signal |
| --- | --- |
| [HTTP/1 direct JSON](../src/http1.rs) | `write_json` keeps the JSON byte permit through the write and flush, then calls `finish(true)`. |
| [HTTP/1 general](../src/http1.rs) | `write_response` uses the result of `write_parts`. Frame owners stay alive through each batch's write and flush. A framing, body or I/O error fails delivery. |
| [Hyper HTTP/1 fallback](../src/transport.rs) | For a declined upgrade, `serve_hyper` keeps the guard outside Hyper's response extensions. It closes after one ordinary response and uses the connection result. Successful protocol upgrades leave this path. |
| [Hyper HTTP/2](../src/transport.rs) | `StreamProgress` queues delivery only at body end with no abandoned chunk. `poll_delivery` requires a subsequent successful transport flush. Dropping unread data on reset or losing the pending flush fails delivery. |

Response byte permits follow the owning buffers independently of admission.
Hyper may release a buffer before the final flush. The [stream pump](../src/streaming.rs)
waits for channel and budget space before timing a pending Python pull with
the route timeout. [Temporary file staging](../src/streaming/storage.rs)
has its own limits and reserves memory again on reload. `SendDeadline`
bounds blocked writes using the longest configured timeout and the send
rate floor. An [HTTP/2 progress timeout](production-controls.md#http2-response-progress)
can close the whole connection.

Cancellation is cooperative. Stuck sync work or finalizers can retain
capacity until [worker replacement](supervision.md#request-deadlines-and-stuck-work).
Background tasks have no durability guarantee. For changes to these
boundaries, exercise [dependency cleanup](../tests/python/test_dependency_cleanup.py),
[HTTP/1 delivery](../tests/python/test_http1_delivery.py) and
[background delivery](../tests/python/test_background_delivery.py).
