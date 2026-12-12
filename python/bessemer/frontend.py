"""Frontend files are served after application routes and their dependencies."""

from __future__ import annotations

import os
from email.message import Message
from pathlib import Path

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.staticfiles import StaticFiles


def wants_html(accept: str) -> bool:
    for value in accept.split(","):
        media = Message()
        media["content-type"] = value.strip()
        if media.get_content_type() not in {"text/html", "application/xhtml+xml"}:
            continue
        try:
            if float(media.get_param("q", "1")) > 0:
                return True
        except (ValueError, TypeError):
            continue
    return False


class Frontend(StaticFiles):
    def __init__(self, directory, fallback, check_dir):
        if fallback not in ("auto", "index.html", "404.html", None):
            raise ValueError("invalid frontend fallback")
        if check_dir == "auto":
            check_dir = os.getenv("FASTAPI_ENV") != "development"
        if type(check_dir) is not bool:
            raise TypeError("check_dir must be a boolean or 'auto'")
        super().__init__(directory=directory, html=True, check_dir=check_dir)
        self.fallback = fallback
        if (
            check_dir
            and fallback in ("index.html", "404.html")
            and not (Path(directory) / fallback).is_file()
        ):
            raise RuntimeError(f"Frontend fallback file {fallback} does not exist")

    def get_path(self, scope):
        return scope.get("path_params", {}).get("frontend_asset", "") or "."

    def lookup_path(self, path):
        if path != "." and any(part.startswith(".") for part in Path(path).parts):
            return "", None
        if path == "404.html" and self.fallback not in {"auto", "404.html"}:
            return "", None
        return super().lookup_path(path)

    async def get_response(self, path, scope):
        try:
            return await super().get_response(path, scope)
        except HTTPException as error:
            if error.status_code != 404:
                raise
        accept = next(
            (
                v.decode("latin-1")
                for k, v in scope["headers"]
                if k.lower() == b"accept"
            ),
            "",
        )
        if self.fallback in ("auto", "index.html") and wants_html(accept):
            try:
                return await super().get_response("index.html", scope)
            except HTTPException as error:
                if error.status_code != 404:
                    raise
        return JSONResponse({"detail": "Not Found"}, status_code=404)
