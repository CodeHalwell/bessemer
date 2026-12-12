"""Per-route request limits, independent of the server's resource ceilings."""

from collections.abc import Mapping


def body_limit(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("max_body_size must be a non-negative integer or None")
    return value


def first_limit(*values: int | None) -> int | None:
    return next((value for value in values if value is not None), None)


def checked_form_limits(values: Mapping[str, int] | None) -> dict[str, int]:
    if values is None:
        return {}
    if not isinstance(values, Mapping):
        raise TypeError("form_limits must be a mapping")
    for key, value in values.items():
        if key not in {"max_fields", "max_files", "max_part_size"}:
            raise ValueError(f"unknown form limit {key!r}")
        if type(value) is not int or value < 0:
            raise ValueError(f"{key} must be a non-negative integer")
    return dict(values)
