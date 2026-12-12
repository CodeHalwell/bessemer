"""Startup-built OpenAPI 3.1 documents and a self-contained API reference."""

from __future__ import annotations

import copy
import html
import inspect
import json
import re
import sys
from typing import Any, get_args

from . import _docs as docs
from . import _openapi_constants as constants
from . import _openapi_utils as utils
from ._client_schemas import ClientSchemas
from .responses import Response
from .utils import generate_unique_id

__path__: list[str] = []
sys.modules[f"{__name__}.docs"] = docs
sys.modules[f"{__name__}.utils"] = utils
sys.modules[f"{__name__}.constants"] = constants


def _documented_status(route: Any) -> int:
    """The success status a route really sends, as FastAPI documents it.

    Without an explicit ``status_code``, a response class such as
    ``RedirectResponse`` sends its own constructor default (307), so the
    schema reports that rather than 200.
    """
    response_class = getattr(route, "response_class", None)
    if response_class is None or getattr(route, "status_explicit", True):
        return route.status_code
    try:
        parameter = inspect.signature(response_class).parameters.get("status_code")
    except (TypeError, ValueError):
        return route.status_code
    if parameter is not None and type(parameter.default) is int:
        return parameter.default
    return route.status_code


_SCHEMA_MAPS = {"properties", "patternProperties", "dependentSchemas"}
_SCHEMA_VALUES = {
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "items",
    "additionalItems",
    "unevaluatedItems",
    "contains",
    "not",
    "if",
    "then",
    "else",
    "contentSchema",
}
_SCHEMA_ARRAYS = {"allOf", "anyOf", "oneOf", "prefixItems"}


def _schema_keyword(key, item, register):
    if key in _SCHEMA_MAPS and isinstance(item, dict):
        return {name: register(child) for name, child in item.items()}
    if key in _SCHEMA_VALUES:
        return register(item)
    if key in _SCHEMA_ARRAYS and isinstance(item, list):
        return [register(child) for child in item]
    # Defaults and examples are application data, even when they contain "$ref".
    return item


def _register_schema(
    schema: dict[str, Any], components: dict[str, Any], *, suffix: str = ""
) -> dict[str, Any]:
    def register(value):
        if not isinstance(value, dict):
            return value
        # Nullable wrappers and containers can nest Pydantic $defs.
        definitions = value.get("$defs", {})
        for name, definition in definitions.items():
            name += suffix
            normalized = register(definition)
            if name in components and components[name] != normalized:
                raise ValueError(
                    f"OpenAPI model name {name!r} has conflicting definitions; use distinct model names"
                )
            components[name] = normalized
        return {
            key: _schema_keyword(key, item, register)
            for key, item in value.items()
            if key != "$defs"
        }

    return register(copy.deepcopy(schema))


class _Operations:
    def __init__(self, separate: bool):
        self.separate = separate
        self.schemas = {}
        self.schemes = {}
        self.ids = set()
        self.prepared = {}

    def prepare(self, app, routes, compiled):
        # The 1.x default keeps its historical operation IDs and inline models.
        # An explicit app-wide ID generator opts into named client schemas.
        if app.generate_unique_id_function is None:
            return
        self.schemas = ClientSchemas(self.separate)
        for route, plan in zip(routes, compiled, strict=True):
            self.collect(route, plan)
        for route in app.webhooks._routes:
            self.collect(route)
        self.schemas.generate()

    def collect(self, route, plan=None):
        from .application import _compile, _path_format

        if not route.include_in_schema or id(route) in self.prepared:
            return
        if plan is None:
            plan = _compile(route, 0)
        operation_id = _operation_id(
            route, _path_format(route.path), generate_unique_id
        )
        self.prepared[id(route)] = operation_id, plan
        self.schemas.collect(route, plan, operation_id)
        for callback in route.callbacks:
            self.collect(callback._route)

    def add(self, paths, route, plan=None, settings=None) -> None:
        from .application import _compile, _path_format

        if not route.include_in_schema:
            return
        path = _path_format(route.path)
        native = plan is not None
        if id(route) in self.prepared:
            operation_id, plan = self.prepared[id(route)]
        else:
            operation_id = _operation_id(route, path)
            if plan is None:
                # Webhooks and callbacks never enter the native router.
                plan = _compile(route, 0)
        if native and operation_id in self.ids:
            raise ValueError(f"duplicate OpenAPI operation_id: {operation_id}")
        if native:
            self.ids.add(operation_id)
        operation = self.describe(route, plan, operation_id)
        _operation_security(operation, path, plan, settings or {}, self.schemes)
        if route.deprecated:
            operation["deprecated"] = True
        if route.openapi_extra:
            _deep_update(operation, copy.deepcopy(route.openapi_extra))
        methods = paths.setdefault(path, {})
        method = route.method.lower()
        if method in methods and methods[method] != operation:
            raise ValueError(f"conflicting OpenAPI operation: {route.method} {path}")
        methods[method] = operation

    def describe(self, route, plan, operation_id):
        status_code = _documented_status(route)
        operation = _operation_metadata(route, operation_id, status_code)
        inputs = (
            *plan.declaration["parameters"],
            *plan.declaration.get("openapi_parameters", ()),
        )
        _operation_inputs(operation, route.path, inputs, self.schemas)
        responses = operation["responses"]
        _response_content(
            route,
            plan,
            status_code,
            responses,
            self.schemas,
            self.separate,
            operation_id,
        )
        _additional_responses(
            route, responses, self.schemas, bool(inputs), self.separate, operation_id
        )
        callbacks = {}
        for callback in route.callbacks:
            if callback.include_in_schema:
                self.add(callbacks.setdefault(callback.name, {}), callback._route)
        if callbacks:
            operation["callbacks"] = callbacks
        return operation


def build_document(app, routes, compiled, settings: dict[str, Any]) -> dict[str, Any]:
    document = _document_metadata(app)
    operations = _Operations(app.separate_input_output_schemas)
    operations.prepare(app, routes, compiled)
    if isinstance(operations.schemas, ClientSchemas) and not app.description:
        document["info"].pop("description", None)
    for route, plan in zip(routes, compiled, strict=True):
        operations.add(document["paths"], route, plan, settings)
    webhooks = {}
    for route in app.webhooks._routes:
        operations.add(webhooks, route)
    if webhooks:
        document["webhooks"] = webhooks
    components = _document_components(settings, operations.schemas, operations.schemes)
    if components:
        document["components"] = components
    if getattr(app, "openapi_tags", None):
        document["tags"] = copy.deepcopy(app.openapi_tags)
    if getattr(app, "openapi_external_docs", None):
        document["externalDocs"] = copy.deepcopy(app.openapi_external_docs)
    return document


def _document_metadata(app) -> dict[str, Any]:
    info: dict[str, Any] = {"title": app.title}
    if getattr(app, "summary", None) is not None:
        info["summary"] = app.summary
    if app.description is not None:
        info["description"] = app.description
    info["version"] = app.version
    for key, attribute in (
        ("termsOfService", "terms_of_service"),
        ("contact", "contact"),
        ("license", "license_info"),
    ):
        value = getattr(app, attribute, None)
        if value is not None:
            info[key] = copy.deepcopy(value)
    document: dict[str, Any] = {"openapi": "3.1.0", "info": info}
    servers = copy.deepcopy(getattr(app, "servers", None) or [])
    root_path = getattr(app, "root_path", "")
    if (
        root_path
        and getattr(app, "root_path_in_servers", True)
        and not any(server.get("url") == root_path for server in servers)
    ):
        servers.insert(0, {"url": root_path})
    if servers:
        document["servers"] = servers
    document["paths"] = {}
    return document


def _document_components(settings, schemas, schemes) -> dict[str, Any]:
    components: dict[str, Any] = {}
    if schemas:
        components["schemas"] = (
            dict(sorted(schemas.items()))
            if isinstance(schemas, ClientSchemas)
            else schemas
        )
    if settings.get("api_key") is not None:
        schemes["APIKey"] = {
            "type": "apiKey",
            "in": "header",
            "name": settings["api_key"].get("header", "X-API-Key"),
        }
    if settings.get("jwt") is not None:
        schemes["BearerJWT"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
        }
    if schemes:
        components["securitySchemes"] = schemes
    return components


def _operation_id(route, path: str, default_generator=None) -> str:
    handler_name = getattr(route.handler, "__name__", route.kind)
    unique_id = getattr(route, "generate_unique_id_function", None) or default_generator
    if route.operation_id is None and unique_id is not None:
        from .routing import APIRoute

        operation_id = unique_id(APIRoute._of(route))
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError(
                "generate_unique_id_function must return a nonempty string"
            )
    else:
        operation_id = route.operation_id or re.sub(
            r"[^a-zA-Z0-9_]",
            "_",
            f"{handler_name}_{route.method.lower()}_{path}",
        ).strip("_")
    return operation_id


def _operation_metadata(route, operation_id: str, status_code: int) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "operationId": operation_id,
        "responses": {
            str(status_code): {
                "description": getattr(
                    route, "response_description", "Successful Response"
                )
            }
        },
    }
    if route.tags:
        operation["tags"] = list(route.tags)
    name = route.name or (
        type(route.handler).__name__ if route.handler is not None else route.kind
    )
    operation["summary"] = route.summary or name.replace("_", " ").title()
    description = route.description or (
        inspect.getdoc(route.handler) if route.handler is not None else None
    )
    description = (description or "").partition("\f")[0].strip()
    if description:
        operation["description"] = description
    return operation


def _operation_inputs(operation, path, inputs, schemas) -> None:
    parameters = {}
    fields = []
    for parameter in inputs:
        metadata = parameter.get("openapi", {})
        if not metadata.get("include_in_schema", True):
            continue
        schema = (
            schemas.input(parameter)
            if isinstance(schemas, ClientSchemas)
            else _register_schema(parameter.get("schema", {}), schemas)
        )
        _schema_metadata(schema, metadata)
        if parameter["source"] in ("form", "file"):
            fields.append((parameter, schema, metadata))
        elif parameter["source"] == "body":
            operation["requestBody"] = _request_body(
                operation["operationId"], parameter, schema, metadata, schemas
            )
        else:
            _add_parameter(parameters, path, parameter, schema, metadata)
    if fields:
        operation["requestBody"] = _form_body(fields)
    if parameters:
        operation["parameters"] = list(parameters.values())
    if isinstance(schemas, ClientSchemas):
        schemas.finish_inputs(operation, fields, inputs)


def _add_parameter(parameters, path, parameter, schema, metadata) -> None:
    public = {
        "name": parameter.get("alias", parameter["name"]),
        "in": parameter["source"],
        "required": parameter["required"],
        "schema": schema,
    }
    if not parameter["required"] and not metadata.get("default_factory"):
        public["schema"].setdefault(
            "default", metadata.get("openapi_default", parameter["default"])
        )
    for name in ("description", "deprecated"):
        if name in parameter:
            public[name] = parameter[name]
    if "openapi_examples" in metadata:
        public["examples"] = copy.deepcopy(metadata["openapi_examples"])
    identity = (public["in"], public["name"])
    if identity in parameters and parameters[identity] != public:
        raise ValueError(
            f"{path}: conflicting declarations for {identity[0]} parameter {identity[1]!r}"
        )
    parameters.setdefault(identity, public)


def _request_body(operation_id, parameter, schema, metadata, schemas):
    content: dict[str, Any] = {"schema": schema}
    required = parameter["required"]
    embedded = parameter.get("embedded")
    if embedded is not None and isinstance(schemas, ClientSchemas):
        required = embedded["required"]
    elif embedded is not None:
        name = f"Body_{operation_id}"
        schema["title"] = name
        if name in schemas and schemas[name] != schema:
            raise ValueError(f"OpenAPI model name {name!r} has conflicting definitions")
        schemas[name] = schema
        content = {"schema": {"$ref": f"#/components/schemas/{name}"}}
        required = embedded["required"]
    if "openapi_examples" in metadata:
        content["examples"] = copy.deepcopy(metadata["openapi_examples"])
    body = {
        "required": required,
        "content": {metadata.get("media_type", "application/json"): content},
    }
    if not isinstance(schemas, ClientSchemas) and parameter.get("description"):
        body["description"] = parameter["description"]
    return body


def _form_body(fields):
    form: dict[str, Any] = {"type": "object", "properties": {}}
    form_required: list[str] = []
    multipart = False
    for parameter, schema, metadata in fields:
        alias = parameter.get("alias", parameter["name"])
        field = dict(schema)
        if (
            not parameter["required"]
            and parameter["source"] == "form"
            and not metadata.get("default_factory")
        ):
            field["default"] = metadata.get("openapi_default", parameter["default"])
        if parameter.get("description"):
            field["description"] = parameter["description"]
        form["properties"][alias] = field
        # Bindings in a dependency and its handler may share an alias.
        if parameter["required"] and alias not in form_required:
            form_required.append(alias)
        multipart |= (
            parameter["source"] == "file"
            or metadata.get("media_type") == "multipart/form-data"
        )
    if form_required:
        form["required"] = form_required
    media = "multipart/form-data" if multipart else "application/x-www-form-urlencoded"
    return {
        "required": bool(form_required),
        "content": {media: {"schema": form}},
    }


def _has_computed_fields(annotation, seen: set[int]) -> bool:
    if id(annotation) in seen:
        return False
    seen.add(id(annotation))
    if isinstance(annotation, type) and hasattr(annotation, "model_fields"):
        if getattr(annotation, "model_computed_fields", None):
            return True
        return any(
            _has_computed_fields(field.annotation, seen)
            for field in annotation.model_fields.values()
        )
    return any(_has_computed_fields(arg, seen) for arg in get_args(annotation))


def _response_schema(model, adapter, schemas, separate: bool, name):
    if adapter is None:
        return {}
    if isinstance(schemas, ClientSchemas):
        return schemas.output(model, adapter, name)
    output = separate or _has_computed_fields(model, set())
    suffix = "-Output" if output else ""
    schema = adapter.json_schema(
        ref_template="#/components/schemas/{model}" + suffix,
        mode="serialization" if output else "validation",
    )
    return _register_schema(schema, schemas, suffix=suffix)


def _stream_content(stream, schemas, separate, operation_id):
    item = _response_schema(
        stream.item, stream.adapter, schemas, separate, f"StreamItem_{operation_id}"
    )
    if stream.media == "text/event-stream":
        event = {
            "type": "object",
            "properties": {
                "data": {"type": "string"},
                "event": {"type": "string"},
                "id": {"type": "string"},
                "retry": {"type": "integer", "minimum": 0},
            },
        }
        if stream.adapter is not None:
            event["required"] = ["data"]
            event["properties"]["data"].update(
                contentMediaType="application/json", contentSchema=item
            )
        item = event
    return {stream.media: {"itemSchema": item}}


def _response_content(
    route, plan, status_code, responses, schemas, separate, operation_id
) -> None:
    if status_code in (204, 205, 304) or route.method == "HEAD":
        return
    if plan.stream is not None and plan.stream.media is not None:
        responses[str(status_code)]["content"] = _stream_content(
            plan.stream, schemas, separate, operation_id
        )
        return
    model = plan.response_model
    response_class = route.response_class
    if isinstance(model, type) and issubclass(model, Response):
        response_class = model
    media = getattr(response_class, "media_type", "application/json")
    if media is None:
        return
    schema = (
        {"type": "string"}
        if media.startswith("text/")
        else _response_schema(
            model, plan.response_adapter, schemas, separate, f"Response_{operation_id}"
        )
    )
    responses[str(status_code)]["content"] = {media: {"schema": schema}}


def _register_security_scheme(scheme, schemes, settings) -> str:
    name = scheme.scheme_name
    if (name == "APIKey" and settings.get("api_key") is not None) or (
        name == "BearerJWT" and settings.get("jwt") is not None
    ):
        raise ValueError(f"security scheme name {name!r} is reserved for App settings")
    if name in schemes and schemes[name] != scheme.model:
        raise ValueError(
            f"security scheme name {name!r} has conflicting definitions;"
            " pass distinct scheme_name values"
        )
    schemes[name] = copy.deepcopy(scheme.model)
    return name


def _operation_security(operation, path, plan, settings, schemes) -> None:
    security: dict[str, list] = {}
    api_key = settings.get("api_key")
    if api_key is not None and path not in api_key.get("exclude_paths", ()):
        security["APIKey"] = []
    jwt = settings.get("jwt")
    if jwt is not None and path not in jwt.get("exclude_paths", ()):
        security["BearerJWT"] = []
    for scheme, scopes in plan.security:
        name = _register_security_scheme(scheme, schemes, settings)
        # Only OAuth2 and OpenID Connect requirements carry scopes.
        oauth = scheme.model.get("type") in {"oauth2", "openIdConnect"}
        required = security.get(name, []) + list(scopes) if oauth else []
        security[name] = list(dict.fromkeys(required))
    if api_key is not None or jwt is not None or plan.security:
        # Every configured scheme and dependency is required together.
        operation["security"] = [security] if security else []


def _schema_metadata(schema: dict[str, Any], metadata: dict[str, Any]) -> None:
    """Apply a marker's JSON Schema metadata (title, examples, extras)."""
    if "title" in metadata:
        schema["title"] = metadata["title"]
    if "examples" in metadata:
        schema["examples"] = copy.deepcopy(metadata["examples"])
    if "json_schema_extra" in metadata:
        schema.update(copy.deepcopy(metadata["json_schema_extra"]))


def _model_schema(
    model: Any, schemas: dict[str, Any], separate: bool, name: str
) -> dict[str, Any]:
    """The schema of a ``responses={...: {"model": Model}}`` entry."""
    from .schema import response_adapter

    adapter = response_adapter(model)
    if adapter is None or not hasattr(adapter, "json_schema"):
        raise ValueError(
            "responses models need the optional Pydantic dependency or a JSON type"
        )
    return _response_schema(model, adapter, schemas, separate, name)


def _additional_responses(
    route, responses, schemas, has_inputs: bool, separate: bool, operation_id: str
) -> None:
    for status, response in (route.responses or {}).items():
        key = str(status).upper()
        if key == "DEFAULT":
            key = "default"
        merged = responses.setdefault(key, {})
        extra = dict(response)
        model = extra.pop("model", None)
        extra = copy.deepcopy(extra)
        if model is not None:
            media = (
                getattr(route.response_class, "media_type", None) or "application/json"
            )
            # An explicit model replaces the generated success schema, including its fields.
            merged.get("content", {}).get(media, {}).pop("schema", None)
            content = extra.setdefault("content", {}).setdefault(media, {})
            _deep_update(
                content.setdefault("schema", {}),
                _model_schema(
                    model, schemas, separate, f"Response_{key}_{operation_id}"
                ),
            )
        _deep_update(merged, extra)
        merged.setdefault("description", _status_phrase(key))

    if has_inputs and responses.keys().isdisjoint({"422", "4XX", "default"}):
        schema = {
            "type": "object",
            "properties": {"detail": {"type": "array", "items": {"type": "object"}}},
            "required": ["detail"],
        }
        if isinstance(schemas, ClientSchemas):
            schema = schemas.validation_error()
        responses["422"] = {
            "description": "Validation Error",
            "content": {"application/json": {"schema": schema}},
        }


_STATUS_RANGES = {
    "1XX": "Information",
    "2XX": "Success",
    "3XX": "Redirection",
    "4XX": "Client Error",
    "5XX": "Server Error",
    "default": "Default Response",
}


def _status_phrase(status: str) -> str:
    from http import HTTPStatus

    try:
        return HTTPStatus(int(status)).phrase
    except ValueError:
        return _STATUS_RANGES.get(status, "Additional Response")


def _deep_update(target: dict[str, Any], extra: dict[str, Any]) -> None:
    """Merge ``openapi_extra`` into an operation, as FastAPI does."""
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_update(target[key], value)
        elif isinstance(value, list) and isinstance(target.get(key), list):
            target[key] = target[key] + value
        else:
            target[key] = value


def encode_document(document: dict[str, Any]) -> bytes:
    return json.dumps(
        document, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")


def documentation_page(title: str, openapi_url: str) -> bytes:
    source = json.dumps(openapi_url).replace("<", "\\u003c")
    page = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>__TITLE__ — API reference</title>
<style>body{font:16px system-ui,sans-serif;max-width:960px;margin:40px auto;padding:0 20px;color:#192331}h1{font-size:2rem}article{border:1px solid #dbe1e8;border-radius:8px;margin:16px 0;padding:16px}code,pre{font-family:ui-monospace,monospace}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f5f7;padding:12px;border-radius:6px}.method{font-weight:bold;color:#165d9c}a{color:#165d9c}small{color:#536176}button{padding:8px 12px;border:1px solid #cbd3dc;border-radius:4px;background:white;cursor:pointer}</style>
<h1>__TITLE__</h1><p>API reference generated from the application’s OpenAPI 3.1 document. All assets on this page are bundled; no external scripts or styles are loaded.</p><p><a id="schema">Download OpenAPI JSON</a></p><main id="operations"><p>Loading the schema…</p></main>
<script>const url=__SOURCE__;document.querySelector('#schema').href=url;const root=document.querySelector('#operations');function node(tag,text,parent){const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(parent)parent.append(n);return n;}fetch(url,{credentials:'same-origin'}).then(r=>{if(!r.ok)throw new Error('Schema request returned HTTP '+r.status);return r.json();}).then(doc=>{root.replaceChildren();for(const[path,methods]of Object.entries(doc.paths)){for(const[method,operation]of Object.entries(methods)){const section=node('article',undefined,root);const heading=node('h2',undefined,section);node('span',method.toUpperCase()+' ',heading).className='method';node('code',path,heading);if(operation.summary)node('p',operation.summary,section);if(operation.description)node('p',operation.description,section);if(operation.parameters?.length){node('h3','Parameters',section);for(const p of operation.parameters)node('p',p.name+' ('+p.in+(p.required?', required':'')+') — '+(p.description||JSON.stringify(p.schema)),section);}if(operation.requestBody){node('h3','Request body',section);node('pre',JSON.stringify(operation.requestBody,null,2),section);}const details=node('details',undefined,section);node('summary','Response schemas',details);node('pre',JSON.stringify(operation.responses,null,2),details);}}}).catch(error=>{root.replaceChildren();node('p',error.message,root);});</script></html>"""
    replacements = {"__TITLE__": html.escape(title), "__SOURCE__": source}
    return re.sub(
        r"__TITLE__|__SOURCE__", lambda match: replacements[match[0]], page
    ).encode("utf-8")
