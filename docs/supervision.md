# Process supervision

Use the CLI for deployments that need worker recovery and a hard shutdown
deadline. `App.run()` serves in the calling process by default; with
`App.run(workers=...)` it starts this same supervisor (see
[from a script](#from-a-script) below).

```sh
bessemer run service:app \
  --host 0.0.0.0 --port 8000 \
  --workers 2 \
  --startup-timeout 30 --worker-timeout 30 --graceful-timeout 20
```

Linux with Python 3.12 is the qualified process-supervision target. Other
POSIX platforms do not have the Linux parent-death and descendant-cleanup
guarantees described below.

On Windows the supervisor runs the same way, with three differences:

- Workers inherit the listening socket and their control pipe through an
  explicit handle list, and all accept from the one socket.
- A graceful stop (the supervisor's SIGTERM elsewhere) closes the worker's
  standard input, which is its control pipe from the supervisor. The worker
  drains when it reads end of file, as it does on SIGTERM. This needs no
  console, so it works the same under a Windows service or `pythonw`. Stop the
  supervisor itself with Ctrl+C or `CTRL_BREAK`.
- Each worker runs in its own job object. A hard kill terminates the job,
  descendants included, and the job is closed when the worker exits or the
  supervisor dies, which ends anything left in it. A worker waits to start
  until it is in its job, so nothing it creates can escape. That gives Windows
  the descendant cleanup and parent-death behaviour Linux has.

`--max-rss` and SIGHUP rolling reloads remain Linux and POSIX only.

## From a script

`app.run(workers=N)` runs the supervisor from Python, for a script started with
`python service.py`:

```python
from bessemer import App

app = App()

if __name__ == "__main__":
    app.run(host="0.0.0.0", workers=0)  # one worker per usable CPU
```

`workers` is 1 by default, which serves from the calling process with no
supervisor, as before. 0 selects one worker per usable CPU, like
`bessemer run`, and 2 to 256 start that many. The default stays at one so a
development script keeps one process, a debugger attached to it sees the
requests, and objects created before `app.run()` are the ones handlers use.

Each worker is a fresh interpreter, so it imports the application again by
module and variable name rather than receiving the object. That means:

- The application must be a module-level variable. One built inside a function
  is refused with an error naming the fix.
- The `app.run()` call must sit under `if __name__ == "__main__":`. Each
  worker imports your script; an unguarded call there fails with an error
  that says so, instead of starting servers recursively.
- Anything the script does at import time runs again in each worker, and
  state set up in the parent after import is not seen by them. Do per-worker
  setup in the lifespan.
- Workers put the script's directory first on their import path, so it works
  from any working directory, even one holding a module of the same name. A
  package of the same name beside the script would be imported in its place,
  so that case is refused with an error asking you to rename the script. `python -m package.module` is imported by its module
  name.

The other `App.run()` settings (limits, TLS, `loops`, `event_loop`,
`io_backend` and the rest) are passed to every worker, and are checked before
the first worker starts. The supervisor's own recovery settings, such as
`worker_timeout` and `max_rss`, keep their defaults here; use `bessemer run`
or `[tool.bessemer]` with the CLI when you need to change them. `app.run()`
does not read `BESSEMER_*` variables or `pyproject.toml`; its arguments are
the whole configuration. It returns after `SIGINT` or `SIGTERM` stops the
workers, and raises `RuntimeError` if the supervisor gives up on a worker.

## Worker startup and recovery

The supervisor binds one TCP listener before importing the application. Each
worker starts a fresh Python interpreter and inherits that listener. Application
imports, route compilation, lifespan startup, and Python threads run in workers.
The supervisor does not import the user application.

A worker becomes ready after lifespan startup and native listener initialization.
An event-loop heartbeat follows every half second. The startup deadline bounds
workers that never become ready; the heartbeat deadline detects a blocked Python
event loop. A failed or closed control channel also triggers recovery, even when
heartbeat monitoring is disabled.

On Linux, ready workers share their active connection counts. After accepting
a connection, a worker with more open connections than a peer can defer its
next accept for one millisecond to give that peer a turn. Each worker starts
with four turns per burst and earns more as the least-loaded peer's pool
grows, up to 32 turns. Larger pools allow a small difference in connection
counts before a worker yields. The allowance resets after 25 ms without an
admission. The same listener carries the backlog across reloads, with each
replacement counted separately from its draining predecessor. An established
connection continues on the worker that accepted it.

Unexpected exits, lost control channels, and stalled heartbeats share a per-slot
restart budget and bounded exponential backoff. A worker must demonstrate 30
seconds of healthy heartbeat before its prior failure count can reset. Readiness
alone does not reset it. Exhausting the budget makes the supervisor exit with
status 1, so the deployment's service manager can apply its restart policy.
Application import, type, and validation errors reported as configuration failures
(exit status 78) are not retried when the worker never became ready: the same
application would fail the same way. The same status from a worker that had
been serving comes from an error raised while it shut down, for example in a
lifespan's teardown. That is one failed worker, counted against the budget like
any other exit, and its replacement starts as usual.

A replacement that cannot be created at all (the process, memory or descriptor
limit was reached) also counts against its slot's budget and is retried with the
same backoff; the workers already serving are left alone. A worker command that
does not exist or cannot be executed is not retried.

The parent retains its listener across crashes and recycling. Connections queued
in the kernel can wait while a replacement starts. Recovery does not guarantee
that a request already executing in a failed worker succeeds; clients need an
appropriate retry policy for their operations.

On shutdown the parent closes its listener before it starts the drain, and each
worker closes its own when it stops accepting. New connections are then refused
at once, which a load balancer can retry elsewhere, instead of waiting in a
backlog nobody reads until the drain ends. Requests already in flight finish
within `graceful_timeout` as before.

A worker that runs out of file descriptors keeps serving the connections it has
and retries `accept` with a growing pause (10 ms up to 640 ms), logging once per
episode; it does not exit. Each connection, open static file and upload spool
uses a descriptor, so keep `max_connections` comfortably below the process's
descriptor limit (`ulimit -n`): the default of 1024 connections needs a limit
above the common soft default of 1024.

## Reloading and recycling

Send `SIGHUP` to the supervisor PID to reload application code. It replaces workers
one slot at a time, waits for each replacement to become ready, then drains the
old worker. Reload requests arriving during an existing cycle are coalesced into
one further cycle that starts when the current one ends, so workers replaced
early in the cycle also pick up what changed since. A
replacement that fails validation or exhausts its restart budget leaves a healthy
old worker running and applies a cooldown. Configuration changes require a new
supervisor process; `SIGHUP` reloads application code using the existing settings.

Lifetime and RSS recycling also start a replacement before draining the old
worker. There are at most two tracked workers per configured slot: an active
worker plus its starting replacement or draining predecessor. Repeated reloads
or a very short lifetime do not accumulate draining processes.

`--max-requests` counts produced responses per worker, including native health
and error responses. The counter advances before a slow client has necessarily
received the response body. On reaching the threshold, the native listener
announces drain before waiting for its connections. The supervisor starts a
replacement and arms a deadline from the first drain notification. Native
connection draining and Python cleanup share this parent deadline; a healthy
heartbeat or `--worker-timeout 0` does not extend it. Repeated drain notifications
also do not extend it. A worker that cannot exit, including one blocked in Python
executor shutdown, is killed at the deadline. Normal recycling does not consume
the unexpected-failure budget. A single-worker service can have a brief serving
gap while a request-count replacement starts.

Resource settings such as `--max-in-flight` and `--max-connections` apply to each
worker. The default `--max-in-flight auto` admits healthy suspended work up to
a 4,096-request safety ceiling and sheds new work on measured Python loop
congestion. An explicit integer retains a fixed cap. See
[admission controls](production-controls.md#adaptive-request-admission).
Budget memory for replacement overlap. RSS recycling samples the worker
process through Linux `/proc`; it is not a hard memory limit and does not include
application child processes. Use a container or service-manager memory limit for
a hard cap.

## Request deadlines and stuck work

A request timeout can return `504` and request cancellation. It does not forcibly
terminate Python code, interrupt a running Python thread, or guarantee that an
async handler or finalizer finishes cancellation. Admission remains held until
the actual work and cleanup finish. Configure timeouts on database/network
clients and keep application cleanup bounded and cooperative.

An async finalizer can keep yielding forever while the event loop and heartbeat
remain healthy. Running synchronous calls can also occupy every executor thread
indefinitely. If such work holds every admission slot, Python routes can return
`503` indefinitely while native health routes still return `200`. The heartbeat
watchdog detects event-loop stalls, not exhausted request capacity. The default
request-count, lifetime, and RSS recycling settings are all disabled (`0`), so
they provide no automatic recovery from this case. Even positive request-count
recycling needs its response threshold to be reached.

A positive `--max-lifetime` starts parent-initiated replacement even when a
worker's heartbeat stays healthy. Once the replacement is ready, the old worker
gets a hard drain deadline; failed replacements follow the rollback/restart
policy above. Manual `SIGHUP` or an external service restart provides the same
process boundary. Use
an application-level functional probe with an explicit restart policy when this
recovery is required; a native liveness probe or readiness failure alone does
not guarantee replacement. Isolate work that requires forced per-call
termination in an application-owned process with its own hard deadline.

On GIL builds, each native worker starts sync threads lazily up to eight. Linux
and macOS workers can grow to sixteen under sustained queue pressure when a
checked process CPU sample shows spare capacity. Set `--sync-workers` to
fix the thread ceiling; GIL-disabled defaults follow the process CPU share.
For framework-dispatched HTTP requests, queued and running work remains bounded
by `--max-in-flight`; queued cancellation does not release admission while its
executor item remains pending. This HTTP bound does not govern direct use of the internal `Worker`
class or tasks/threads created by application code.

## Shutdown and process ownership

`SIGTERM` starts shutdown; `SIGINT` does the same and returns status 130. The
supervisor signals every tracked worker process group, waits for the shared
graceful deadline, then sends `SIGKILL` to survivors. A second `SIGTERM` or
`SIGINT` shortens the current deadline immediately. Reaping has a further shared
one-second budget. Python handlers and lifespan cleanup that cannot finish by
the hard deadline are terminated.

On Linux, an exited worker's remaining process group is killed before its leader
is reaped. Keeping the leader's PID reserved until that step avoids signaling a
reused process-group identifier. Application subprocesses that remain in their
worker's group are covered by this cleanup. Applications must not take over the
supervisor's child reaping.

The supervisor waits for its tracked worker leaders; it is not a general init
for adopted application grandchildren. The supplied image runs pinned Tini as
PID 1 above Bessemer to reap those descendants. Custom containers that run apps
which spawn subprocesses need an equivalent init/subreaper. Process-group killing
terminates descendants, while init performs their final reaping; a stopped
container having no live processes alone does not prove this live-container
behavior. The container orphan regression verifies that a child disappears
completely after its worker crashes while init and the supervisor remain alive.

Linux workers also install a kernel parent-death signal before application import.
If the supervisor is killed, its workers receive `SIGKILL`, including a worker
whose Python event loop is blocked. This kernel setting covers workers themselves.
Detached application sessions and the complete descendant tree after abrupt
supervisor death require the deployment's container or cgroup lifecycle. For
systemd, use `KillMode=control-group`. Allow the deployment's termination window
to exceed the configured graceful timeout plus the one-second reap budget and a
scheduling margin.

## Configuration

Precedence is command line, then `BESSEMER_*` environment variables, then
`[tool.bessemer]` in the current directory's `pyproject.toml`, then defaults. Use
snake-case keys in TOML and uppercase names in the environment, for example
`max_requests` and `BESSEMER_MAX_REQUESTS`. Unknown TOML settings and invalid
values fail before the application is imported. An environment variable that
sets nothing but is a near miss of a setting (`BESSEMER_WORKER`,
`BESSEMER_TLSCERT`), or any unknown name starting `BESSEMER_TLS_`, also fails
before the application is imported, naming the setting it resembles. Other
`BESSEMER_*` names belong to the application and are ignored.

| CLI setting | Default | Meaning |
| --- | --- | --- |
| `--workers` | `0` | Automatic CPU quota/affinity count; explicit range 1–256. |
| `--startup-timeout` | `30` seconds | Deadline for each worker to become ready. |
| `--worker-timeout` | `30` seconds | Event-loop heartbeat deadline; `0` disables, positive values must be at least 1 second. |
| `--graceful-timeout` | `30` seconds | Shared hard shutdown deadline and individual drain deadline. |
| `--max-requests` | `0` | Handled requests before normal recycling; `0` disables. |
| `--max-lifetime` | `0` seconds | Worker age from process start before replacement; `0` disables. |
| `--max-rss` | `0` MiB | Sampled worker RSS recycling threshold on Linux; `0` disables. |
| `--restart-limit` | `5` | Retries per slot following repeated unexpected failures. |
| `--restart-backoff` | `0.1` seconds | Initial exponential restart delay. |
| `--tls-cert`, `--tls-key` | none | PEM certificate chain and private key for native TLS; both or neither. |
| `--tls-reload-interval` | `60` seconds | How often the TLS files are checked for changes; `0` disables reload. |
| `--tls-min` | `1.3` | Lowest TLS version accepted: `1.3` or `1.2`. |
| `--tls-client-ca` | none | PEM CA bundle for mutual TLS; needs `--tls-cert`. |
| `--tls-client-crl` | none | PEM revocation lists for `--tls-client-ca`; revoked clients, and clients whose issuer has no current CRL, are refused. Reloaded with the other TLS files. |
| `--tls-ocsp-response` | none | DER OCSP response for `--tls-cert`, stapled to every handshake; refresh the file and it is reloaded. |
| `--tls-client-auth` | `required` | With `--tls-client-ca`: `required` refuses clients without a certificate, `optional` verifies one only when presented. |
| `--http` | `auto` | `auto` serves HTTP/1.1 and HTTP/2; `1.1` serves HTTP/1.1 only. |
| `--websocket-compression` | `none` | `deflate` accepts `permessage-deflate` from WebSocket clients that offer it. |

Automatic worker count uses the tightest readable cgroup v1/v2 CPU quota and
process affinity, rounds a fractional quota up, and remains between 1 and 256.
Set an explicit worker count when deployment memory or workload behavior needs a
smaller pool.

The current Prometheus endpoint is process-local. An application configured with
`metrics_path` requires `--workers 1`; multi-worker startup is rejected until
aggregation is supported.

## Verification

[Supervisor tests](../tests/python/test_supervisor.py) exercise actual subprocess
crashes, readiness, restart limits, control-channel failure, bounded draining,
reloads, request-count recycling, heartbeat recovery, and hard shutdown through
the installed native CLI. Linux tests compile the small
[subreaper fixture](../tests/security/parent_death_harness.c) into a temporary
directory. The fixture proves parent-death signaling with a blocked worker loop,
checks the exact `SIGKILL` wait status, and reaps adopted descendants without
changing the main test process or leaving zombies.

See [production readiness](production-readiness.md) and
[qualification results](qualification-results.md) for the wider supported surface
and deployment qualification limits. These supervision checks do not establish
the project's formal performance gates.
