"""FastAPI-style component names for the generated-client OpenAPI contract."""

from __future__ import annotations

import copy
import re

from ._openapi_constants import REF_PREFIX, REF_TEMPLATE


def _title(name):
    return name.title().replace("_", " ")


def _clean(schema):
    """Omit null defaults in schema nodes, leaving literal payload data intact."""
    from .openapi import _schema_keyword

    if not isinstance(schema, dict):
        return schema
    return {
        key: _schema_keyword(key, value, _clean)
        for key, value in schema.items()
        if key != "default" or value is not None
    }


def _json_schemas(fields):
    from pydantic import TypeAdapter
    from pydantic.json_schema import GenerateJsonSchema

    class OpenAPISchema(GenerateJsonSchema):
        def bytes_schema(self, schema):
            result = super().bytes_schema(schema)
            encoding = result.pop("format", None)
            result["contentMediaType"] = "application/octet-stream"
            if encoding == "base64url":
                result["contentEncoding"] = "base64"
            return result

    return TypeAdapter.json_schemas(
        fields, ref_template=REF_TEMPLATE, schema_generator=OpenAPISchema
    )


def _output_mode(model, separate):
    from .openapi import _has_computed_fields

    return (
        "serialization"
        if separate or _has_computed_fields(model, set())
        else "validation"
    )


class ClientSchemas(dict):
    """Build the whole definition graph before rendering any operation.

    Pydantic picks one shared component for identical validation and
    serialization schemas and globally disambiguates colliding model names.
    Per-operation schema generation cannot make either decision reliably.
    """

    def __init__(self, separate):
        super().__init__()
        self.separate = separate
        self._inputs = {}
        self._outputs = {}
        self._mapping = {}
        self._nullable = set()
        self._forms = {}

    def collect(self, route, plan, operation_id):
        from .schema import response_adapter

        for parameter in plan.declaration["parameters"]:
            if parameter["source"] == "body" and parameter.get("openapi", {}).get(
                "include_in_schema", True
            ):
                self._body(parameter, plan, operation_id)
        if plan.plan is not None and plan.plan.form_models:
            self._collect_forms(plan)
        self._response(plan.response_model, plan.response_adapter)
        if plan.stream is not None:
            self._response(plan.stream.item, plan.stream.adapter)
        for response in (route.responses or {}).values():
            model = response.get("model")
            if model is not None:
                self._response(model, response_adapter(model))

    def _collect_forms(self, plan):
        from pydantic import TypeAdapter

        for index, model, optional in plan.plan.form_models:
            key = id(plan.declaration["openapi_parameters"][index])
            self._inputs[key] = TypeAdapter(model)
            self._forms[key] = model, optional

    def _body(self, parameter, plan, operation_id):
        key = parameter["name"]
        if parameter.get("body_adapter"):
            self._inputs[id(parameter)] = dict(plan.plan.body_adapters)[key]
            return
        model = plan.body_models.get(key)
        if plan.embedded_body is not None:
            from pydantic import create_model

            model = create_model(f"Body_{operation_id}", __base__=plan.embedded_body[1])
        if model is None:
            return
        from pydantic import TypeAdapter

        adapter = TypeAdapter(model) if isinstance(model, type) else model._adapter
        self._inputs[id(parameter)] = adapter
        if key in plan.nullable_body:
            self._nullable.add(id(parameter))

    def _response(self, model, adapter):
        if hasattr(adapter, "core_schema"):
            self._outputs[id(model)] = (_output_mode(model, self.separate), adapter)

    def generate(self):
        fields = [(key, "validation", adapter) for key, adapter in self._inputs.items()]
        fields.extend(
            (key, mode, adapter) for key, (mode, adapter) in self._outputs.items()
        )
        if not fields:
            return
        self._mapping, document = _json_schemas(fields)
        for name, definition in document.get("$defs", {}).items():
            schema = _clean(definition)
            if "description" in schema:
                schema["description"] = schema["description"].partition("\f")[0]
            self[name] = schema

    def input(self, parameter):
        from .openapi import _register_schema
        from .schema import _nullable_schema

        key = id(parameter)
        schema = self._mapping.get((key, "validation"))
        if schema is None:
            schema = _register_schema(parameter.get("schema", {}), self)
        schema = _clean(copy.deepcopy(schema))
        # Length checks on ordinary JSON containers run against the raw
        # request before Pydantic. Keep them on this use of a shared model.
        if parameter.get("constraints"):
            declared = parameter["schema"]
            if key in self._nullable:
                declared = declared["anyOf"][0]
            for keyword in ("minItems", "maxItems", "minProperties", "maxProperties"):
                if keyword in declared:
                    schema[keyword] = declared[keyword]
        if key in self._nullable and {"type": "null"} not in schema.get("anyOf", ()):
            schema = _nullable_schema(schema)
        if "$ref" not in schema:
            schema.setdefault(
                "title", _title(parameter.get("alias", parameter["name"]))
            )
        for option in ("description", "deprecated"):
            if option in parameter:
                schema[option] = parameter[option]
        return schema

    def finish_inputs(self, operation, fields, inputs):
        parameters = operation.get("parameters", [])
        order = ("path", "query", "header", "cookie")
        parameters.sort(key=lambda parameter: order.index(parameter["in"]))
        for parameter in parameters:
            schema = parameter["schema"]
            if schema.get("default") is None:
                schema.pop("default", None)
        body = operation.get("requestBody")
        if not body:
            return
        models = [p for p in inputs if id(p) in self._forms]
        if fields or models:
            self._form_body(operation["operationId"], body, fields, models)
        if not body["required"]:
            del body["required"]

    def _form_body(self, operation_id, body, fields, models):
        # A form model occupies a flat group of fields. Only a single
        # required model can use its component directly.
        required = any(not self._forms[id(p)][1] for p in models)
        body["required"] = required or bool(fields and body["required"])
        if len(models) == 1 and required and not fields:
            return
        content = next(iter(body["content"].values()))
        name = "Body_" + operation_id
        schema = _clean(content["schema"]) if fields else {"type": "object"}
        if models:
            schema["allOf"] = [self._form_group(p) for p in models]
        schema["title"] = name
        # Pydantic normalizes definition keys, but keeps the original title.
        # Scalar forms also work without the optional Pydantic dependency.
        base = re.sub(r"[^a-zA-Z0-9._-]", "_", name).replace(".", "__")
        key, index = base, 1
        while key in self and self[key] != schema:
            index += 1
            key = f"{base}__{index}"
        content["schema"] = self.component(key, schema)

    def _form_group(self, parameter):
        model, optional = self._forms[id(parameter)]
        schema = self.input(parameter)
        if not optional:
            return schema
        if model.model_config.get("extra") in ("allow", "forbid"):
            absent = {"maxProperties": 0}
        else:
            names = sorted(self[schema["$ref"].removeprefix(REF_PREFIX)]["properties"])
            absent = (
                {"not": {"anyOf": [{"required": [name]} for name in names]}}
                if names
                else {}
            )
        supplied = {"anyOf": [schema], "title": _title(parameter["name"])}
        return {"anyOf": [absent, supplied]}

    def output(self, model, adapter, name):
        key = id(model)
        if key in self._outputs:
            mode, _ = self._outputs[key]
            schema = copy.deepcopy(self._mapping[key, mode])
        else:
            schema = adapter.json_schema()
        if "$ref" not in schema:
            schema.setdefault("title", _title(name))
        return _clean(schema)

    def component(self, name, schema):
        if name in self and self[name] != schema:
            raise ValueError(f"OpenAPI model name {name!r} has conflicting definitions")
        self[name] = schema
        return {"$ref": REF_PREFIX + name}

    def validation_error(self):
        error = self.component(
            "ValidationError",
            {
                "title": "ValidationError",
                "type": "object",
                "properties": {
                    "loc": {
                        "title": "Location",
                        "type": "array",
                        "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
                    },
                    "msg": {"title": "Message", "type": "string"},
                    "type": {"title": "Error Type", "type": "string"},
                    "input": {"title": "Input"},
                    "ctx": {"title": "Context", "type": "object"},
                },
                "required": ["loc", "msg", "type"],
            },
        )
        return self.component(
            "HTTPValidationError",
            {
                "title": "HTTPValidationError",
                "type": "object",
                "properties": {
                    "detail": {"title": "Detail", "type": "array", "items": error}
                },
            },
        )
