"""Bind ASGI transport values to the same compiled plans as the native server."""

from __future__ import annotations

from .request import RequestValidationError, UploadFile
from .responses import HTTPException
from .websockets import _handshake_parser


def _scalar(request, form, source, alias):
    if source == "path":
        value = request.path_params.get(alias)
        return str(value) if value is not None else None
    if source == "query":
        return request.query_params.get(alias)
    if source == "header":
        values = request.headers.getlist(alias)
        if len(values) > 1:
            raise ValueError("Repeated scalar header")
        return values[0] if values else None
    if source == "cookie":
        return request.cookies.get(alias)
    if source == "form":
        value = form.get(alias)
        if isinstance(value, UploadFile):
            raise ValueError("Expected text")
        return value or None
    raise ValueError(f"Unknown parameter source {source}")


def _file(form, field):
    files = [f for f in form.getlist(field["alias"]) if isinstance(f, UploadFile)]
    if not files:
        return field["default"]
    if not field.get("many") and len(files) > 1:
        raise ValueError("Expected one file")
    if field["type"] == "bytes":
        files = [f.file.getvalue() for f in files]
    return files if field.get("many") else files[0]


def _json_media_type(request, strict):
    value = request.headers.get("content-type")
    if value is None:
        return not strict
    media = value.partition(";")[0].strip().lower()
    return media == "application/json" or (
        media.startswith("application/") and media.endswith("+json")
    )


async def _body(request, strict):
    if not await request.body():
        return False, None
    if not _json_media_type(request, strict):
        raise HTTPException(415, "Expected an application/json body")
    return True, await request.json()


class Inputs:
    def __init__(self, declaration):
        self.fields = []
        self.json = False
        self.form = False
        self.strict = declaration.get("strict_content_type", True)
        self.limits = {
            name: value
            for name, value in zip(
                ("max_fields", "max_files", "max_part_size"),
                declaration.get("form_limits", ()),
            )
            if value is not None
        }
        for field in declaration["parameters"]:
            source = field["source"]
            self.json |= source == "body"
            self.form |= source in ("form", "file")
            parse = None if source in ("body", "file") else _handshake_parser(field)
            self.fields.append((field, parse))

    async def bind(self, request, worker):
        arguments = {}
        form = await request.form(**self.limits) if self.form else None
        body = await _body(request, self.strict) if self.json else (False, None)
        for field, parse in self.fields:
            try:
                present, value = self._value(request, form, body, field, parse)
            except (ValueError, TypeError) as exc:
                source = field["source"]
                location = [
                    "body" if source in ("form", "file") else source,
                    field["alias"],
                ]
                raise RequestValidationError(
                    worker._details(exc, location, "Invalid request input")
                ) from exc
            if present:
                arguments[field["name"]] = value
        return arguments

    @staticmethod
    def _value(request, form, body, field, parse):
        source = field["source"]
        if source == "body":
            return body
        if source == "file":
            value = _file(form, field)
            return value is not None, value
        if source == "form" and field.get("many"):
            values = [
                value
                for value in form.getlist(field["alias"])
                if not (
                    isinstance(value, UploadFile)
                    and value.filename == ""
                    and value.size == 0
                )
            ]
            return bool(values), values
        raw = _scalar(request, form, source, field["alias"])
        return (False, None) if raw is None else (True, parse(raw))
