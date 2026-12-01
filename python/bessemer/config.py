"""Validated command-line, environment and project settings."""

from __future__ import annotations

import argparse
import difflib
import importlib
import importlib.util
import logging
import math
import os
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path

SERVER_DEFAULTS = {
    "host": "127.0.0.1",
    "port": 8000,
    "max_body_size": 1_048_576,
    "max_request_bytes_in_flight": 33_554_432,
    "max_in_flight": "auto",
    "request_timeout": 30.0,
    "graceful_timeout": 30.0,
    "max_requests": 0,
    "max_response_size": 4_194_304,
    "max_response_bytes_in_flight": 33_554_432,
    "max_connections": 1024,
    "header_timeout": 10.0,
    "max_headers": 64,
    "max_header_size": 32768,
    "max_request_target_size": 8192,
    "min_send_rate": 240,
    "tls_cert": None,
    "tls_key": None,
    "tls_min": "1.3",
    "tls_client_ca": None,
    "tls_client_crl": None,
    "tls_ocsp_response": None,
    "tls_client_auth": "required",
    "tls_reload_interval": 60.0,
    "http": "auto",
    "websocket_compression": "none",
    "max_upload_size": 0,
    "max_upload_bytes_in_flight": 4_294_967_296,
    "upload_dir": None,
    "sync_workers": 0,
    "loops": 1,
    "event_loop": "auto",
    "io_backend": "epoll",
    "gc_allowance": "body",
}
# Settings whose default is None take text from the environment.
TLS_VERSIONS = ("1.2", "1.3")
HTTP_VERSIONS = ("auto", "1.1")
WEBSOCKET_COMPRESSIONS = ("none", "deflate")
EVENT_LOOPS = ("auto", "asyncio", "bessemer")
IO_BACKENDS = ("epoll", "io_uring")
GC_ALLOWANCES = ("body", "none")
CLIENT_CERTIFICATE_MODES = ("required", "optional")
# Settings that take one of a fixed set of values.
CHOICES = {
    "tls_min": TLS_VERSIONS,
    "tls_client_auth": CLIENT_CERTIFICATE_MODES,
    "http": HTTP_VERSIONS,
    "websocket_compression": WEBSOCKET_COMPRESSIONS,
    "event_loop": EVENT_LOOPS,
    "io_backend": IO_BACKENDS,
    "gc_allowance": GC_ALLOWANCES,
}
MAX_LOOPS = 256
MAX_MIN_SEND_RATE = 1_073_741_824
_OPTIONAL_TEXT = frozenset(
    {
        "tls_cert",
        "tls_key",
        "tls_client_ca",
        "tls_client_crl",
        "tls_ocsp_response",
        "upload_dir",
    }
)
SUPERVISOR_DEFAULTS = {
    "workers": 0,
    "startup_timeout": 30.0,
    "worker_timeout": 30.0,
    "max_lifetime": 0.0,
    "max_rss": 0,
    "restart_limit": 5,
    "restart_backoff": 0.1,
}
_LOG = logging.getLogger("bessemer")
DEFAULTS = SERVER_DEFAULTS | SUPERVISOR_DEFAULTS

SERVER_INTEGER_LIMITS = {
    "max_body_size": (1, 1_073_741_824),
    "max_request_bytes_in_flight": (1, 1_073_741_824),
    "max_in_flight": (1, 1_000_000),
    "max_response_size": (1, 67_108_864),
    "max_response_bytes_in_flight": (1, 1_073_741_824),
    "max_connections": (1, 100_000),
    "max_headers": (1, 1024),
    "max_header_size": (8192, 1_048_576),
    "max_request_target_size": (1, 1_048_576),
    "max_upload_size": (0, 68_719_476_736),
    "max_upload_bytes_in_flight": (1, 1_099_511_627_776),
}


def parse_max_in_flight(value: str) -> int | str:
    """CLI/environment spelling: auto or the existing integer limit."""
    return value if value == "auto" else int(value)


def validate_choice(name: str, value) -> None:
    """Reject a value outside the fixed set ``CHOICES[name]``."""
    allowed = CHOICES[name]
    if value not in allowed:
        raise ValueError(f"{name} must be {' or '.join(map(repr, allowed))}")


def native_loop_available() -> bool:
    """Whether the Rust event loop (``bessemer._loop``) can be imported."""
    try:
        importlib.import_module("._loop", __package__)
    except Exception:  # noqa: BLE001 - any failure means the default stays asyncio
        # An ImportError, or something a newer Python raises or warns about
        # (a warning turned into an error, an AttributeError): "auto" must
        # fall back rather than stop the server from starting.
        _LOG.debug("the native event loop cannot be imported", exc_info=True)
        return False
    return True


def native_loop_findable() -> bool:
    """Whether the Rust event loop's modules exist, without importing them.

    For callers that only report the choice, such as the supervisor, which
    stays free of the native extension.
    """
    try:
        return all(
            importlib.util.find_spec(f"{__package__}.{name}") is not None
            for name in ("_loop", "_native")
        )
    except (ImportError, ValueError):
        return False


def resolve_event_loop(event_loop: str, loops: int = 1, available=None) -> str:
    """The loop a worker runs for the ``event_loop`` setting: asyncio or bessemer.

    ``"auto"`` picks the Rust loop on Linux and macOS when it imports and the
    worker runs a single loop, and asyncio otherwise, without a warning.
    ``"bessemer"`` is the Rust loop wherever it is built (Linux and macOS) and
    asyncio elsewhere; ``"asyncio"`` is always asyncio. ``available`` replaces
    the import check of ``"auto"``.
    """
    if event_loop == "asyncio":
        return "asyncio"
    if not (sys.platform.startswith("linux") or sys.platform == "darwin"):
        return "asyncio"
    if event_loop == "auto" and (
        loops != 1 or not (available or native_loop_available)()
    ):
        return "asyncio"
    return "bessemer"


def validate_choices(values: dict) -> None:
    """Check every fixed-choice setting present in ``values``."""
    for name in CHOICES:
        if name in values:
            validate_choice(name, values[name])


def validate_loops(loops) -> None:
    if type(loops) is not int or not 1 <= loops <= MAX_LOOPS:
        raise ValueError(f"loops must be an integer between 1 and {MAX_LOOPS}")


def validate_min_send_rate(rate) -> None:
    """Reject a send floor that is not whole bytes a second; 0 sets none."""
    if type(rate) is not int or not 0 <= rate <= MAX_MIN_SEND_RATE:
        raise ValueError(
            f"min_send_rate must be an integer between 0 and {MAX_MIN_SEND_RATE}"
        )


def validate_server_limits(values: dict) -> None:
    """Reject native transport limits before starting application resources."""
    for name, (minimum, maximum) in SERVER_INTEGER_LIMITS.items():
        value = values[name]
        if name == "max_in_flight" and type(value) is str and value == "auto":
            continue
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(
                f"{name} must be an integer between {minimum} and {maximum}"
            )
    for name, individual in (
        ("max_request_bytes_in_flight", "max_body_size"),
        ("max_response_bytes_in_flight", "max_response_size"),
    ):
        if values[name] < values[individual]:
            raise ValueError(f"{name} must be at least {individual}")
    if values["max_upload_size"]:
        if values["max_upload_size"] < values["max_body_size"]:
            raise ValueError("max_upload_size must be 0 or at least max_body_size")
        if values["max_upload_bytes_in_flight"] < values["max_upload_size"]:
            raise ValueError(
                "max_upload_bytes_in_flight must be at least max_upload_size"
            )
    elif values.get("upload_dir") is not None:
        raise ValueError("upload_dir needs max_upload_size")


# Variables Bessemer sets or reads itself that are not settings.
_INTERNAL_ENVIRONMENT = frozenset(
    {
        "BESSEMER_SUPERVISED_WORKER",
        "BESSEMER_IMPORT_PATH",
        "BESSEMER_REQUIRE_NATIVE",
        "BESSEMER_REQUIRE_REDIS",
        "BESSEMER_REQUIRE_AG_UI",
    }
)


# Prefixes that only Bessemer's own settings use.
_OWNED_PREFIXES = ("TLS_",)


def mistyped_environment(environment: Mapping[str, str]) -> list[tuple[str, str]]:
    """``BESSEMER_*`` variables that set nothing but are a slip from a setting.

    Applications name their own variables with this prefix (the one holding
    an API key, for example), so an unknown name cannot be an error. One that
    is a letter away from a real setting almost certainly is a mistake, and
    it would otherwise be ignored without a word, so :func:`settings` refuses
    to start. Any unknown name under a prefix only Bessemer's settings use
    (``BESSEMER_TLS_``) counts too. Returns ``(name, setting)`` pairs.
    """
    known = {name.upper(): "BESSEMER_" + name.upper() for name in DEFAULTS}
    slips = []
    for name in sorted(environment):
        if not name.startswith("BESSEMER_") or name in _INTERNAL_ENVIRONMENT:
            continue
        suffix = name.removeprefix("BESSEMER_")
        if suffix in known:
            continue
        close = difflib.get_close_matches(suffix, known, n=1, cutoff=0.85)
        if close:
            slips.append((name, known[close[0]]))
        elif suffix.startswith(_OWNED_PREFIXES):
            # Only Bessemer's own settings use these prefixes, so an unknown
            # name under one is a mistake even when it is not a near miss.
            close = difflib.get_close_matches(suffix, known, n=1, cutoff=0.0)
            slips.append((name, known[close[0]]))
    return slips


def settings(arguments: argparse.Namespace) -> dict:
    """Resolve CLI > environment > pyproject > defaults without importing apps."""
    slips = mistyped_environment(os.environ)
    if slips:
        # The value never appears: it may be a secret under a similar name.
        raise ValueError(
            "; ".join(
                f"{name} is not a Bessemer setting; did you mean {setting}?"
                for name, setting in slips
            )
        )
    values = {}
    config_path = Path("pyproject.toml")
    if config_path.is_file():
        with config_path.open("rb") as source:
            values = tomllib.load(source).get("tool", {}).get("bessemer", {})
        if not isinstance(values, dict):
            raise ValueError("[tool.bessemer] must be a table")
        unknown = set(values) - set(DEFAULTS)
        if unknown:
            raise ValueError(
                f"unsupported Bessemer settings: {', '.join(sorted(unknown))}"
            )
    result = DEFAULTS | values
    for name, default in DEFAULTS.items():
        override = getattr(arguments, name, None)
        if override is not None:
            result[name] = override
            continue
        environment = os.environ.get("BESSEMER_" + name.upper())
        if environment is not None:
            try:
                result[name] = (
                    parse_max_in_flight(environment)
                    if name == "max_in_flight"
                    else environment
                    if name in _OPTIONAL_TEXT
                    else type(default)(environment)
                )
            except (TypeError, ValueError) as error:
                raise ValueError(
                    f"BESSEMER_{name.upper()} has an invalid value"
                ) from error
    return validate_settings(result)


def validate_settings(result: dict) -> dict:
    """Check a complete settings mapping and normalize its durations in place."""
    if not isinstance(result["host"], str) or not result["host"]:
        raise ValueError("host must be a nonempty string")
    integers = tuple(name for name, default in DEFAULTS.items() if type(default) is int)
    for name in integers:
        if type(result[name]) is not int:
            raise ValueError(f"{name} must be an integer")
        if result[name] > 2**63 - 1:
            raise ValueError(f"{name} exceeds the supported signed 64-bit range")
    for name in _OPTIONAL_TEXT:
        if result[name] is not None and (
            not isinstance(result[name], str) or not result[name]
        ):
            raise ValueError(f"{name} must be a nonempty path")
    if (result["tls_cert"] is None) != (result["tls_key"] is None):
        raise ValueError("tls_cert and tls_key must be given together")
    if result["tls_client_ca"] is not None and result["tls_cert"] is None:
        raise ValueError("tls_client_ca needs tls_cert and tls_key")
    if result["tls_client_crl"] is not None and result["tls_client_ca"] is None:
        raise ValueError("tls_client_crl needs tls_client_ca")
    if result["tls_ocsp_response"] is not None and result["tls_cert"] is None:
        raise ValueError("tls_ocsp_response needs tls_cert and tls_key")
    if not 0 <= result["port"] <= 65535:
        raise ValueError("port must be between 0 and 65535")
    validate_server_limits(result)
    validate_min_send_rate(result["min_send_rate"])
    validate_loops(result["loops"])
    if not 0 <= result["sync_workers"] <= 256:
        raise ValueError("sync_workers must be an integer between 0 and 256")
    validate_choices(result)
    for name in ("max_requests", "workers", "max_rss", "restart_limit"):
        if result[name] < 0:
            raise ValueError(f"{name} cannot be negative")
    if result["workers"] > 256:
        raise ValueError("workers cannot exceed 256")
    for name, default in DEFAULTS.items():
        if type(default) is not float:
            continue
        value = result[name]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(f"{name} must be a finite number")
        minimum = (
            0
            if name in {"max_lifetime", "worker_timeout", "tls_reload_interval"}
            else 1e-9
        )
        if value < minimum or value > 86_400:
            raise ValueError(f"{name} must be between {minimum} and 86400 seconds")
        result[name] = float(value)
    if 0 < result["worker_timeout"] < 1:
        raise ValueError("worker_timeout must be 0 or at least one second")
    return result
