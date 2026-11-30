"""Re-exec workers with a parent-owned listener and bounded shutdown.

The parent never imports the user application. Every worker starts a fresh
interpreter, and its process group receives a hard shutdown deadline even if
Python handler code cannot cooperate. Native workers signal readiness through
an inherited pipe after application startup and listener initialization.

On Windows the same supervisor runs with three substitutions: the listening
socket and the control pipe's write end are inherited through an explicit
handle list, a graceful stop is closing the worker's standard input pipe
(which needs no console, unlike CTRL_BREAK), and each worker runs in its own
job object, which is what a hard kill terminates (with its descendants) and
what ends the workers if the supervisor itself dies.
"""

from __future__ import annotations

import json
import logging
import os
import selectors
import signal
import socket
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ._cpu import cpu_budget
from .config import SERVER_DEFAULTS, native_loop_findable, resolve_event_loop

_LOG = logging.getLogger("bessemer.supervisor")
_WINDOWS = sys.platform == "win32"
# Windows has no SIGKILL; there a kill is TerminateJobObject (see _signal).
_SIGKILL = getattr(signal, "SIGKILL", 9)
# A worker's control pipe reaches EOF while the kernel is still tearing the
# process down, before its exit status can be observed. Wait this long for an
# exit before counting the EOF as a control-channel failure.
_CONTROL_EXIT_GRACE = 0.1
# Workers heartbeat every 0.5s. A ready replacement gets this long, measured
# from readiness rather than from start, to confirm its control channel.
_CONFIRMATION_TIMEOUT = 2.0


def cpu_quota_count(cgroup_root: Path = Path("/sys/fs/cgroup")) -> int:
    """Respect affinity and cgroup quota rather than host processor count."""
    return cpu_budget(cgroup_root)


def _listen(host: str, port: int) -> socket.socket:
    last_error = None
    for family, socktype, protocol, _, address in socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
    ):
        listener = socket.socket(family, socktype, protocol)
        try:
            if _WINDOWS:
                # SO_REUSEADDR on Windows lets another process bind the same
                # port; exclusive use is the POSIX meaning of a bound port.
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(address)
            listener.listen(2048)
            listener.setblocking(False)
            return listener
        except OSError as error:
            last_error = error
            listener.close()
    if last_error is not None:
        raise last_error
    raise OSError("host did not resolve to a TCP address")


@dataclass
class _Child:
    process: subprocess.Popen
    ready_fd: int
    started: float
    # Windows: the job object holding the worker and its descendants.
    job: object = None
    ready: bool = False
    ready_at: float = 0.0
    # A replacement is promoted only after a control message read after the
    # one that reported readiness, so an EOF racing readiness is never missed.
    confirmed: bool = False
    deadline: float | None = None
    last_heartbeat: float = 0.0
    control_failed: bool = False
    control_failed_at: float = 0.0
    killed: bool = False
    failure_recorded: bool = False
    draining: bool = False
    self_draining: bool = False
    # The worker reported it stopped accepting, so a stop reached it.
    stop_acknowledged: bool = False
    balance_row: int | None = None


def _worker_interpreter() -> tuple[str, dict[str, str]]:
    """The interpreter that runs a worker, and the environment it needs.

    In a Windows virtual environment ``sys.executable`` is a launcher that
    starts the real interpreter as its own child. A worker started through it
    would not be the supervisor's child: the job object and the start gate
    would hold the launcher, and the process doing the work could be created
    before the job is assigned. Start the real interpreter directly and tell
    it which environment it belongs to, as ``multiprocessing`` does.
    """
    executable = sys.executable
    base = getattr(sys, "_base_executable", None)
    if (
        _WINDOWS
        and base
        and os.path.normcase(os.path.abspath(base))
        != os.path.normcase(os.path.abspath(executable))
    ):
        return base, {"__PYVENV_LAUNCHER__": executable}
    return executable, {}


class _SpawnFailed(Exception):
    """The operating system could not create a worker process."""

    def __init__(self, error: OSError) -> None:
        super().__init__(str(error))
        self.error = error


@dataclass
class _Slot:
    active: _Child | None = None
    pending: _Child | None = None
    retiring: list[_Child] = field(default_factory=list)
    failures: int = 0
    next_start: float = 0.0
    balance_rows: tuple[int, int] = (0, 1)


class Supervisor:
    """A fixed number of independently started and monitored workers."""

    def __init__(
        self,
        target: str,
        settings: dict,
        *,
        command: Sequence[str] | None = None,
        clock: Callable[[], float] = time.monotonic,
        import_path: str | None = None,
    ):
        if os.name != "posix" and not _WINDOWS:
            raise RuntimeError(
                "the process supervisor requires a POSIX platform or Windows"
            )
        if settings["max_rss"] and sys.platform != "linux":
            raise RuntimeError("--max-rss currently requires Linux /proc support")
        self.target = target
        self.settings = settings.copy()
        self.workers = self.settings["workers"] or cpu_quota_count()
        interpreter, self._worker_environment = _worker_interpreter()
        self.command = (
            tuple(command)
            if command is not None
            else (interpreter, "-m", "bessemer", "_worker")
        )
        self.clock = clock
        # A directory workers put first on sys.path, ahead of the cwd, so they
        # import the script app.run() was called from even outside the cwd.
        self.import_path = import_path
        self._slots = [
            _Slot(balance_rows=(2 * index, 2 * index + 1))
            for index in range(self.workers)
        ]
        self._balance = None
        self._coordinate_accepts = (
            sys.platform == "linux" and command is None and 1 < self.workers <= 256
        )
        self._selector = selectors.DefaultSelector()
        self._listener: socket.socket | None = None
        self._stopping = False
        self._shutdown_deadline: float | None = None
        self._exit_code = 0
        self._reload_requested = False
        self._reload_queue: deque[int] = deque()
        self._rolling_slot: int | None = None
        self._previous_signals: dict[int, object] = {}

    @property
    def bound_address(self):
        # Other threads read this while run() shuts down, so take the listener
        # once: it can be closed between a check and the call.
        listener = self._listener
        if listener is None:
            return None
        try:
            return listener.getsockname()
        except OSError:
            return None  # closed by the shutdown under way

    def _install_signals(self) -> None:
        def stop(signum, _frame):
            if self._stopping:
                self._shutdown_deadline = self.clock()
            else:
                self.request_stop(130 if signum == signal.SIGINT else 0)

        def reload_workers(_signum, _frame):
            self._reload_requested = True

        handlers = [(signal.SIGTERM, stop), (signal.SIGINT, stop)]
        if hasattr(signal, "SIGHUP"):
            handlers.append((signal.SIGHUP, reload_workers))
        if hasattr(signal, "SIGBREAK"):
            handlers.append((signal.SIGBREAK, stop))
        for signum, handler in handlers:
            self._previous_signals[signum] = signal.signal(signum, handler)

    def _restore_signals(self) -> None:
        for signum, handler in self._previous_signals.items():
            signal.signal(signum, handler)
        self._previous_signals.clear()

    def request_stop(self, exit_code: int = 0) -> None:
        if not self._stopping:
            self._stopping = True
            self._exit_code = exit_code
            self._shutdown_deadline = self.clock() + self.settings["graceful_timeout"]

    def request_reload(self) -> None:
        self._reload_requested = True

    def _close_ready(self, child: _Child) -> None:
        if child.ready_fd >= 0:
            if not _WINDOWS:
                try:
                    self._selector.unregister(child.ready_fd)
                except KeyError:
                    pass
            os.close(child.ready_fd)
            child.ready_fd = -1
        if child.job is not None and child.process.returncode is not None:
            _close_job(child)
            _close_stdin(child.process)

    @staticmethod
    def _signal(child: _Child, signum: int) -> None:
        if _WINDOWS:
            _windows_signal(child, signum)
            return
        if child.process.returncode is None:
            try:
                os.killpg(child.process.pid, signum)
            except ProcessLookupError:
                pass
            except PermissionError:
                # macOS answers EPERM rather than ESRCH once the group holds
                # only the exited, unreaped leader. Our own child can refuse a
                # signal for no other reason, so fall back to the leader alone
                # and treat a second refusal as "already gone". Linux never
                # takes this path, so a real EPERM there still surfaces.
                if sys.platform == "linux":
                    raise
                try:
                    os.kill(child.process.pid, signum)
                except (ProcessLookupError, PermissionError):
                    pass

    @classmethod
    def _poll(cls, child: _Child) -> int | None:
        if child.process.returncode is not None:
            return child.process.returncode
        if sys.platform == "linux":
            # Observe exit without reaping first: the zombie leader reserves its
            # PID/group ID, so group cleanup cannot target a reused identifier.
            # A crashed leader cannot clean up application subprocesses itself.
            try:
                exited = os.waitid(
                    os.P_PID,
                    child.process.pid,
                    os.WEXITED | os.WNOWAIT | os.WNOHANG,
                )
            except ChildProcessError:
                # Ownership was lost to an external waiter. Popen can record
                # ECHILD, but the group identifier is no longer safe to signal.
                return child.process.poll()
            if exited is None:
                # Calling poll here would introduce a race: the leader could
                # exit between waitid and poll and be reaped before group cleanup.
                return None
            cls._signal(child, _SIGKILL)
        return child.process.poll()

    def _spawn(self, balance_row: int | None = None) -> _Child:
        assert self._listener is not None
        balance_args = []
        worker_fds = ()
        if balance_row is not None:
            assert self._balance is not None
            self._balance.clear_slot(balance_row)
            balance_fd = self._balance.fd
            balance_args = ["--accept-balance", str(balance_fd), str(balance_row)]
            worker_fds = (balance_fd,)
        try:
            read_fd, write_fd = os.pipe()
        except OSError as error:
            raise _SpawnFailed(error) from error
        # Windows (3.12+) supports nonblocking anonymous pipes too.
        os.set_blocking(read_fd, False)
        listener_handle = self._listener.fileno()
        if _WINDOWS:
            import msvcrt

            # The worker is given OS handles; only the ones listed are
            # inherited, so concurrent spawns cannot leak into each other.
            ready_handle = msvcrt.get_osfhandle(write_fd)
            os.set_handle_inheritable(ready_handle, True)
            self._listener.set_inheritable(True)
            platform = {
                "close_fds": True,
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP,
                # The start gate: the worker waits for one byte here, sent
                # only once it is in its job object (see _release).
                "stdin": subprocess.PIPE,
                "startupinfo": subprocess.STARTUPINFO(
                    lpAttributeList={"handle_list": [listener_handle, ready_handle]}
                ),
            }
        else:
            ready_handle = write_fd
            platform = {
                "pass_fds": (listener_handle, write_fd, *worker_fds),
                "start_new_session": True,
            }
        server = {name: self.settings[name] for name in SERVER_DEFAULTS}
        server["port"] = self._listener.getsockname()[1]
        server["startup_timeout"] = self.settings["startup_timeout"]
        try:
            environment = os.environ.copy()
            environment["BESSEMER_SUPERVISED_WORKER"] = "1"
            if self.import_path is not None:
                environment["BESSEMER_IMPORT_PATH"] = self.import_path
            else:
                environment.pop("BESSEMER_IMPORT_PATH", None)
            environment.update(self._worker_environment)
            process = subprocess.Popen(
                [
                    *self.command,
                    self.target,
                    "--listener-fd",
                    str(listener_handle),
                    "--ready-fd",
                    str(ready_handle),
                    "--worker-count",
                    str(self.workers),
                    "--parent-pid",
                    str(os.getpid()),
                    "--settings",
                    json.dumps(server, separators=(",", ":")),
                    *balance_args,
                ],
                env=environment,
                **platform,
            )
        except OSError as error:
            os.close(read_fd)
            raise _SpawnFailed(error) from error
        except BaseException:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        child = _Child(process, read_fd, self.clock(), balance_row=balance_row)
        try:
            if _WINDOWS:
                # select() takes only sockets there: control pipes are read
                # on every pass of the loop instead (see _ready_events).
                child.job = _assign_job(process)
                _release(process)
            else:
                self._selector.register(read_fd, selectors.EVENT_READ, child)
        except BaseException:
            os.close(read_fd)
            _close_stdin(process)  # The start gate: the worker never runs.
            self._signal(child, _SIGKILL)
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                _LOG.error("untracked worker could not be reaped pid=%s", process.pid)
            raise
        _LOG.info("worker started pid=%s", process.pid)
        return child

    def _retire(self, slot: _Slot, child: _Child, *, reason: str) -> None:
        child.deadline = (
            child.deadline or self.clock() + self.settings["graceful_timeout"]
        )
        child.draining = True
        self._signal(child, signal.SIGTERM)
        slot.retiring.append(child)
        _LOG.info("worker draining pid=%s reason=%s", child.process.pid, reason)

    def _failed(
        self,
        slot: _Slot,
        child: _Child,
        *,
        reason: str,
        replacement: bool = False,
        permanent: bool = False,
    ) -> None:
        self._close_ready(child)
        if child.ready and child.last_heartbeat - child.ready_at >= 30:
            slot.failures = 0
        slot.failures += 1
        if permanent:
            slot.failures = self.settings["restart_limit"] + 1
        _LOG.error(
            "worker failed pid=%s reason=%s failures=%s",
            child.process.pid,
            reason,
            slot.failures,
        )
        self._count_failure(slot, replacement=replacement)

    def _count_failure(self, slot: _Slot, *, replacement: bool) -> None:
        """Apply the restart budget and backoff after `slot.failures` grew."""
        if slot.failures > self.settings["restart_limit"]:
            if replacement and slot.active is not None and self._healthy(slot.active):
                _LOG.error(
                    "replacement restart limit exceeded; keeping the ready worker"
                )
                slot.failures = 0
                slot.next_start = self.clock() + 30
                self._reload_queue.clear()
                self._rolling_slot = None
                return
            _LOG.error("worker restart limit exceeded")
            self.request_stop(1)
        slot.next_start = self.clock() + min(
            max(30.0, self.settings["restart_backoff"]),
            self.settings["restart_backoff"] * (2 ** min(slot.failures - 1, 10)),
        )

    def _start(self, slot: _Slot, *, replacement: bool = False) -> _Child | None:
        """Spawn a worker for `slot`, or record why none could be started.

        Running out of processes, memory or descriptors while replacing one
        worker is that slot's failure: it is retried with the usual backoff
        and budget, and the workers already serving are left alone.
        """
        row = None
        if self._balance is not None:
            occupied = {
                child.balance_row
                for child in (slot.active, slot.pending, *slot.retiring)
                if child is not None
            }
            # A replacement and its draining predecessor must never write the
            # same row. An unreaped process can still own one after SIGKILL.
            row = next((row for row in slot.balance_rows if row not in occupied), None)
        try:
            return self._spawn(row)
        except _SpawnFailed as failure:
            error = failure.error
            slot.failures += 1
            if isinstance(error, (FileNotFoundError, PermissionError)):
                # The worker command itself cannot run; retrying will not help.
                slot.failures = self.settings["restart_limit"] + 1
            _LOG.error(
                "worker could not be started error=%s failures=%s",
                error,
                slot.failures,
            )
            self._count_failure(slot, replacement=replacement)
            return None

    def _clear_reaped_balance(self, child: _Child) -> None:
        if child.balance_row is not None:
            assert child.process.returncode is not None
            assert self._balance is not None
            self._balance.clear_slot(child.balance_row)
            child.balance_row = None

    def _healthy(self, child: _Child) -> bool:
        return (
            child.ready
            and not child.control_failed
            and not child.draining
            and self._poll(child) is None
            and (
                self.settings["worker_timeout"] == 0
                or self.clock() - child.last_heartbeat < self.settings["worker_timeout"]
            )
        )

    @staticmethod
    def _rss_mib(pid: int) -> float | None:
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
        except (OSError, ValueError):
            pass
        return None

    def _read_control(self, child: _Child) -> None:
        # Drain both readiness and a following EOF before deciding whether a
        # replacement is healthy. Bound work if a broken child floods the pipe.
        # Readiness and a closing write end can reach the pipe on either side of
        # one wake-up, so only data read in a later call confirms the channel.
        was_ready = child.ready
        for _ in range(16):
            if child.ready_fd < 0:
                return
            try:
                data = os.read(child.ready_fd, 1024)
            except BlockingIOError:
                return
            if not data or any(value not in b"1hd" for value in data):
                self._close_ready(child)
                if child.draining:
                    return
                child.control_failed = True
                child.control_failed_at = self.clock()
                child.deadline = (
                    child.deadline or self.clock() + self.settings["graceful_timeout"]
                )
                self._signal(child, signal.SIGTERM)
                return
            if was_ready:
                child.confirmed = True
            if b"1" in data and not child.ready:
                child.ready = True
                child.ready_at = child.last_heartbeat = self.clock()
                _LOG.info("worker ready pid=%s", child.process.pid)
            if child.ready and b"h" in data:
                child.last_heartbeat = self.clock()
            if b"d" in data:
                child.stop_acknowledged = True
            if child.ready and b"d" in data and not child.draining:
                child.draining = True
                child.self_draining = True
                child.deadline = (
                    child.deadline or self.clock() + self.settings["graceful_timeout"]
                )
                _LOG.info("worker requested drain pid=%s", child.process.pid)

    def _ready_events(self, timeout: float) -> None:
        if _WINDOWS:
            time.sleep(timeout)
            for child in list(self._children()):
                self._read_control(child)
            return
        for key, _ in self._selector.select(timeout):
            self._read_control(key.data)

    def _children(self):
        for slot in self._slots:
            for child in (slot.active, slot.pending, *slot.retiring):
                if child is not None:
                    yield child

    def _poll_slots(self) -> None:
        now = self.clock()
        for index, slot in enumerate(self._slots):
            for name in ("active", "pending"):
                child = getattr(slot, name)
                if child is None:
                    continue
                returncode = self._poll(child)
                if (
                    name == "active"
                    and returncode is None
                    and child.ready
                    and not child.draining
                    and not child.failure_recorded
                    and (
                        (
                            child.control_failed
                            and now - child.control_failed_at >= _CONTROL_EXIT_GRACE
                        )
                        or (
                            self.settings["worker_timeout"] > 0
                            and now - child.last_heartbeat
                            >= self.settings["worker_timeout"]
                        )
                    )
                ):
                    reason = (
                        "control channel failed"
                        if child.control_failed
                        else "heartbeat stalled"
                    )
                    child.failure_recorded = True
                    child.control_failed = True
                    child.deadline = (
                        child.deadline or now + self.settings["graceful_timeout"]
                    )
                    self._failed(slot, child, reason=reason)
                    self._signal(child, signal.SIGTERM)
                if returncode is not None:
                    self._clear_reaped_balance(child)
                    # Very short max-request cycles may exit before the parent
                    # has consumed their readiness byte.
                    self._read_control(child)
                    self._close_ready(child)
                    setattr(slot, name, None)
                    if child.failure_recorded:
                        pass
                    elif (returncode == 0 and child.ready) or (
                        child.self_draining and child.killed
                    ):
                        if child.last_heartbeat - child.ready_at >= 30:
                            slot.failures = 0
                        slot.next_start = now
                        _LOG.info(
                            "worker recycle completed pid=%s exit=%s",
                            child.process.pid,
                            returncode,
                        )
                    else:
                        self._failed(
                            slot,
                            child,
                            reason=f"exit {returncode}",
                            replacement=name == "pending",
                            # EX_CONFIG means the application cannot start.
                            # From a worker that was serving it is an error
                            # raised while shutting down, which says nothing
                            # about whether the next worker can start.
                            permanent=returncode == 78 and not child.ready,
                        )
                elif (
                    name == "pending"
                    and child.ready
                    and not child.draining
                    and self.settings["worker_timeout"] > 0
                    and now - child.last_heartbeat >= self.settings["worker_timeout"]
                    and not child.control_failed
                ):
                    child.control_failed = True
                    child.deadline = now + self.settings["graceful_timeout"]
                    self._close_ready(child)
                    self._signal(child, signal.SIGTERM)
                elif (
                    (child.control_failed or child.self_draining)
                    and child.deadline is not None
                    and now >= child.deadline
                    and not child.killed
                ):
                    _LOG.warning(
                        "worker control/drain deadline exceeded pid=%s",
                        child.process.pid,
                    )
                    self._signal(child, _SIGKILL)
                    child.killed = True
                elif (
                    not child.ready
                    and now - child.started >= self.settings["startup_timeout"]
                ) or (
                    name == "pending"
                    and child.ready
                    and not child.confirmed
                    # A draining replacement is governed by its drain deadline.
                    and not child.draining
                    and now - child.ready_at >= _CONFIRMATION_TIMEOUT
                ):
                    self._signal(child, _SIGKILL)
                    child.killed = True
                    setattr(slot, name, None)
                    try:
                        child.process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        # Killed but not yet reapable (a large address space,
                        # stuck I/O). Keep polling it with the retiring
                        # workers instead of stopping the healthy ones.
                        slot.retiring.append(child)
                    else:
                        self._clear_reaped_balance(child)
                    self._failed(
                        slot,
                        child,
                        reason="startup deadline exceeded"
                        if not child.ready
                        else "readiness not confirmed",
                        replacement=name == "pending",
                    )
            if slot.pending is not None:
                self._read_control(slot.pending)
            if (
                slot.pending is not None
                and slot.pending.confirmed
                and self._healthy(slot.pending)
            ):
                old = slot.active
                slot.active, slot.pending = slot.pending, None
                if old is not None:
                    self._retire(slot, old, reason="replacement ready")
                if self._rolling_slot == index:
                    self._rolling_slot = None
            for child in list(slot.retiring):
                if self._poll(child) is not None:
                    self._clear_reaped_balance(child)
                    self._close_ready(child)
                    slot.retiring.remove(child)
                elif (
                    child.deadline is not None
                    and now >= child.deadline
                    and not child.killed
                ):
                    _LOG.warning(
                        "worker exceeded drain deadline pid=%s", child.process.pid
                    )
                    self._signal(child, _SIGKILL)
                    child.killed = True
            if self._stopping:
                continue
            if slot.active is None and now >= slot.next_start:
                if slot.pending is not None:
                    slot.active, slot.pending = slot.pending, None
                    if self._rolling_slot == index:
                        self._rolling_slot = None
                else:
                    slot.active = self._start(slot)
            child = slot.active
            if (
                child is not None
                and child.ready
                and slot.pending is None
                and now >= slot.next_start
            ):
                lifetime_due = (
                    self.settings["max_lifetime"] > 0
                    and now - child.started >= self.settings["max_lifetime"]
                )
                rss = (
                    self._rss_mib(child.process.pid)
                    if self.settings["max_rss"]
                    else None
                )
                memory_due = rss is not None and rss > self.settings["max_rss"]
                heartbeat_due = (
                    not child.draining
                    and self.settings["worker_timeout"] > 0
                    and now - child.last_heartbeat >= self.settings["worker_timeout"]
                )
                control_lost = (
                    child.control_failed
                    and now - child.control_failed_at >= _CONTROL_EXIT_GRACE
                )
                if (heartbeat_due or control_lost) and slot.retiring:
                    # An unhealthy active worker takes priority over an older
                    # worker's remaining drain time, without growing the pool.
                    for retiring in slot.retiring:
                        self._signal(retiring, _SIGKILL)
                        retiring.killed = True
                if (
                    lifetime_due
                    or memory_due
                    or heartbeat_due
                    or control_lost
                    or child.draining
                ) and not slot.retiring:
                    reason = (
                        "worker requested drain"
                        if child.draining
                        else "control channel failed"
                        if control_lost
                        else "heartbeat stalled"
                        if heartbeat_due
                        else "memory threshold"
                        if memory_due
                        else "lifetime threshold"
                    )
                    _LOG.info(
                        "worker replacement requested pid=%s reason=%s",
                        child.process.pid,
                        reason,
                    )
                    slot.pending = self._start(slot, replacement=True)
            if (
                self._rolling_slot == index
                and slot.pending is None
                and slot.active is not None
                and slot.active.ready
                and not slot.active.draining
                and not slot.retiring
                and now >= slot.next_start
            ):
                slot.pending = self._start(slot, replacement=True)

    def _shutdown(self) -> None:
        # Close this process's copy of the listener before the drain. Each
        # worker closes its own when it stops accepting; while any copy stays
        # open the kernel keeps completing handshakes into a backlog nobody
        # reads, and those clients wait out the drain instead of being refused
        # at once and retried elsewhere.
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        for child in self._children():
            child.draining = True
            self._signal(child, signal.SIGTERM)
        deadline = (
            self._shutdown_deadline or self.clock() + self.settings["graceful_timeout"]
        )
        children = list(self._children())
        while (
            any(self._poll(child) is None for child in children)
            and self.clock() < deadline
        ):
            deadline = min(deadline, self._shutdown_deadline or deadline)
            for child in children:
                if (
                    child.process.returncode is None
                    and child.deadline is not None
                    and self.clock() >= child.deadline
                    and not child.killed
                ):
                    self._signal(child, _SIGKILL)
                    child.killed = True
            self._ready_events(min(0.02, max(0, deadline - self.clock())))
        for child in children:
            if self._poll(child) is None:
                _LOG.warning(
                    "worker killed at shutdown deadline pid=%s stop_acknowledged=%s",
                    child.process.pid,
                    child.stop_acknowledged,
                )
                self._signal(child, _SIGKILL)
        reap_deadline = self.clock() + 1
        for child in children:
            try:
                child.process.wait(timeout=max(0, reap_deadline - self.clock()))
            except subprocess.TimeoutExpired:
                _LOG.error("worker could not be reaped pid=%s", child.process.pid)
            finally:
                self._close_ready(child)

    def run(self, *, install_signal_handlers: bool = True) -> int:
        try:
            self._listener = _listen(self.settings["host"], self.settings["port"])
            if self._coordinate_accepts:
                try:
                    from . import _native

                    self._balance = _native._AcceptBalance(2 * self.workers)
                except (ImportError, OSError) as error:
                    _LOG.info("worker connection balancing unavailable: %s", error)
            _LOG.info(
                "listening address=%s workers=%s event_loop=%s",
                self._listener.getsockname(),
                self.workers,
                resolve_event_loop(
                    self.settings.get("event_loop", SERVER_DEFAULTS["event_loop"]),
                    self.settings.get("loops", SERVER_DEFAULTS["loops"]),
                    native_loop_findable,
                ),
            )
            if install_signal_handlers:
                self._install_signals()
            while not self._stopping:
                if (
                    self._reload_requested
                    and not self._reload_queue
                    and self._rolling_slot is None
                ):
                    # A request made during a rolling cycle stays pending and
                    # starts one more cycle when this one ends, so workers
                    # already replaced also pick up what changed since.
                    self._reload_requested = False
                    self._reload_queue.extend(range(self.workers))
                if self._rolling_slot is None and self._reload_queue:
                    self._rolling_slot = self._reload_queue.popleft()
                self._poll_slots()
                if not self._stopping:
                    self._ready_events(0.05)
        except BaseException:
            self.request_stop(1)
            raise
        finally:
            self._shutdown()
            self._balance = None
            self._restore_signals()
            self._selector.close()
            if self._listener is not None:
                self._listener.close()
        return self._exit_code


def run(target: str, settings: dict) -> int:
    return Supervisor(target, settings).run()


def _windows_signal(child: _Child, signum: int) -> None:
    """SIGTERM as closing the worker's standard input, which the native
    server treats as a graceful stop; anything else terminates the worker's
    job object, descendants included.

    A console CTRL_BREAK would also drain the worker, but it needs a shared
    console and was seen to go unanswered by one worker in about five, so
    the pipe is the signal."""
    if child.process.returncode is not None:
        return
    if signum == signal.SIGTERM:
        _close_stdin(child.process)
        return
    if child.job is not None:
        try:
            _job_api().TerminateJobObject(child.job, 1)
            return
        except OSError:
            pass
    try:
        child.process.kill()
    except OSError:
        pass


_JOB_API = None


def _job_api():
    """kernel32's job object functions, loaded on first use (Windows only)."""
    global _JOB_API
    if _JOB_API is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        def checked(result, _function, _arguments):
            if not result:
                raise ctypes.WinError(ctypes.get_last_error())
            return result

        for name, argtypes in (
            ("CreateJobObjectW", (wintypes.LPVOID, wintypes.LPCWSTR)),
            (
                "SetInformationJobObject",
                (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD),
            ),
            ("AssignProcessToJobObject", (wintypes.HANDLE, wintypes.HANDLE)),
            ("TerminateJobObject", (wintypes.HANDLE, wintypes.UINT)),
            ("CloseHandle", (wintypes.HANDLE,)),
        ):
            function = getattr(kernel32, name)
            function.argtypes = argtypes
            function.restype = (
                wintypes.HANDLE if name == "CreateJobObjectW" else wintypes.BOOL
            )
            function.errcheck = checked
        _JOB_API = kernel32
    return _JOB_API


def _release(process: subprocess.Popen) -> None:
    """Let a Windows worker start, now that it is in its job object.

    Popen cannot create a process inside a job, so the worker blocks on its
    standard input until this byte arrives. Anything it starts afterwards
    inherits the job; if the supervisor dies first, the worker reads end of
    file and exits without running the application.
    """
    try:
        process.stdin.write(b"1")
        process.stdin.flush()
    except OSError:
        pass  # It already exited; the loop reaps it as a failure.
    # The pipe stays open: closing it is how the worker is told to drain.


def _close_stdin(process: subprocess.Popen) -> None:
    """Close a Windows worker's standard input: end of file asks it to drain."""
    if process.stdin is None or process.stdin.closed:
        return
    try:
        process.stdin.close()
    except OSError:
        pass  # The worker already exited and broke the pipe.


def _assign_job(process: subprocess.Popen):
    """Put a new worker in its own job object, which kills it and anything it
    started when the job is terminated or its last handle closes, including
    when the supervisor dies."""
    import ctypes
    from ctypes import wintypes

    class IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_ulonglong)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job_object_extended_limit_information = 9
    job_object_limit_kill_on_job_close = 0x2000
    api = _job_api()
    job = api.CreateJobObjectW(None, None)
    try:
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = job_object_limit_kill_on_job_close
        api.SetInformationJobObject(
            job,
            job_object_extended_limit_information,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        )
        api.AssignProcessToJobObject(job, int(process._handle))
    except BaseException:
        api.CloseHandle(job)
        raise
    return job


def _close_job(child: _Child) -> None:
    job, child.job = child.job, None
    try:
        _job_api().CloseHandle(job)
    except OSError:
        pass
