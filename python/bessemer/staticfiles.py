"""``StaticFiles`` for FastAPI-style ``app.mount("/static", StaticFiles(...))``."""

from __future__ import annotations

import os


class StaticFiles:
    """A directory to serve natively when mounted on an App.

    ``app.mount(path, StaticFiles(directory=..., html=...), name=...)`` is
    ``app.static(path, directory, html=..., name=...)``: Rust serves the files
    with validators, ranges and precompressed variants, never calling Python.
    Package searches use Starlette. Symlinks outside the root are refused.
    """

    def __init__(
        self,
        *,
        directory: str | os.PathLike[str] | None = None,
        packages: object = None,
        html: bool = False,
        check_dir: bool = True,
        follow_symlink: bool = False,
    ) -> None:
        if directory is None and not packages:
            raise ValueError("StaticFiles needs a directory or packages")
        self.packages = packages
        if follow_symlink:
            raise ValueError("StaticFiles never follows symlinks out of its directory")
        if type(html) is not bool:
            raise TypeError("html must be a boolean")
        if check_dir and directory is not None and not os.path.isdir(directory):
            raise RuntimeError(f"Directory '{directory}' does not exist")
        self.directory = directory
        self.html = html
        self.check_dir = check_dir
        self._asgi = self.asgi_app() if packages else None

    def asgi_app(self):
        from starlette.staticfiles import StaticFiles as ASGIStaticFiles

        return ASGIStaticFiles(
            directory=self.directory,
            packages=self.packages,
            html=self.html,
            check_dir=self.check_dir,
        )

    async def __call__(self, scope, receive, send):
        from starlette.exceptions import HTTPException
        from starlette.responses import JSONResponse

        if self._asgi is None:
            self._asgi = self.asgi_app()
        try:
            await self._asgi(scope, receive, send)
        except HTTPException as error:
            await JSONResponse(
                {"detail": error.detail},
                status_code=error.status_code,
                headers=error.headers,
            )(scope, receive, send)


__all__ = ["StaticFiles"]
