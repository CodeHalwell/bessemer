"""Immutable callable plans built before the first request is accepted."""

from __future__ import annotations

import copy
import enum
import functools
import inspect
import json
import math
import re
import types
import typing
from collections.abc import Callable, Mapping, Sequence, Sized
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from .dependencies import DependencyLimit
from .params import (
    UNSET,
    Body,
    Cookie,
    Depends,
    File,
    Form,
    Header,
    Parameter,
    Path,
    Query,
)

_MISSING = inspect.Parameter.empty
_SCALARS = {str: "str", int: "int", float: "float", bool: "bool"}
_PATH_PARAMETER = re.compile(r"\{([a-zA-Z_][a-zA-Z_0-9]*)(?::[^{}/]*)?\}")


@dataclass(frozen=True)
class Binding:
    name: str
    kind: str
    key: str | None = None
    dependency: int | None = None
    use_cache: bool = True
    scope: str | None = None
    # The accumulated Security() scopes, for a ``security_scopes`` binding.
    scopes: tuple[str, ...] = ()
    concurrency: DependencyLimit | None = None


@dataclass(frozen=True)
class CallablePlan:
    id: int
    call: Callable[..., Any]
    kind: str
    bindings: tuple[Binding, ...]
    scope: str = "request"
    # What identifies the callable among dependencies (see ``_call_key``);
    # an application-scoped resource is cached under it.
    key: Any = None
    cache_id: int | None = None
    refresh: tuple[Binding, ...] = ()
    # Form models are extracted by dependencies, outside the JSON body plan.
    # Keep their types alongside the plan, never in the native route export.
    form_models: tuple[tuple[int, type, bool], ...] = ()
    # Retain annotated body adapters for the shared OpenAPI definition graph.
    body_adapters: tuple[tuple[str, Any], ...] = ()

    @property
    def request_key(self) -> int:
        return self.id if self.cache_id is None else self.cache_id


class _ByIdentity:
    """Stands in for a callable that cannot be hashed, as a dictionary key."""

    __slots__ = ("call",)

    def __init__(self, call: Callable[..., Any]) -> None:
        self.call = call

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _ByIdentity) and other.call is self.call

    def __hash__(self) -> int:
        return id(self.call)


def _call_key(call: Callable[..., Any]) -> Any:
    """What identifies a dependency callable: the callable itself, as in
    FastAPI.

    Equal callables are one dependency. That matters for bound methods:
    every ``instance.method`` expression makes a new object, and two of them
    are equal exactly when they bind the same function to the same instance.
    A callable that cannot be hashed is identified by the object it is.
    """
    try:
        hash(call)
    except TypeError:
        return _ByIdentity(call)
    return call


@dataclass(frozen=True)
class CompiledInputs:
    plan: CallablePlan
    dependencies: tuple[CallablePlan, ...]
    before: tuple[Binding, ...]
    parameters: tuple[dict[str, Any], ...]
    body_models: dict[str, Any]
    body_containers: dict[str, type]
    nullable_body: frozenset[str]
    input_validators: dict[str, Callable[[Any], Any]]
    needs_request: bool
    needs_principal: bool = False
    security: tuple[Any, ...] = ()
    # Several or embedded body parameters, read as one generated model:
    # (argument key, model, field aliases, ((attribute, key), ...)).
    embedded_body: tuple | None = None
    openapi_parameters: tuple[dict[str, Any], ...] = ()
    uses_response: bool = False
    # Distinguish an explicit JSON null from an absent body for functional
    # validators and default factories.
    null_validators: dict[str, Callable[[Any], Any]] = field(default_factory=dict)


# The argument carrying the JSON object that embedded body parameters share.
EMBEDDED_BODY_KEY = "__bessemer_body__"


@dataclass(frozen=True)
class _BodyInput:
    """A JSON body input, compiled once every body input is known."""

    arguments: tuple[Any, ...]
    name: str
    key: str
    annotation: Any
    marker: Parameter | None
    default: Any
    owner: Any
    alias: str
    position: int


def _merged(scopes: tuple[str, ...], more: tuple[str, ...]) -> tuple[str, ...]:
    """``scopes`` followed by those of ``more`` it lacks, in order."""
    return scopes + tuple(dict.fromkeys(s for s in more if s not in scopes))


def optional(annotation: Any) -> tuple[Any, bool]:
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        arguments = typing.get_args(annotation)
        non_none = [argument for argument in arguments if argument is not type(None)]
        if non_none and len(non_none) != len(arguments):
            return typing.Union[tuple(non_none)], True  # noqa: UP007
    return annotation, False


def _nullable_schema(schema):
    # Keep ordinary unions flat without changing the semantics of a
    # discriminated union or a schema with constraints alongside anyOf.
    if set(schema) == {"anyOf"}:
        return {"anyOf": [*schema["anyOf"], {"type": "null"}]}
    return {"anyOf": [schema, {"type": "null"}]}


def _is_field_info(item: Any) -> bool:
    return type(item).__name__ == "FieldInfo" and getattr(
        type(item), "__module__", ""
    ).startswith("pydantic")


_VALIDATION_OPTIONS = (
    "max_digits",
    "decimal_places",
    "allow_inf_nan",
    "union_mode",
    "fail_fast",
    "validate_default",
)
_FIELD_METADATA = {
    "Gt": "gt",
    "Ge": "ge",
    "Lt": "lt",
    "Le": "le",
    "MultipleOf": "multiple_of",
    "MinLen": "min_length",
    "MaxLen": "max_length",
    "Strict": "strict",
    "AllowInfNan": "allow_inf_nan",
    "FailFast": "fail_fast",
}


def _field_options(field_info: Any) -> dict[str, Any]:
    options = {}
    for item in field_info.metadata:
        kind = type(item).__name__
        if kind in _FIELD_METADATA:
            name = _FIELD_METADATA[kind]
            options[name] = getattr(item, name)
        elif kind == "_PydanticGeneralMetadata":
            for name, value in vars(item).items():
                if name not in ("pattern", "strict", *_VALIDATION_OPTIONS):
                    raise ValueError(f"unsupported Field option: {name}")
                options[name] = value
        else:
            raise ValueError(f"unsupported Field metadata: {item!r}")
    return options


def _field_to_parameter(
    field_info: Any, name: str, annotation: Any, path_names: set[str]
) -> Parameter:
    for attr in ("frozen", "exclude"):
        if getattr(field_info, attr, None) is not None:
            raise ValueError(f"unsupported Field option: {attr}")
    kwargs = _field_options(field_info)
    if (
        type(field_info.default).__name__ != "PydanticUndefinedType"
        and field_info.default is not Ellipsis
    ):
        kwargs["default"] = field_info.default
    for attr in (
        "alias",
        "alias_priority",
        "validation_alias",
        "serialization_alias",
        "title",
        "description",
        "examples",
        "json_schema_extra",
        "discriminator",
        "default_factory",
        "validate_default",
    ):
        value = getattr(field_info, attr, None)
        if value is not None:
            kwargs[attr] = value
    if field_info.deprecated:
        kwargs["deprecated"] = True
    effective_alias = kwargs.get("validation_alias") or kwargs.get("alias") or name
    if name in path_names or (
        isinstance(effective_alias, str) and effective_alias in path_names
    ):
        return Path(**kwargs)
    if _scalar(optional(annotation)[0])[0] is not None:
        return Query(**kwargs)
    return Body(**kwargs)


def _is_model_type(tp: Any) -> bool:
    return isinstance(tp, type) and callable(getattr(tp, "model_validate", None))


def _typed_body(annotation: Any) -> bool:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is list:
        return bool(args) and args != (Any,)
    if origin is dict:
        return bool(args) and args != (str, Any)
    return origin in (set, tuple, frozenset, Mapping, Sequence) or (
        isinstance(annotation, type) and hasattr(annotation, "__dataclass_fields__")
    )


def _scalar_union(annotation: Any) -> bool:
    if typing.get_origin(annotation) not in (typing.Union, types.UnionType):
        return False
    return all(
        member is type(None) or _scalar(member)[0] is not None
        for member in typing.get_args(annotation)
    )


def _is_sequence_annotation(annotation: Any) -> bool:
    while typing.get_origin(annotation) is typing.Annotated:
        annotation = typing.get_args(annotation)[0]
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return any(
            _is_sequence_annotation(item) for item in typing.get_args(annotation)
        )
    origin = typing.get_origin(annotation) or annotation
    return origin in (list, set, tuple, frozenset, Sequence)


def _model_aliases(
    name: str, field_info: Any, config: Mapping[str, Any], convert: bool
) -> dict[str, str]:
    from pydantic import AliasChoices

    alias = field_info.validation_alias
    request_name = name.replace("_", "-") if convert else name
    if config.get("validate_by_alias") is False:
        return {name: request_name}
    if isinstance(alias, AliasChoices) and all(
        isinstance(choice, str) for choice in alias.choices
    ):
        aliases = {choice: choice for choice in alias.choices}
    else:
        key = alias if isinstance(alias, str) else field_info.alias or name
        aliases = {key: request_name if key == name else key}
    if config.get("validate_by_name", config.get("populate_by_name")):
        aliases.setdefault(name, request_name)
    return aliases


@dataclass(frozen=True)
class _ParameterField:
    keys: tuple[tuple[str, str], ...]
    sequence: bool

    def read(
        self, grouped: dict[str, list[Any]], source: str, used: set[str]
    ) -> tuple[str, Any] | None:
        for alias, key in self.keys:
            if key not in grouped:
                continue
            used.add(key)
            values = grouped[key]
            if self.sequence:
                return alias, values
            value = values[0 if source == "header" else -1]
            if source != "form" or value != "":
                return alias, value
        return None


def _model_fields(
    model: Any, source: str, convert_underscores: bool, path: str, path_names: set[str]
) -> tuple[list[_ParameterField], dict[str, str]]:
    from pydantic import Json

    config = model.model_config
    field_specs = []
    prop_to_ext = {}
    for field_name, field_info in model.model_fields.items():
        aliases = _model_aliases(field_name, field_info, config, convert_underscores)
        prop_to_ext.update(aliases)
        keys = []
        for alias, ext_key in aliases.items():
            if ext_key in path_names:
                raise ValueError(
                    f"{path}: {source} model field {ext_key!r} conflicts with a path parameter"
                )
            keys.append((alias, ext_key.lower() if source == "header" else ext_key))
        sequence = (
            source != "cookie"
            and _is_sequence_annotation(field_info.annotation)
            and not any(isinstance(item, Json) for item in field_info.metadata)
        )
        field_specs.append(_ParameterField(tuple(keys), sequence))
    return field_specs, prop_to_ext


def _model_data(
    fields: list[_ParameterField],
    pairs: typing.Iterable[tuple[str, Any]],
    source: str,
    ignored: set[str],
) -> tuple[dict[str, Any], bool]:
    grouped: dict[str, list[Any]] = {}
    for key, value in pairs:
        grouped.setdefault(key, []).append(value)

    data: dict[str, Any] = {}
    used = set()
    for spec in fields:
        if item := spec.read(grouped, source, used):
            alias, value = item
            data[alias] = value
    for key, values in grouped.items():
        if key not in used and key not in ignored:
            data[key] = values[0] if len(values) == 1 else values
    return data, bool(used)


def _scalar_sequence_info(annotation: Any) -> dict[str, Any] | None:
    base, _ = optional(annotation)
    while typing.get_origin(base) is typing.Annotated:
        base = typing.get_args(base)[0]
    origin = typing.get_origin(base) or base
    if origin not in (list, set, tuple, frozenset, Sequence):
        return None
    args = typing.get_args(base)
    if not args:
        return {"type": "array", "items": {}}
    if (origin is tuple and len(args) == 2 and args[1] is Ellipsis) or (
        origin is not tuple and len(args) == 1
    ):
        elem = args[0]
    else:
        return None
    if elem is Any:
        return {"type": "array", "items": {}}
    while typing.get_origin(elem) is typing.Annotated:
        elem = typing.get_args(elem)[0]
    prim, _, item_schema = _scalar(elem)
    if prim is None:
        return None
    return {"type": "array", "items": item_schema}


def _is_pydantic_validator(item: Any) -> bool:
    return type(item).__name__ in (
        "AfterValidator",
        "BeforeValidator",
        "PlainValidator",
        "WrapValidator",
    ) and getattr(type(item), "__module__", "").startswith("pydantic")


class _ModelAdapter:
    """Adapter wrapping a Pydantic model or discriminated union for body validation."""

    def __init__(
        self,
        annotation: Any,
        *,
        discriminator: str | None = None,
        strict: bool | None = None,
    ) -> None:
        from pydantic import Field, TypeAdapter

        field_kwargs: dict[str, Any] = {}
        if discriminator is not None:
            field_kwargs["discriminator"] = discriminator
        if strict is not None:
            field_kwargs["strict"] = strict
        target = (
            typing.Annotated[annotation, Field(**field_kwargs)]
            if field_kwargs
            else annotation
        )
        self._adapter = TypeAdapter(target)

    def model_validate(self, value: Any) -> Any:
        return self._adapter.validate_python(value)

    def json_schema(self) -> dict[str, Any]:
        return self._adapter.json_schema(ref_template="#/components/schemas/{model}")


@dataclass(frozen=True)
class _Validators:
    """Pydantic validators on the value and on the whole optional annotation."""

    inner: tuple[Any, ...]
    outer: tuple[Any, ...]

    @property
    def all(self) -> tuple[Any, ...]:
        return self.inner + self.outer

    def apply(self, base: Any, nullable: bool) -> Any:
        if self.inner:
            base = typing.Annotated[(base, *self.inner)]
        if nullable:
            base = typing.Optional[base]  # noqa: UP045
        return typing.Annotated[(base, *self.outer)] if self.outer else base


def _check_option_target(marker: Parameter, annotation: Any) -> None:
    if (
        marker.max_digits is not None or marker.decimal_places is not None
    ) and annotation is not Decimal:
        raise ValueError("max_digits and decimal_places require a Decimal")
    if marker.allow_inf_nan is not None and annotation not in (float, Decimal):
        raise ValueError("allow_inf_nan requires a float or Decimal")
    if marker.fail_fast is not None and not _is_sequence_annotation(annotation):
        raise ValueError("fail_fast requires a sequence")
    if marker.union_mode is not None and typing.get_origin(annotation) not in (
        typing.Union,
        types.UnionType,
    ):
        raise ValueError("union_mode requires a union")


def _parameter_adapter(marker: Parameter, annotation: Any, validators: _Validators):
    from pydantic import Field, TypeAdapter

    base, nullable = optional(annotation)
    _check_option_target(marker, base)
    options = {}
    for key in (
        "ge",
        "gt",
        "le",
        "lt",
        "multiple_of",
        "strict",
        "pattern",
        "discriminator",
        "max_digits",
        "decimal_places",
        "allow_inf_nan",
        "union_mode",
        "fail_fast",
    ):
        if (value := getattr(marker, key)) is not None:
            options[key] = value
    if options:
        base = typing.Annotated[base, Field(**options)]
    target = validators.apply(base, nullable)
    lengths = {
        name: getattr(marker, name)
        for name in ("min_length", "max_length")
        if getattr(marker, name) is not None
    }
    if lengths:
        target = typing.Annotated[target, Field(**lengths)]
    return TypeAdapter(target)


def _functional_body_model(
    annotation, marker, validators, nullable, constraint, is_container
):
    from pydantic import AfterValidator, BeforeValidator, Field

    if marker is not None and marker.discriminator is not None:
        annotation = typing.Annotated[
            annotation, Field(discriminator=marker.discriminator)
        ]
    if marker is not None and marker.strict:
        annotation = typing.Annotated[annotation, Field(strict=True)]
    if constraint is None:
        return _ModelAdapter(validators.apply(annotation, nullable))
    if is_container:
        # A PlainValidator or WrapValidator can replace inner validation.
        target = validators.apply(annotation, nullable)
        return _ModelAdapter(typing.Annotated[target, AfterValidator(constraint)])
    if any(
        type(item).__name__ in ("PlainValidator", "WrapValidator")
        for item in validators.all
    ):
        # A replacement can return a model with no length; check its JSON input.
        target = validators.apply(annotation, nullable)
        return _ModelAdapter(typing.Annotated[target, BeforeValidator(constraint)])
    target = typing.Annotated[annotation, BeforeValidator(constraint)]
    return _ModelAdapter(validators.apply(target, nullable))


def _annotated(annotation: Any) -> tuple[Any, Any, _Validators]:
    markers: list[Any] = []

    def unwrap(target):
        validators = []
        while typing.get_origin(target) is typing.Annotated:
            target, *extras = typing.get_args(target)
            layer = []
            for item in extras:
                if isinstance(item, (Parameter, Depends)) or _is_field_info(item):
                    markers.append(item)
                elif _is_pydantic_validator(item):
                    layer.append(item)
                else:
                    raise ValueError(
                        "unsupported Annotated metadata; use Bessemer parameter markers"
                    )
            validators = layer + validators
        return target, tuple(validators)

    annotation, outer = unwrap(annotation)
    inner, is_opt = optional(annotation)
    nested = ()
    if is_opt and typing.get_origin(inner) is typing.Annotated:
        inner, nested = unwrap(inner)
        annotation = inner | None
    if len(markers) > 1:
        raise ValueError("an input may declare only one parameter or dependency marker")
    return annotation, markers[0] if markers else None, _Validators(nested, outer)


def _default_scope(call: Callable[..., Any]) -> str:
    return (
        "request"
        if _callable_kind(call) in {"generator", "async_generator"}
        else "default"
    )


def _callable_kind(call: Callable[..., Any]) -> str:
    # Callable instances require inspecting __call__ rather than their class.
    target = call
    if (
        not inspect.isfunction(call)
        and not inspect.ismethod(call)
        and not inspect.isclass(call)
        and not isinstance(call, functools.partial)
    ):
        target = call.__call__
    if inspect.isasyncgenfunction(target):
        return "async_generator"
    if inspect.isgeneratorfunction(target):
        return "generator"
    return "async" if inspect.iscoroutinefunction(target) else "sync"


def _callable_hints(call: Callable[..., Any]) -> dict[str, Any]:
    target = call
    while isinstance(target, functools.partial):
        target = target.func
    if inspect.isclass(target):
        target = target.__init__
    elif not inspect.isfunction(target) and not inspect.ismethod(target):
        target = target.__call__
    return typing.get_type_hints(target, include_extras=True)


def _enum_input(annotation):
    members = list(annotation)
    if not members:
        raise ValueError("Enum inputs must have at least one value")
    value_type = type(members[0].value)
    if value_type not in _SCALARS or any(
        type(item.value) is not value_type for item in members
    ):
        raise ValueError("Enum input values must have one supported scalar type")
    primitive, _, schema = _scalar(value_type)
    return primitive, annotation, dict(schema, enum=[item.value for item in members])


def _literal_input(annotation):
    values = typing.get_args(annotation)
    if (
        not values
        or type(values[0]) not in _SCALARS
        or any(type(value) is not type(values[0]) for value in values)
    ):
        raise ValueError("Literal inputs must have values of one supported scalar type")
    primitive, _, schema = _scalar(type(values[0]))

    def validate_literal(value: Any) -> Any:
        if value not in values or type(value) is not type(values[0]):
            raise ValueError("Input should be one of the declared literal values")
        return value

    return primitive, validate_literal, dict(schema, enum=list(values))


def _adapted_scalar(annotation):
    from pydantic import TypeAdapter

    adapter = TypeAdapter(annotation)
    if annotation is timedelta:
        schema = {"type": "string", "format": "duration"}
    elif annotation is Decimal:
        schema = {"anyOf": [{"type": "number"}, {"type": "string"}]}
    else:
        schema = adapter.json_schema()
    return "str", adapter.validate_python, schema


def _formatted_scalar(annotation):
    formats = {UUID: "uuid", datetime: "date-time", date: "date", time: "time"}
    constructor = UUID if annotation is UUID else annotation.fromisoformat

    def convert(value):
        return value if isinstance(value, annotation) else constructor(value)

    return "str", convert, {"type": "string", "format": formats[annotation]}


def _scalar(
    annotation: Any,
) -> tuple[str | None, Callable[[Any], Any] | None, dict[str, Any]]:
    try:
        primitive = _SCALARS.get(annotation)
    except TypeError:
        primitive = None
    if primitive is not None:
        schema_types = {
            "str": "string",
            "int": "integer",
            "float": "number",
            "bool": "boolean",
        }
        return primitive, None, {"type": schema_types[primitive]}
    if annotation is Any:
        return "str", None, {}
    if annotation in (UUID, datetime, date, time):
        return _formatted_scalar(annotation)
    if annotation in (timedelta, Decimal) or _scalar_union(annotation):
        return _adapted_scalar(annotation)
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return _enum_input(annotation)
    if typing.get_origin(annotation) is typing.Literal:
        return _literal_input(annotation)
    if (
        isinstance(annotation, type)
        and hasattr(annotation, "__get_pydantic_core_schema__")
        and not _is_model_type(annotation)
        and not _typed_body(annotation)
    ):
        # EmailStr, URL and IP types provide their own validation rules.
        # A schema hook alone does not imply a scalar (e.g. an object).
        result = _adapted_scalar(annotation)
        if result[2].get("type") in ("string", "integer", "number", "boolean"):
            return result
    return None, None, {}


def _json_value(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        value = value.value
    if isinstance(value, (date, datetime, time)):
        value = value.isoformat()
    elif isinstance(value, timedelta):
        value = value.total_seconds()
    elif isinstance(value, (UUID, Decimal)):
        value = str(value)
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError) as error:
        raise ValueError(
            "defaults and schema metadata must be JSON-compatible"
        ) from error


def _constraints(
    marker: Parameter | None, primitive: str, schema: dict[str, Any]
) -> tuple[dict[str, Any], Callable[[Any], Any] | None]:
    if marker is None:
        return {}, None
    constraints = {}
    for name in ("ge", "gt", "le", "lt"):
        value = getattr(marker, name)
        if value is not None:
            if (
                primitive not in {"int", "float"}
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} constraints require finite numeric inputs")
            constraints[name] = value
            schema[
                {
                    "ge": "minimum",
                    "gt": "exclusiveMinimum",
                    "le": "maximum",
                    "lt": "exclusiveMaximum",
                }[name]
            ] = value
    multiple_of_validator = None
    if marker.multiple_of is not None:
        value = marker.multiple_of
        if (
            primitive not in {"int", "float"}
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(
                "multiple_of constraints require positive finite numeric inputs"
            )
        constraints["multiple_of"] = value
        schema["multipleOf"] = value
        try:
            from pydantic_core import SchemaValidator

            multiple_of_validator = SchemaValidator(
                {
                    "type": "float" if primitive == "float" else "int",
                    "multiple_of": value,
                }
            )
        except ImportError:
            pass
    for name in ("min_length", "max_length"):
        value = getattr(marker, name)
        if value is not None:
            if primitive not in {"str", "json"} or type(value) is not int or value < 0:
                raise ValueError(
                    f"{name} constraints require nonnegative lengths on strings or JSON bodies"
                )
            constraints[name] = value
            if primitive == "str":
                schema["minLength" if name == "min_length" else "maxLength"] = value
            elif schema.get("type") == "array":
                schema["minItems" if name == "min_length" else "maxItems"] = value
            elif schema.get("type") == "object":
                schema["minProperties" if name == "min_length" else "maxProperties"] = (
                    value
                )
    lower = [
        (constraints[name], name == "gt")
        for name in ("ge", "gt")
        if name in constraints
    ]
    upper = [
        (constraints[name], name == "lt")
        for name in ("le", "lt")
        if name in constraints
    ]
    if lower and upper:
        minimum = max(value for value, _ in lower)
        maximum = min(value for value, _ in upper)
        exclusive = any(strict and value == minimum for value, strict in lower) or any(
            strict and value == maximum for value, strict in upper
        )
        if minimum > maximum or minimum == maximum and exclusive:
            raise ValueError("numeric constraints describe an empty range")
    if (
        "min_length" in constraints
        and "max_length" in constraints
        and constraints["min_length"] > constraints["max_length"]
    ):
        raise ValueError("minimum length cannot exceed maximum length")
    pattern = None
    if marker.pattern is not None:
        if primitive != "str" or not isinstance(marker.pattern, str):
            raise ValueError("pattern requires a string input and regular expression")
        try:
            from pydantic_core import SchemaValidator
        except ImportError as error:
            raise ValueError(
                "pattern constraints require the optional Pydantic v2 dependency"
            ) from error
        try:
            pattern = SchemaValidator({"type": "str", "pattern": marker.pattern})
        except Exception as error:
            raise ValueError(
                "invalid or unsupported input regular expression"
            ) from error
        schema["pattern"] = marker.pattern
        # pydantic-core's Rust regex engine avoids backtracking expressions
        # allowing untrusted request input to block the Python event loop.
    if not constraints and pattern is None:
        return {}, None

    def validate(value: Any) -> Any:
        if value is None:
            return value
        for name, limit in constraints.items():
            if name == "ge" and value < limit or name == "gt" and value <= limit:
                raise ValueError("Input is below its allowed minimum")
            if name == "le" and value > limit or name == "lt" and value >= limit:
                raise ValueError("Input exceeds its allowed maximum")
            if name == "multiple_of":
                if multiple_of_validator is not None:
                    multiple_of_validator.validate_python(value)
                elif value % limit != 0:
                    raise ValueError(f"Input should be a multiple of {limit}")
            if name in {"min_length", "max_length"} and not isinstance(value, Sized):
                raise ValueError("Input has no length")
            if name == "min_length" and len(value) < limit:
                raise ValueError("Input is shorter than its minimum length")
            if name == "max_length" and len(value) > limit:
                raise ValueError("Input exceeds its maximum length")
        if pattern is not None:
            return pattern.validate_python(value)
        return value

    return constraints, validate


# Sources whose scalar values the native invoker passes straight to handlers.
_NATIVE_SCALAR_SOURCES = frozenset({"path", "query", "header", "cookie"})


def _merge_validators(
    first: Callable | None, second: Callable | None, nullable: bool
) -> Callable | None:
    if first is None and second is None:
        return None

    def validate(value: Any) -> Any:
        if nullable and value is None:
            return None
        if first is not None:
            value = first(value)
        return second(value) if second is not None else value

    return validate


@dataclass(frozen=True)
class _UnboundInput:
    name: str
    annotation: Any
    marker: Parameter | None
    default: Any
    validators: _Validators


def _input_alias(path, name, marker):
    alias = getattr(marker, "validation_alias", None)
    if alias is None:
        alias = getattr(marker, "alias", None)
    if alias is None:
        alias = name
        if isinstance(marker, Header) and marker.convert_underscores:
            alias = name.replace("_", "-")
    if not isinstance(alias, str) or not alias or any(c in alias for c in "\r\n\x00"):
        raise ValueError(
            f"{path}: parameter aliases must be nonempty strings without control characters"
        )
    if isinstance(marker, Header):
        if type(marker.convert_underscores) is not bool:
            raise TypeError("Header convert_underscores must be a boolean")
        alias = alias.lower()
    if isinstance(marker, (Header, Cookie)) and not re.fullmatch(
        r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", alias
    ):
        kind = (
            "Header aliases must be valid ASCII HTTP field names"
            if isinstance(marker, Header)
            else "Cookie aliases must be valid ASCII cookie names"
        )
        raise ValueError(f"{path}: {kind}")
    return alias


def _input_default(path, marker, default):
    declared = getattr(marker, "default", UNSET)
    if declared is not UNSET and declared is not Ellipsis:
        if default is not _MISSING:
            raise ValueError(f"{path}: input default was declared twice")
        default = declared
    if default is Ellipsis:
        default = _MISSING
    if getattr(marker, "default_factory", None) is not None and default is not _MISSING:
        raise ValueError(f"{path}: input default was declared twice")
    return default


def _typed_default(annotation, value):
    if annotation is float:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        )
    if typing.get_origin(annotation) is typing.Literal:
        return any(
            type(value) is type(item) and value == item
            for item in typing.get_args(annotation)
        )
    if annotation in _SCALARS:
        return type(value) is annotation
    return annotation is Any or isinstance(value, annotation)


def _raw_validator(inner, factory, default, strict):
    def validate(value):
        if value is None:
            if factory is None and strict is None:
                return default
            value = factory() if factory is not None else default
        elif strict is not None:
            value = strict.validate_python(value)
        return inner(value) if inner is not None else value

    return validate


def _with_factory(inner, factory):
    def validate(value):
        if value is None:
            value = factory()
        return inner(value) if inner is not None else value

    return validate


def _describe_input(parameter, marker, default=UNSET):
    if marker is None:
        return
    if marker.description is not None:
        if not isinstance(marker.description, str):
            raise ValueError("parameter descriptions must be strings")
        parameter["description"] = marker.description
    if type(marker.deprecated) is not bool:
        raise TypeError("parameter deprecated must be a boolean")
    if marker.deprecated:
        parameter["deprecated"] = True
    _openapi_metadata(marker, parameter, openapi_default=default)


def _check_sequence_marker(path, marker, base_type):
    _check_option_target(marker, base_type)
    for option in ("ge", "gt", "le", "lt", "multiple_of", "pattern", "discriminator"):
        if getattr(marker, option) is not None:
            raise ValueError(
                f"{path}: {option} is not supported on sequence {marker.source} parameters"
            )
    for name in ("min_length", "max_length"):
        limit = getattr(marker, name)
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError(f"{name} must be a nonnegative integer")
    if (
        marker.min_length is not None
        and marker.max_length is not None
        and marker.min_length > marker.max_length
    ):
        raise ValueError("minimum length cannot exceed maximum length")


def _sequence_schema(annotation, marker, nullable):
    base_schema = _scalar_sequence_info(annotation)
    assert base_schema is not None
    schema = dict(base_schema)
    if marker.min_length is not None:
        schema["minItems"] = marker.min_length
    if marker.max_length is not None:
        schema["maxItems"] = marker.max_length
    return {"anyOf": [schema, {"type": "null"}]} if nullable else schema


def _sequence_default(default):
    if default is _MISSING or default is None:
        return None
    if isinstance(default, (set, frozenset, tuple)):
        default = list(default)
    return _json_value(default)


def _sequence_validator(base, marker, validators):
    from pydantic import Field, TypeAdapter

    if marker.fail_fast is not None:
        base = typing.Annotated[base, Field(fail_fast=marker.fail_fast)]
    target = typing.Annotated[(base, *validators)] if validators else base
    adapter = TypeAdapter(target)

    def validate(value):
        result = adapter.validate_python(value)
        if marker.min_length is not None and len(result) < marker.min_length:
            raise ValueError("Input is shorter than its minimum length")
        if marker.max_length is not None and len(result) > marker.max_length:
            raise ValueError("Input exceeds its maximum length")
        return result

    return validate


def _missing_sequence(marker, alias, required, default):
    if required:
        from .request import RequestValidationError

        raise RequestValidationError(
            [
                {
                    "type": "missing",
                    "loc": [marker.source, alias],
                    "msg": "Field required",
                }
            ]
        )
    if marker.default_factory is not None:
        return marker.default_factory()
    return copy.deepcopy(default)


def _sequence_extractor(marker, alias, required, default, nullable, validate):
    from .request import Request, RequestValidationError

    source = marker.source
    validate_default = marker.validate_default
    if validate_default is None:
        validate_default = marker.default_factory is not None

    async def extract(request: Request) -> Any:
        params = request.query_params if source == "query" else request.headers
        value = params.getlist(alias)
        if not value:
            value = _missing_sequence(marker, alias, required, default)
            if not validate_default or (nullable and value is None):
                return value
        try:
            return validate(value)
        except (ValueError, TypeError) as error:
            from .worker import Worker

            raise RequestValidationError(
                Worker._details(error, [source, alias], "Invalid request input")
            ) from error

    return extract


class _InputCompiler:
    """Compile one argument. Only its validators and declaration survive startup."""

    def __init__(
        self, route, name, key, annotation, marker, default, owner, validators
    ):
        self.route = route
        self.path = route.path
        self.name = name
        self.key = key
        self.marker = marker
        self.validators = validators
        self.owner = owner
        self.arguments = (name, key, annotation, marker, default, owner, validators)
        self.annotation, self.nullable = optional(annotation)
        self.default = default
        self.factory = getattr(marker, "default_factory", None)

    def compile(self):
        if self._file() or self._form_sequence():
            return
        self._classify()
        self.alias = _input_alias(self.path, self.name, self.marker)
        self.default = _input_default(self.path, self.marker, self.default)
        self.required = self.default is _MISSING and self.factory is None
        self._check_source()
        if self.source == "body" and self._defer_body():
            return
        if self.marker is not None and any(
            getattr(self.marker, option) is not None for option in _VALIDATION_OPTIONS
        ):
            self.route._validated_input(
                self.key,
                self.alias,
                self.arguments[2],
                self.marker,
                self.validators,
                self.default,
                self.required,
            )
            return
        self._configure_validators()
        if self.source == "body":
            self._body()
        self._check_default()
        self._compile_validator()
        self._declare()

    def _form_sequence(self):
        if (
            not isinstance(self.marker, Form)
            or _scalar_sequence_info(self.annotation) is None
        ):
            return False
        if self.name in self.route.path_names:
            raise ValueError(
                f"{self.path}: a path placeholder cannot be extracted from another source"
            )
        self.route._use_form()
        _check_sequence_marker(self.path, self.marker, self.annotation)
        alias = _input_alias(self.path, self.name, self.marker)
        default = _input_default(self.path, self.marker, self.default)
        if default is None and not self.nullable:
            raise ValueError(
                f"{self.path}: a None default requires an optional annotation"
            )
        self.route._validated_input(
            self.key,
            alias,
            self.arguments[2],
            self.marker,
            self.validators,
            default,
            default is _MISSING and self.factory is None,
            many=True,
        )
        return True

    def _file(self):
        from .request import UploadFile

        inner = self.annotation
        many = typing.get_origin(inner) is list and len(typing.get_args(inner)) == 1
        if many:
            inner = typing.get_args(inner)[0]
            if typing.get_origin(inner) is typing.Annotated:
                inner, nested, _ = _annotated(inner)
                if nested is not None:
                    raise ValueError(
                        "an input may declare only one parameter or dependency marker"
                    )
        if inner is UploadFile or (isinstance(self.marker, File) and inner is bytes):
            self.route.file_input(
                self.name,
                self.key,
                inner,
                many,
                self.nullable,
                self.marker,
                self.default,
                self.validators.all,
                self.annotation,
            )
            return True
        if isinstance(self.marker, File):
            raise ValueError(  # noqa: TRY004 -- Declaration errors are ValueErrors.
                f"{self.path}: File parameters must be UploadFile, bytes or a list of either"
            )
        return False

    def _classify(self):
        annotation = self.annotation
        if self.marker is not None and not isinstance(self.marker, Parameter):
            raise ValueError(f"{self.path}: unsupported parameter metadata")
        self.primitive, self.converter, self.schema = _scalar(annotation)
        self.model = _is_model_type(annotation)
        explicit_body = isinstance(self.marker, Body)
        if explicit_body and (annotation is Any or _scalar_union(annotation)):
            self.primitive, self.converter = None, None
        self.typed_body = (
            _typed_body(annotation)
            or (
                self.primitive is None
                and typing.get_origin(annotation) in (typing.Union, types.UnionType)
            )
            or (explicit_body and annotation is Any)
        )
        self.container = (typing.get_origin(annotation) or annotation) in (dict, list)
        if not (self.primitive or self.typed_body or self.model or self.container):
            raise ValueError(
                f"{self.path}: parameter {self.name!r} needs a supported scalar, dict, list or Pydantic model annotation"
            )
        self.source = self._source()

    def _source(self):
        if self.marker is not None:
            return self.marker.source
        if self.name in self.route.path_names:
            return "path"
        return "query" if self.primitive is not None else "body"

    def _check_path(self):
        if self.source == "path":
            if (
                self.alias not in self.route.path_names
                or self.primitive is None
                or self.nullable
            ):
                raise ValueError(
                    f"{self.path}: path parameters must name a declared non-null scalar placeholder"
                )
            if not self.required:
                raise ValueError(
                    f"{self.path}: path parameters must be required non-null scalars"
                )
            self.route.found_path_names.add(self.alias)
        elif self.name in self.route.path_names and self.marker is not None:
            raise ValueError(
                f"{self.path}: a path placeholder cannot be extracted from another source"
            )

    def _check_source(self):
        self._check_path()
        if self.source != "body" and self.primitive is None:
            raise ValueError(
                f"{self.path}: models and containers must be JSON body inputs"
            )
        if getattr(self.marker, "discriminator", None) is not None and not (
            self.source == "body" and (self.model or self.typed_body)
        ):
            raise ValueError(
                f"{self.path}: discriminator requires a JSON body model or union"
            )
        if self.source == "form":
            self.route._use_form()
        if self.annotation is Any and (self.default is None or self.source == "body"):
            self.nullable = True

    def _defer_body(self):
        route = self.route
        if route.form_used:
            raise ValueError(
                f"{self.path}: a route cannot read both a JSON body and form fields"
            )
        if route.body_compiled:
            route.body_owner = (self.owner, self.name)
            return False
        route.body_owner = route.body_owner or (self.owner, self.name)
        annotation = self.arguments[2]
        if self.validators.all:
            annotation = self.validators.apply(self.annotation, self.nullable)
        route.body_inputs.append(
            _BodyInput(
                self.arguments,
                self.name,
                self.key,
                annotation,
                self.marker,
                self.default,
                self.owner,
                self.alias,
                len(route.parameters),
            )
        )
        return True

    def _configure_validators(self):
        self.raw = any(
            type(item).__name__
            in ("BeforeValidator", "PlainValidator", "WrapValidator")
            for item in self.validators.all
        )
        self.strict = (
            self.source != "body"
            and bool(getattr(self.marker, "strict", False))
            and (
                self.primitive != "str"
                or self.annotation in (UUID, date, datetime, time, timedelta, Decimal)
            )
        )
        self.as_string = self.source != "body" and (self.raw or self.strict)
        if not self.validators.all or self.primitive is None:
            return
        from pydantic import Field, TypeAdapter

        target = self.annotation
        if self.marker is not None and self.marker.strict:
            target = typing.Annotated[target, Field(strict=True)]
        self.adapter = TypeAdapter(self.validators.apply(target, self.nullable))
        convert = self.adapter.validate_python
        self.converter = (
            convert
            if self.raw
            else _merge_validators(self.converter, convert, self.nullable)
        )

    def _needs_body_adapter(self):
        return (
            self.typed_body
            or self.model
            and (
                self.validators.all
                or getattr(self.marker, "strict", None) is not None
                or getattr(self.marker, "discriminator", None) is not None
            )
        )

    def _body(self):
        if self._needs_body_adapter():
            self.schema = self._adapt_body()
        else:
            self.schema = annotation_schema(self.annotation)
            if self.model:
                self.route.body_models[self.key] = self.annotation
            elif self.container:
                if not self.raw:
                    self.route.body_containers[self.key] = (
                        typing.get_origin(self.annotation) or self.annotation
                    )
                if self.validators.all:
                    self._adapt_body()
            else:
                self._scalar_body()
        if self.nullable:
            self.route.nullable_body.add(self.key)

    def _adapt_body(self):
        target = self.annotation
        if self.validators.all:
            target = typing.Annotated[(target, *self.validators.all)]
        try:
            adapter = _ModelAdapter(
                target,
                discriminator=getattr(self.marker, "discriminator", None),
                strict=getattr(self.marker, "strict", None),
            )
            self.route.body_models[self.key] = adapter
            return adapter.json_schema()
        except Exception as error:
            raise ValueError(
                f"{self.path}: invalid Pydantic body type: {error}"
            ) from error

    def _scalar_body(self):
        if (
            getattr(self.marker, "strict", False)
            and self.annotation in (UUID, date, datetime, time, timedelta, Decimal)
            and not self.validators.all
        ):
            self.converter = self._strict_adapter().validate_python
        if self.annotation not in (timedelta, Decimal) and not self.raw:
            scalar = {"str": str, "int": int, "float": float, "bool": bool}[
                self.primitive
            ]
            self.route.input_validators[self.key] = _primitive_body_validator(scalar)

    def _strict_adapter(self):
        try:
            from pydantic import Field, TypeAdapter
        except ImportError as error:
            raise ValueError(
                "strict parameter validation requires the optional Pydantic v2 dependency"
            ) from error
        return TypeAdapter(typing.Annotated[self.annotation, Field(strict=True)])

    def _raw_default(self):
        try:
            return self.converter(self.default)
        except Exception:
            if not _typed_default(self.annotation, self.default):
                raise
        after = [v for v in self.validators.all if type(v).__name__ == "AfterValidator"]
        if not after:
            return self.default
        from pydantic import TypeAdapter

        return TypeAdapter(typing.Annotated[(self.annotation, *after)]).validate_python(
            self.default
        )

    def _check_default(self):
        if self.required or self.factory is not None:
            return
        if self.default is None:
            if not self.nullable:
                raise ValueError(
                    f"{self.path}: a None default requires an optional annotation"
                )
            return
        if self.source == "body":
            raise ValueError(f"{self.path}: JSON body defaults must be None")
        try:
            if self.raw and self.converter is not None:
                self.default = self._raw_default()
            elif self.converter is not None:
                self.converter(self.default)
            elif not _typed_default(self.annotation, self.default):
                raise ValueError("Invalid default type")
        except Exception as error:
            raise ValueError(
                f"{self.path}: default for {self.name!r} does not match its annotation"
            ) from error

    def _body_validator(self, check):
        route, key = self.route, self.key
        if self.validators.all and key in route.body_models:
            if self.nullable or check is not None:
                route.body_models[key] = _functional_body_model(
                    self.annotation,
                    self.marker,
                    self.validators,
                    self.nullable,
                    check,
                    self.container,
                )
                check = None
            if self.nullable:
                route.null_validators[key] = route.body_models[key].model_validate
        elif self.validators.all and self.nullable:
            route.null_validators[key] = _merge_validators(
                self.adapter.validate_python, check, False
            )
        return _merge_validators(route.input_validators.get(key), check, self.nullable)

    def _wrap_validator(self, validator):
        if self.as_string:
            adapter = self._strict_adapter() if self.strict and not self.raw else None
            if adapter is not None and self.has_default:
                try:
                    adapter.validate_python(self.default)
                except (TypeError, ValueError) as error:
                    raise ValueError(
                        f"{self.path}: default for {self.name!r} does not match its annotation"
                    ) from error
            return _raw_validator(
                validator,
                self.factory,
                None if self.required else self.default,
                adapter,
            )
        if self.factory is None:
            return validator
        if self.source == "body":
            self.route.null_validators.setdefault(
                self.key, validator or (lambda value: value)
            )
        return _with_factory(validator, self.factory)

    @property
    def has_default(self):
        return not self.required and self.factory is None and self.default is not None

    def _validate_default(self, validator, check):
        if not self.has_default or validator is None:
            return
        try:
            if self.as_string and self.raw:
                if check is not None:
                    check(self.default)
            elif self.strict:
                validator(None)
            else:
                validator(_json_value(self.default))
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"{self.path}: default for {self.name!r} violates its declared constraints"
            ) from error

    def _native_bounds(self):
        return (
            self.constraints
            and "multiple_of" not in self.constraints
            and not self.strict
            and self.factory is None
            and self.converter is None
            and self.marker.pattern is None
            and self.source in _NATIVE_SCALAR_SOURCES
            and self.primitive in {"int", "float", "str"}
        )

    def _compile_validator(self):
        self.constraints, check = _constraints(
            self.marker, self.primitive or "json", self.schema
        )
        validator = self._body_validator(check) if self.source == "body" else check
        before, after = (
            (self.converter, validator) if self.raw else (validator, self.converter)
        )
        validator = self._wrap_validator(
            _merge_validators(before, after, self.nullable)
        )
        self._validate_default(validator, check)
        if validator is not None:
            if self._native_bounds():
                validator.native_constraints = dict(self.constraints)
            self.route.input_validators[self.key] = validator

    def _declare(self):
        schema = self.schema
        if self.nullable:
            schema = _nullable_schema(schema)
        default = (
            None
            if self.required or self.factory is not None
            else _json_value(self.default)
        )
        kind = "json" if self.source == "body" else self.primitive
        parameter = {
            "name": self.key,
            "alias": self.alias,
            "source": self.source,
            "type": "str" if self.as_string else kind,
            "required": self.required,
            "default": None if self.as_string else default,
            "schema": schema,
        }
        if self.constraints:
            parameter["constraints"] = self.constraints
        if self.key in self.route.null_validators:
            parameter["omit_absent"] = True
        documented = (
            default
            if self.as_string and not self.required and self.factory is None
            else UNSET
        )
        _describe_input(parameter, self.marker, documented)
        self.route.parameters.append(parameter)


class _Compiler:
    def __init__(
        self,
        path: str,
        *,
        websocket: bool = False,
        overrides: Mapping[Callable, Callable] | None = None,
    ) -> None:
        self.path = path
        self.websocket = websocket
        self.form_limits: dict[str, int] = {}
        self.overrides = overrides or {}
        self.path_names = set(_PATH_PARAMETER.findall(path))
        self.found_path_names: set[str] = set()
        # Path names an overridden dependency consumed, which its fake need not.
        self.overridden_path_names: set[str] = set()
        self.dependencies: list[CallablePlan] = []
        self.dependency_ids: dict[tuple[Any, ...], int] = {}
        self.scoped_plans: set[int] = set()
        self.cache_ids: dict[tuple[Any, ...], int] = {}
        self.active: set[Any] = set()
        self.parameters: list[dict[str, Any]] = []
        self.openapi_parameters: list[dict[str, Any]] = []
        self.form_models: list[tuple[int, type, bool]] = []
        self.body_adapters: list[tuple[str, Any]] = []
        self.body_models: dict[str, Any] = {}
        self.body_containers: dict[str, type] = {}
        self.nullable_body: set[str] = set()
        self.input_validators: dict[str, Callable] = {}
        self.null_validators: dict[str, Callable] = {}
        self.body_owner: tuple[Any, str] | None = None
        self.body_inputs: list[_BodyInput] = []
        self.body_compiled = False
        self.form_used = False
        self.needs_request = False
        self.needs_principal = False
        self.uses_response = False
        # Security scheme dependencies, as declared (before any override), so
        # the OpenAPI document keeps describing them while tests replace them,
        # each with the Security() scopes required where it was reached.
        self.security: list[tuple[Any, tuple[str, ...]]] = []
        # The Security() scopes of the dependency being compiled.
        self.scopes: tuple[str, ...] = ()

    def _require(self, scheme: Any, scopes: tuple[str, ...]) -> None:
        for index, (seen, required) in enumerate(self.security):
            if seen is scheme:
                self.security[index] = (seen, _merged(required, scopes))
                return
        self.security.append((scheme, scopes))

    def _hints(self, call: Callable) -> dict[str, Any]:
        try:
            return _callable_hints(call)
        except (NameError, TypeError) as error:
            raise ValueError(
                f"cannot resolve type annotations for {self.path}: {error}"
            ) from error

    def _dependency(self, dependency: Depends, annotation: Any = _MISSING) -> int:
        call = annotation if dependency.dependency is None else dependency.dependency
        if call is _MISSING or not callable(call):
            raise ValueError(
                f"{self.path}: Depends requires an explicit callable dependency"
            )
        from .params import Security
        from .security import SecurityBase

        # Application dependencies are shared by every route, so no route's
        # scopes reach them.
        scopes = (
            ()
            if dependency.scope == "app"
            else _merged(self.scopes, dependency.scopes)
            if isinstance(dependency, Security)
            else self.scopes
        )
        if isinstance(call, SecurityBase):
            self._require(call, scopes)
        original = _call_key(call)
        scope = dependency.scope or _default_scope(call)
        target, original_scoped = self._override(call, scope, scopes)
        if _call_key(target) in self.active:
            raise ValueError(f"{self.path}: dependency cycle detected")
        own = isinstance(dependency, Security) and bool(dependency.scopes)
        identity = (original, scope, own)
        for key in (identity + (None,), identity + (scopes,)):
            if key in self.dependency_ids:
                return self.dependency_ids[key]
        outer, self.scopes = self.scopes, scopes
        try:
            plan = self.callable(target, scope)
        finally:
            self.scopes = outer
        scoped = own or isinstance(call, SecurityBase) or original_scoped
        return self._register_plan(plan, identity, scopes, scoped)

    def _override(
        self, call: Callable, scope: str, scopes: tuple[str, ...]
    ) -> tuple[Callable, bool]:
        if not self.overrides:
            return call, False
        try:
            target = self.overrides.get(call, call)
        except TypeError:
            return call, False
        if not callable(target):
            raise TypeError(f"{self.path}: dependency overrides must be callable")
        if target is call:
            return call, False
        return target, self._original_inputs(call, scope, scopes)

    def _uses_scopes(self, plan: CallablePlan) -> bool:
        return any(
            binding.kind == "security_scopes" or binding.dependency in self.scoped_plans
            for binding in plan.bindings
        )

    def _register_plan(self, plan, identity, scopes, scoped) -> int:
        if (
            plan.scope != "function"
            and plan.kind in {"generator", "async_generator"}
            and any(binding.scope == "function" for binding in plan.bindings)
        ):
            from .exceptions import DependencyScopeError

            raise DependencyScopeError(
                f"{self.path}: a request-scoped generator cannot depend on a function-scoped dependency"
            )
        scoped = scoped or self._uses_scopes(plan)
        # A cache hit still visits descendants that explicitly request a fresh call.
        refresh = tuple(
            binding
            for binding in plan.bindings
            if binding.kind == "dependency"
            and (not binding.use_cache or self.dependencies[binding.dependency].refresh)
        )
        if scoped:
            self.scoped_plans.add(plan.id)
        # Calls preserve scope order, but cache identity uses the set of scopes.
        self.dependency_ids[identity + (scopes if scoped else None,)] = plan.id
        original = identity[0]
        cache_key = (original, plan.scope, frozenset(scopes) if scoped else frozenset())
        cache_id = self.cache_ids.setdefault(cache_key, plan.id)
        self.dependencies.append(
            replace(plan, key=original, cache_id=cache_id, refresh=refresh)
        )
        return plan.id

    def _original_inputs(
        self, original: Callable, scope: str, scopes: tuple[str, ...]
    ) -> bool:
        shadow = _Compiler(self.path, websocket=self.websocket)
        shadow.scopes = scopes
        try:
            original_plan = shadow.callable(original, scope)
        except Exception:  # noqa: BLE001 -- The original need not compile.
            return True
        self.overridden_path_names |= shadow.found_path_names
        # Schemes the original reached stay documented while it is replaced.
        for scheme, required in shadow.security:
            self._require(scheme, required)
        return shadow._uses_scopes(original_plan)

    def _param_model(
        self,
        name: str,
        annotation: Any,
        marker: Query | Header | Cookie | Form,
        default: Any,
        f_validators: tuple[Any, ...] = (),
    ) -> int:
        source = marker.source
        model, nullable = optional(annotation)
        self._check_model_default(name, marker, default, nullable)
        self._check_model_marker(marker)
        convert_underscores = isinstance(marker, Header) and marker.convert_underscores
        field_specs, prop_to_ext = _model_fields(
            model, source, convert_underscores, self.path, self.path_names
        )
        schema = model.model_json_schema(
            ref_template="#/components/schemas/{model}", mode="validation"
        )
        if isinstance(marker, Form):
            if marker.include_in_schema:
                self.form_models.append((len(self.openapi_parameters), model, nullable))
                self._document_form_model(
                    name, model.__name__, marker, schema, nullable
                )
        else:
            self._document_model_fields(marker, schema, prop_to_ext, nullable)
        self.needs_request = True
        identity = (
            id(model),
            source,
            nullable,
            convert_underscores,
            tuple(id(v) for v in f_validators),
        )
        if identity in self.dependency_ids:
            return self.dependency_ids[identity]
        extract = self._model_extractor(
            model,
            source,
            nullable,
            field_specs,
            prop_to_ext,
            f_validators,
            self.form_limits,
        )
        plan_id = len(self.dependencies)
        plan = CallablePlan(
            plan_id,
            extract,
            "async",
            (Binding("request", "request"),),
            "request",
        )
        self.dependencies.append(plan)
        self.dependency_ids[identity] = plan_id
        return plan_id

    def _check_model_default(
        self, name: str, marker: Parameter, default: Any, nullable: bool
    ) -> None:
        if marker.default is not UNSET and marker.default is not Ellipsis:
            if default is not _MISSING:
                raise ValueError(f"{self.path}: input default was declared twice")
            default = marker.default
        if default is Ellipsis:
            default = _MISSING
        if (
            (default is not _MISSING and (default is not None or not nullable))
            or (nullable and default is _MISSING)
            or marker.default_factory is not None
        ):
            raise ValueError(
                f"{self.path}: declare defaults on the {marker.source} model's fields, not on {name!r}"
            )

    def _check_model_marker(self, marker: Parameter) -> None:
        disallowed = [
            opt
            for opt in (
                *_VALIDATION_OPTIONS,
                "alias",
                "validation_alias",
                "serialization_alias",
                "description",
                "ge",
                "gt",
                "le",
                "lt",
                "multiple_of",
                "min_length",
                "max_length",
                "pattern",
                "strict",
                "discriminator",
                "title",
                "examples",
                "openapi_examples",
                "json_schema_extra",
            )
            if getattr(marker, opt, None) is not None
        ]
        if disallowed or marker.deprecated:
            raise ValueError(
                f"{self.path}: {type(marker).__name__}() on a Pydantic model only supports include_in_schema; "
                "declare constraints and metadata on the model's fields"
            )
        if isinstance(marker, Form):
            if self.body_owner is not None:
                raise ValueError(
                    f"{self.path}: a route cannot read both a JSON body and form fields"
                )
            self.form_used = True

    def _document_form_model(
        self,
        name: str,
        model_name: str,
        marker: Form,
        model_schema: dict[str, Any],
        optional_model: bool,
    ) -> None:
        defs = model_schema.get("$defs")
        body_schema = {k: v for k, v in model_schema.items() if k != "$defs"}
        ref_schema: dict[str, Any] = {
            "$ref": f"#/components/schemas/{model_name}",
            "$defs": {**(defs or {}), model_name: body_schema},
        }
        self.openapi_parameters.append(
            {
                "name": name,
                "alias": name,
                "source": "body",
                "required": not optional_model and bool(model_schema.get("required")),
                "default": None,
                "schema": ref_schema,
                "openapi": {
                    "media_type": marker.media_type,
                },
            }
        )

    def _document_model_fields(
        self,
        marker: Parameter,
        model_schema: dict[str, Any],
        prop_to_ext: dict[str, str],
        optional_model: bool,
    ) -> None:
        defs = model_schema.get("$defs")
        required_fields = set(model_schema.get("required", ()))
        for prop_name, prop_schema in model_schema.get("properties", {}).items():
            ext_name = prop_to_ext.get(prop_name, prop_name)
            schema_copy = dict(prop_schema)
            if defs:
                schema_copy["$defs"] = defs
            openapi_meta: dict[str, Any] = {}
            if not marker.include_in_schema:
                openapi_meta["include_in_schema"] = False
            if "default" not in prop_schema:
                openapi_meta["default_factory"] = True
            param_entry: dict[str, Any] = {
                "name": ext_name,
                "alias": ext_name,
                "source": marker.source,
                "required": not optional_model and prop_name in required_fields,
                "default": prop_schema.get("default"),
                "schema": schema_copy,
            }
            if "description" in prop_schema:
                param_entry["description"] = prop_schema["description"]
            if prop_schema.get("deprecated"):
                param_entry["deprecated"] = True
            if openapi_meta:
                param_entry["openapi"] = openapi_meta
            self.openapi_parameters.append(param_entry)

    @staticmethod
    def _model_extractor(
        model: Any,
        source: str,
        optional_model: bool,
        field_specs: list[_ParameterField],
        prop_to_ext: dict[str, str],
        f_validators: tuple[Any, ...],
        form_limits: dict[str, int],
    ) -> Callable:
        from .request import Request

        config = model.model_config
        if f_validators:
            from pydantic import TypeAdapter

            validate_model = TypeAdapter(
                typing.Annotated[(model, *f_validators)]
            ).validate_python
        else:
            validate_model = model.model_validate
        val_to_ext = {k: v for k, v in prop_to_ext.items() if k != v}
        ignored_extra = set()
        if source == "header":
            ignored_extra.update(("accept-encoding", "x-request-id"))
            ignored_extra.update(key.lower() for key in val_to_ext)
        use_extras = config.get("extra") in ("allow", "forbid")
        error_aliases = val_to_ext if config.get("loc_by_alias", True) else {}

        async def extract(request: Request) -> Any:
            if source == "form":
                pairs = (await request.form(**form_limits)).multi_items()
            elif source == "query":
                pairs = request.query_params.multi_items()
            elif source == "header":
                pairs = request.headers._items
            else:
                pairs = request.cookies.items()
            data, supplied = _model_data(field_specs, pairs, source, ignored_extra)
            if optional_model and not supplied and not (use_extras and data):
                return None
            try:
                return validate_model(data)
            except (ValueError, TypeError) as error:
                raise _Compiler._model_error(
                    error, source, data, error_aliases
                ) from error

        return extract

    @staticmethod
    def _model_error(
        error: ValueError | TypeError,
        source: str,
        data: dict[str, Any],
        aliases: dict[str, str],
    ) -> ValueError:
        from .request import RequestValidationError
        from .worker import Worker

        location = "body" if source == "form" else source
        details = Worker._details(error, [location], f"Invalid {source} parameters")
        if aliases:
            for item in details:
                loc = item.get("loc")
                if isinstance(loc, list) and len(loc) >= 2 and loc[1] in aliases:
                    loc[1] = aliases[loc[1]]
        return RequestValidationError(details, body=data if source == "form" else None)

    def _sequence_param(
        self,
        name: str,
        annotation: Any,
        marker: Query | Header,
        default: Any,
        f_validators: tuple[Any, ...] = (),
    ) -> int:
        if name in self.path_names:
            raise ValueError(
                f"{self.path}: a path placeholder cannot be extracted from another source"
            )
        alias = _input_alias(self.path, name, marker)
        default = _input_default(self.path, marker, default)
        base_type, nullable = optional(annotation)
        if default is None and not nullable:
            raise ValueError(
                f"{self.path}: a None default requires an optional annotation"
            )
        required = default is _MISSING and marker.default_factory is None
        _check_sequence_marker(self.path, marker, base_type)
        validate = _sequence_validator(base_type, marker, f_validators)
        if (
            marker.validate_default is None
            and default is not _MISSING
            and default is not None
        ):
            try:
                default = validate(default)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    f"{self.path}: default for {name!r} does not match its annotation"
                ) from error
        parameter = {
            "name": name,
            "alias": alias,
            "source": marker.source,
            "required": required,
            "default": _sequence_default(default),
            "schema": _sequence_schema(annotation, marker, nullable),
        }
        _describe_input(parameter, marker)
        self.openapi_parameters.append(parameter)
        self.needs_request = True
        extract = _sequence_extractor(
            marker, alias, required, default, nullable, validate
        )
        plan_id = len(self.dependencies)
        plan = CallablePlan(
            plan_id,
            extract,
            "async",
            (Binding("request", "request"),),
            "request",
        )
        self.dependencies.append(plan)
        return plan_id

    def _response_param(self) -> int:
        from .request import Request
        from .responses import Response

        self.needs_request = True
        self.uses_response = True
        identity = (id(Response), "response_param", ())
        if identity in self.dependency_ids:
            return self.dependency_ids[identity]

        async def extract(request: Request) -> Response:
            resp = getattr(request, "_injected_response", None)
            if resp is None:
                resp = Response()
                resp.status_code = 0
                request._injected_response = resp
            return resp

        plan_id = len(self.dependencies)
        plan = CallablePlan(
            plan_id,
            extract,
            "async",
            (Binding("request", "request"),),
            "request",
        )
        self.dependencies.append(plan)
        self.dependency_ids[identity] = plan_id
        return plan_id

    def _prepare_binding(self, parameter, hints, scope) -> Binding | _UnboundInput:
        name = parameter.name
        if name in ("__bessemer_request__", EMBEDDED_BODY_KEY) or name.startswith(
            "__dependency_"
        ):
            raise ValueError(
                f"{self.path}: parameter name {name!r} uses a reserved framework namespace"
            )
        if parameter.kind not in (
            parameter.POSITIONAL_OR_KEYWORD,
            parameter.KEYWORD_ONLY,
        ):
            raise ValueError(
                f"{self.path}: positional-only and variadic parameters are unsupported"
            )
        annotation, marker, validators = _annotated(hints.get(name, _MISSING))
        default = parameter.default
        if isinstance(default, (Parameter, Depends)) or _is_field_info(default):
            if marker is not None:
                raise ValueError(f"{self.path}: declare input metadata only once")
            marker, default = default, _MISSING
        if _is_field_info(marker):
            marker = _field_to_parameter(marker, name, annotation, self.path_names)
        if isinstance(marker, Depends):
            return self._dependency_binding(
                name, marker, scope, annotation, default, validators
            )
        if annotation is _MISSING:
            annotation = Any
        return self._value_binding(
            _UnboundInput(name, annotation, marker, default, validators), scope
        )

    def _dependency_binding(self, name, marker, scope, annotation, default, validators):
        if validators.all:
            raise ValueError(
                f"{self.path}: dependencies cannot declare Pydantic validators; validate inside the dependency"
            )
        if default is not _MISSING:
            raise ValueError(f"{self.path}: a dependency cannot also declare a default")
        if scope == "app" and marker.scope != "app":
            raise ValueError(
                f"{self.path}: an application dependency cannot depend on a request-scoped dependency"
            )
        return Binding(
            name,
            "dependency",
            dependency=self._dependency(marker, annotation),
            use_cache=marker.use_cache,
            scope=marker.scope,
            concurrency=marker._concurrency,
        )

    def _value_binding(
        self, value: _UnboundInput, scope: str
    ) -> Binding | _UnboundInput:
        from .auth import Principal
        from .request import BackgroundTasks, HTTPConnection, Request, State
        from .responses import Response
        from .security import SecurityScopes
        from .websockets import WebSocket

        annotation, marker = value.annotation, value.marker
        if annotation is HTTPConnection:
            annotation = WebSocket if self.websocket else Request
        if annotation in (
            Request,
            State,
            BackgroundTasks,
            Principal,
            Response,
            SecurityScopes,
            WebSocket,
        ):
            return self._injection(value, annotation, scope)
        if scope == "app":
            raise ValueError(
                f"{self.path}: application dependencies cannot extract request inputs"
            )
        if isinstance(marker, (Query, Header, Cookie, Form)) and _is_model_type(
            optional(annotation)[0]
        ):
            extract = self._param_model
        elif (
            isinstance(marker, (Query, Header))
            and _scalar_sequence_info(annotation) is not None
        ):
            extract = self._sequence_param
        else:
            return value
        identifier = extract(
            value.name, annotation, marker, value.default, value.validators.all
        )
        return Binding(value.name, "dependency", dependency=identifier)

    def _injection(self, value: _UnboundInput, annotation, scope) -> Binding:
        from .auth import Principal
        from .request import Request, State
        from .responses import Response
        from .security import SecurityScopes
        from .websockets import WebSocket

        has_metadata = (
            value.marker is not None
            or value.default is not _MISSING
            or value.validators.all
        )
        if annotation is WebSocket and (not self.websocket or has_metadata):
            raise ValueError(
                f"{self.path}: WebSocket parameters are only injected into WebSocket routes"
            )
        if has_metadata:
            raise ValueError(
                f"{self.path}: injected framework values cannot declare metadata or defaults"
            )
        if scope == "app" and annotation is not State:
            raise ValueError(
                f"{self.path}: application dependencies cannot access request-scoped values"
            )
        if annotation is Response:
            if self.websocket:
                raise ValueError(
                    f"{self.path}: Response parameters are only injected into HTTP routes"
                )
            return Binding(value.name, "dependency", dependency=self._response_param())
        if annotation is SecurityScopes:
            return Binding(value.name, "security_scopes", scopes=self.scopes)
        self.needs_request |= annotation is Request
        self.needs_principal |= annotation is Principal
        kinds = {
            Request: "request",
            State: "state",
            WebSocket: "websocket",
            Principal: "principal",
        }
        return Binding(value.name, kinds.get(annotation, "background_tasks"))

    def callable(
        self, call: Callable, scope: str = "request", *, handler: bool = False
    ) -> CallablePlan:
        call_key = _call_key(call)
        self.active.add(call_key)
        try:
            signature = inspect.signature(call)
            hints = self._hints(call)
            prepared = [
                self._prepare_binding(parameter, hints, scope)
                for parameter in signature.parameters.values()
            ]
            # Compile nested dependencies first so input names use the final node ID.
            node_id = -1 if handler else len(self.dependencies)
            bindings = []
            for item in prepared:
                if isinstance(item, Binding):
                    bindings.append(item)
                    continue
                key = item.name if handler else f"__dependency_{node_id}_{item.name}"
                self.input(
                    item.name,
                    key,
                    item.annotation,
                    item.marker,
                    item.default,
                    call_key,
                    item.validators,
                )
                bindings.append(Binding(item.name, "input", key=key))
            kind = _callable_kind(call)
            inline = (
                call.__dict__.get("_bessemer_inline")
                if inspect.isfunction(call)
                else None
            )
            if (
                kind == "sync"
                and inspect.iscoroutinefunction(inline)
                and getattr(inline, "_bessemer_inline_of", None) is call
            ):
                # A built-in check that never blocks (``require_scope``) runs
                # as its coroutine twin on the event loop, not the pool. Only
                # the function the twin was made for: a wrapper that copied
                # its attributes (``functools.wraps``) has code of its own.
                call, kind = inline, "async"
            if handler and self.websocket and kind in {"generator", "async_generator"}:
                raise ValueError(f"{self.path}: WebSocket route handlers cannot yield")
            return CallablePlan(node_id, call, kind, tuple(bindings), scope, call_key)
        finally:
            self.active.discard(call_key)

    def file_input(
        self,
        name: str,
        key: str,
        inner: Any,
        many: bool,
        nullable: bool,
        marker: Parameter | None,
        default: Any,
        f_validators: tuple[Any, ...],
        annotation: Any,
    ) -> None:
        if marker is not None:
            _check_file_marker(self.path, marker, annotation)
        self._use_form()
        alias = _input_alias(self.path, name, marker)
        default = _input_default(self.path, marker, default)
        required = default is _MISSING
        if not required and (default is not None or not nullable):
            raise ValueError(
                f"{self.path}: optional file parameters need an Optional annotation and a None default"
            )
        raw = inner is bytes
        self.input_validators[key] = _file_input_validator(
            raw, many, annotation, marker, f_validators
        )
        parameter: dict[str, Any] = {
            "name": key,
            "alias": alias,
            "source": "file",
            "type": "bytes" if raw else "upload",
            "many": many,
            "required": required,
            "default": None,
            "schema": _file_schema(many, nullable),
        }
        _describe_input(parameter, marker)
        self.parameters.append(parameter)

    def _validated_input(
        self,
        key,
        alias,
        annotation,
        marker,
        validators,
        default,
        required,
        *,
        many=False,
    ) -> None:
        try:
            adapter = _parameter_adapter(marker, annotation, validators)
            schema = adapter.json_schema(ref_template="#/components/schemas/{model}")
        except Exception as error:
            raise ValueError(
                f"{self.path}: invalid validation options on {alias!r}: {error}"
            ) from error
        factory = marker.default_factory
        is_body = marker.source == "body"

        def validate(value):
            if value is None and not required:
                value = factory() if factory is not None else copy.deepcopy(default)
                if not marker.validate_default:
                    return value
            return adapter.validate_python(value)

        self.input_validators[key] = validate
        parameter = {
            "name": key,
            "alias": alias,
            "source": marker.source,
            "type": "json" if is_body else "str",
            "required": required,
            "default": None,
            "schema": schema,
        }
        if is_body:
            self.body_adapters.append((key, adapter))
            parameter["body_adapter"] = True
            parameter["omit_absent"] = True
            self.null_validators[key] = adapter.validate_python
        if many:
            parameter["many"] = True
        documented = UNSET if required or factory is not None else _json_value(default)
        _describe_input(parameter, marker, documented)
        self.parameters.append(parameter)

    def _use_form(self):
        if self.body_owner is not None:
            raise ValueError(
                f"{self.path}: a route cannot read both a JSON body and form fields"
            )
        self.form_used = True

    def input(self, name, key, annotation, marker, default, owner, validators) -> None:
        _InputCompiler(
            self, name, key, annotation, marker, default, owner, validators
        ).compile()

    def compile_body(self, name: str) -> tuple | None:
        """Compile the body inputs, once all of them are known.

        One body input (bound once, or by the same parameter more than once)
        keeps the plain body path. Several, or an embedded one, are each read
        from their own key of one JSON object, as in FastAPI.
        """
        inputs, self.body_inputs = self.body_inputs, []
        self.body_compiled = True
        if not inputs:
            return None
        if len({(item.owner, item.name) for item in inputs}) == 1 and not any(
            isinstance(item.marker, Body) and item.marker.embed for item in inputs
        ):
            for index, item in enumerate(inputs):
                self.input(*item.arguments)
                # Keep the declaration order the native runtime checks in.
                self.parameters.insert(item.position + index, self.parameters.pop())
            return None
        return self._embedded_body(inputs, name)

    def _embedded_fields(self, inputs):
        fields = {}
        declared = {}
        keys = []
        required = False
        media_type = None
        for item in inputs:
            if item.alias in declared:
                first, attribute = declared[item.alias]
                if (first.annotation, first.marker, first.default) != (
                    item.annotation,
                    item.marker,
                    item.default,
                ):
                    raise ValueError(
                        f"{self.path}: body parameters named {item.alias!r} conflict"
                    )
            else:
                attribute = _embedded_attribute(item.name, fields)
                field = _embedded_field(self.path, item, attribute)
                required |= field.is_required()
                fields[attribute] = (item.annotation, field)
                declared[item.alias] = (item, attribute)
                media = getattr(item.marker, "media_type", Body.media_type)
                if media_type is None and media != Body.media_type:
                    media_type = media
            keys.append((attribute, item.key))
        return fields, tuple(declared), tuple(keys), required, media_type

    def _embedded_body(self, inputs: list[_BodyInput], name: str) -> tuple:
        try:
            from pydantic import create_model
        except ImportError as error:
            raise ValueError(
                f"{self.path}: embedded or several body parameters require the"
                " optional Pydantic v2 dependency"
            ) from error
        fields, aliases, keys, required, media_type = self._embedded_fields(inputs)
        title = "Body_" + (re.sub(r"[^a-zA-Z0-9_]", "_", name) or "body")
        try:
            model = create_model(title, **fields)
            schema = annotation_schema(model)
        except Exception as error:
            raise ValueError(
                f"{self.path}: invalid body parameters: {error}"
            ) from error
        parameter: dict[str, Any] = {
            "name": EMBEDDED_BODY_KEY,
            "alias": EMBEDDED_BODY_KEY,
            "source": "body",
            "type": "json",
            # Missing fields are reported one by one, under their own names.
            "required": False,
            "default": None,
            "schema": schema,
            "embedded": {"required": required},
        }
        if media_type is not None:
            parameter["openapi"] = {"media_type": media_type}
        self.parameters.insert(inputs[0].position, parameter)
        return EMBEDDED_BODY_KEY, model, aliases, keys


def _openapi_metadata(
    marker: Parameter,
    parameter: dict[str, Any],
    *,
    openapi_default: Any = UNSET,
) -> None:
    """Record a marker's documentation-only options for the OpenAPI builder.

    The native runtime reads only the keys it needs, so these never reach a
    request path.
    """
    metadata: dict[str, Any] = {}
    for option in (
        "title",
        "examples",
        "openapi_examples",
        "json_schema_extra",
    ):
        value = getattr(marker, option)
        if value is not None:
            metadata[option] = value
    if not marker.include_in_schema:
        metadata["include_in_schema"] = False
    if marker.default_factory is not None:
        metadata["default_factory"] = True
    if openapi_default is not UNSET:
        metadata["openapi_default"] = openapi_default
    media_type = getattr(marker, "media_type", None)
    if media_type is not None and type(marker).media_type != media_type:
        metadata["media_type"] = media_type
    if metadata:
        parameter["openapi"] = metadata


def _embedded_attribute(name, fields):
    from pydantic import BaseModel

    if (
        name.isidentifier()
        and not name.startswith(("_", "model_"))
        and not hasattr(BaseModel, name)
        and name not in fields
    ):
        return name
    number = len(fields)
    while f"field_{number}" in fields:
        number += 1
    return f"field_{number}"


_EMBEDDED_CONSTRAINTS = (
    "ge",
    "gt",
    "le",
    "lt",
    "multiple_of",
    "min_length",
    "max_length",
    "pattern",
)


def _check_embedded_marker(path, item, marker):
    if marker.openapi_examples is not None or not marker.include_in_schema:
        raise ValueError(
            f"{path}: embedded body parameters do not support"
            " openapi_examples or include_in_schema=False"
        )
    # Use the declared annotation before functional validators were applied.
    base = optional(item.arguments[2])[0]
    _check_option_target(marker, base)
    if not any(getattr(marker, option) is not None for option in _EMBEDDED_CONSTRAINTS):
        return
    primitive = {int: "int", float: "float", str: "str"}.get(base)
    if primitive is None:
        raise ValueError(
            f"{path}: constraints on embedded body parameter"
            f" {item.alias!r} apply to int, float and str only;"
            " validate other types in a model"
        )
    try:
        _constraints(marker, primitive, {})
    except ValueError as error:
        raise ValueError(
            f"{path}: embedded body parameter {item.alias!r}: {error}"
        ) from error


def _embedded_field(path, item, attribute):
    from pydantic import Field

    options = {}
    if attribute != item.name:
        options["title"] = item.name.replace("_", " ").title()
    if item.alias != attribute:
        options["alias"] = item.alias
    marker = item.marker
    if marker is not None:
        _check_embedded_marker(path, item, marker)
        for option in (
            *_EMBEDDED_CONSTRAINTS, "strict", "discriminator", "validation_alias",
            "serialization_alias", "title", "description", "examples",
            "json_schema_extra", "alias_priority", *_VALIDATION_OPTIONS,
        ):  # fmt: skip
            value = getattr(marker, option)
            if value is not None:
                options[option] = value
        if marker.deprecated:
            options["deprecated"] = True
        if marker.default_factory is not None:
            return Field(default_factory=marker.default_factory, **options)
    default = ... if item.default is _MISSING else item.default
    return Field(default, **options)


def _check_file_marker(path, marker, annotation):
    if not isinstance(marker, File):
        raise ValueError(  # noqa: TRY004 -- Declaration errors are ValueErrors.
            f"{path}: UploadFile parameters must use File() or no marker"
        )
    _check_option_target(marker, annotation)
    unsupported = (
        "ge",
        "gt",
        "le",
        "lt",
        "multiple_of",
        "min_length",
        "max_length",
        "pattern",
        "strict",
        "discriminator",
        "default_factory",
    )
    constrained = [field for field in unsupported if getattr(marker, field) is not None]
    if constrained:
        raise ValueError(
            f"{path}: File() does not support {', '.join(constrained)}; "
            "bound upload sizes with max_body_size"
        )


def _file_input_validator(raw, many, annotation, marker, validators):
    validate = _file_validator(raw, many)
    fail_fast = getattr(marker, "fail_fast", None)
    nested = (
        many and typing.get_origin(typing.get_args(annotation)[0]) is typing.Annotated
    )
    if not (fail_fast is not None or validators or nested):
        return validate
    from pydantic import ConfigDict, Field, TypeAdapter

    if fail_fast is not None:
        annotation = typing.Annotated[annotation, Field(fail_fast=fail_fast)]
    if validators:
        annotation = typing.Annotated[(annotation, *validators)]
    adapter = TypeAdapter(annotation, config=ConfigDict(arbitrary_types_allowed=True))
    return _merge_validators(validate, adapter.validate_python, nullable=True)


def _file_schema(many: bool, nullable: bool) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "string",
        "contentMediaType": "application/octet-stream",
    }
    if many:
        schema = {"type": "array", "items": schema}
    if nullable:
        schema = {"anyOf": [schema, {"type": "null"}]}
    return schema


def _file_validator(raw: bool, many: bool) -> Callable[[Any], Any]:
    from .request import _upload

    convert = (lambda value: value) if raw else _upload

    def validate(value: Any) -> Any:
        if value is None:
            return None
        return [convert(item) for item in value] if many else convert(value)

    return validate


def compile_inputs(
    call: Callable,
    path: str,
    dependencies: tuple[Depends, ...] = (),
    *,
    websocket: bool = False,
    overrides: Mapping[Callable, Callable] | None = None,
    form_limits: dict[str, int] | None = None,
) -> CompiledInputs:
    compiler = _Compiler(path, websocket=websocket, overrides=overrides)
    compiler.form_limits = form_limits or {}
    before = []
    for dependency in dependencies:
        if not isinstance(dependency, Depends):
            raise TypeError("route dependencies must be Depends instances")
        before.append(
            Binding(
                "",
                "dependency",
                dependency=compiler._dependency(dependency),
                use_cache=dependency.use_cache,
                scope=dependency.scope,
                concurrency=dependency._concurrency,
            )
        )
    plan = compiler.callable(call, handler=True)
    if websocket and (compiler.form_used or compiler.body_inputs):
        raise ValueError(
            f"{path}: WebSocket routes cannot bind body, form or file inputs"
        )
    embedded_body = compiler.compile_body(getattr(call, "__name__", "body"))
    if compiler.form_models or compiler.body_adapters:
        plan = replace(
            plan,
            form_models=tuple(compiler.form_models),
            body_adapters=tuple(compiler.body_adapters),
        )
    missing_names = (
        compiler.path_names - compiler.found_path_names - compiler.overridden_path_names
    )
    if (
        not websocket
        and missing_names
        and not getattr(call, "_bessemer_request_endpoint", False)
    ):
        missing = ", ".join(sorted(missing_names))
        raise ValueError(
            f"{path}: path parameters missing from handler or dependencies: {missing}"
        )
    return CompiledInputs(
        plan,
        tuple(compiler.dependencies),
        tuple(before),
        tuple(compiler.parameters),
        compiler.body_models,
        compiler.body_containers,
        frozenset(compiler.nullable_body),
        compiler.input_validators,
        compiler.needs_request,
        compiler.needs_principal,
        tuple(compiler.security),
        embedded_body,
        tuple(compiler.openapi_parameters),
        compiler.uses_response,
        compiler.null_validators,
    )


def _primitive_body_validator(annotation: Any) -> Callable[[Any], Any]:
    def validate(value: Any) -> Any:
        if annotation is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("Expected a finite JSON number")
            try:
                number = float(value)
            except OverflowError as error:
                raise ValueError("Expected a finite JSON number") from error
            if not math.isfinite(number):
                raise ValueError("Expected a finite JSON number")
            return number
        if type(value) is not annotation:
            raise ValueError(f"Expected a JSON {annotation.__name__}")
        return value

    return validate


def annotation_schema(annotation: Any) -> dict[str, Any]:
    annotation, nullable = optional(annotation)
    primitive, _, schema = _scalar(annotation)
    if primitive is not None:
        result = schema
    elif annotation is type(None):
        result = {"type": "null"}
    elif annotation is Any or annotation is _MISSING or annotation is None:
        result = {}
    elif isinstance(annotation, type) and callable(
        getattr(annotation, "model_json_schema", None)
    ):
        result = annotation.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
    elif annotation is dict or typing.get_origin(annotation) is dict:
        result = {"type": "object"}
    elif annotation is list or typing.get_origin(annotation) is list:
        arguments = typing.get_args(annotation)
        result = {
            "type": "array",
            "items": annotation_schema(arguments[0]) if arguments else {},
        }
    else:
        try:
            from pydantic import TypeAdapter
        except ImportError as error:
            raise ValueError(
                "this schema requires the optional Pydantic v2 dependency"
            ) from error
        try:
            result = TypeAdapter(annotation).json_schema(
                ref_template="#/components/schemas/{model}"
            )
        except Exception as error:
            raise ValueError(
                f"unsupported schema annotation: {annotation!r}"
            ) from error
    return _nullable_schema(result) if nullable else result


class _JSONAdapter:
    def __init__(self, annotation: Any) -> None:
        base, _ = optional(annotation)
        origin = typing.get_origin(base)
        arguments = typing.get_args(base)
        raw_container = base in (dict, list) or (
            origin is dict
            and arguments == (str, Any)
            or origin is list
            and arguments == (Any,)
        )
        if base not in (Any, str, int, float, bool, type(None)) and not raw_container:
            raise ValueError(
                "this response model requires the optional Pydantic v2 dependency"
            )
        self.annotation = annotation

    def validate_python(self, value: Any, *, from_attributes: bool = False) -> Any:
        annotation, nullable = optional(self.annotation)
        if nullable and value is None or annotation is Any:
            return value
        if annotation in (dict, list) or typing.get_origin(annotation) in (dict, list):
            kind = typing.get_origin(annotation) or annotation
            if not isinstance(value, kind):
                raise ValueError("response does not match its declared JSON container")
            return value
        return _primitive_body_validator(annotation)(value)

    def dump_python(
        self,
        value: Any,
        *,
        mode: str = "json",
        by_alias: bool = True,
        warnings: bool | str = "error",
    ) -> Any:
        # Worker applies bounded normalization. Copying containers here would
        # allocate before that limit can reject an oversized response.
        return value

    def json_schema(
        self,
        *,
        ref_template: str = "#/components/schemas/{model}",
        mode: str = "validation",
    ) -> dict[str, Any]:
        return annotation_schema(self.annotation)


def response_adapter(annotation: Any) -> Any:
    if annotation is None or annotation is _MISSING or annotation is Any:
        return None
    try:
        from .responses import Response
    except ImportError:
        Response = None
    if (
        Response is not None
        and isinstance(annotation, type)
        and issubclass(annotation, Response)
    ):
        return None
    try:
        from pydantic import TypeAdapter
    except ImportError:
        annotation_schema(annotation)
        return _JSONAdapter(annotation)
    try:
        return TypeAdapter(annotation)
    except Exception as error:
        raise ValueError(f"unsupported response model: {annotation!r}") from error
