"""Optional Swagger UI and ReDoc pages, including FastAPI-style custom asset URLs."""

from __future__ import annotations

import json
from html import escape
from typing import Any

from .encoders import jsonable_encoder
from .responses import HTMLResponse

__all__ = [
    "get_redoc_html",
    "get_swagger_ui_html",
    "get_swagger_ui_oauth2_redirect_html",
    "swagger_ui_default_parameters",
]

swagger_ui_default_parameters = {
    "dom_id": "#swagger-ui",
    "layout": "BaseLayout",
    "deepLinking": True,
    "showExtensions": True,
    "showCommonExtensions": True,
}

_SWAGGER_DIST = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5"
_REDOC_JS = "https://cdn.jsdelivr.net/npm/redoc@2/bundles/redoc.standalone.js"


def _script_json(value: Any) -> str:
    encoded = json.dumps(jsonable_encoder(value), allow_nan=False)
    return (
        encoded.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    )


def _page(title: str, favicon: str, head: str, body: str) -> HTMLResponse:
    icon = f'<link rel="shortcut icon" href="{escape(favicon)}">' if favicon else ""
    return HTMLResponse(f"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>{icon}{head}</head><body>{body}</body></html>""")


def get_swagger_ui_html(
    *,
    openapi_url: str,
    title: str,
    swagger_js_url: str = f"{_SWAGGER_DIST}/swagger-ui-bundle.js",
    swagger_css_url: str = f"{_SWAGGER_DIST}/swagger-ui.css",
    swagger_favicon_url: str = "",
    oauth2_redirect_url: str | None = None,
    init_oauth: dict[str, Any] | None = None,
    swagger_ui_parameters: dict[str, Any] | None = None,
) -> HTMLResponse:
    options = {
        "url": openapi_url,
        **swagger_ui_default_parameters,
        **(swagger_ui_parameters or {}),
    }
    redirect = ""
    if oauth2_redirect_url:
        redirect = f"options.oauth2RedirectUrl = window.location.origin + {_script_json(oauth2_redirect_url)};"
    init = f"ui.initOAuth({_script_json(init_oauth)});" if init_oauth else ""
    head = f'<link rel="stylesheet" href="{escape(swagger_css_url)}">'
    body = f"""<div id="swagger-ui"></div>
<script src="{escape(swagger_js_url)}"></script>
<script>
const options = {_script_json(options)};
{redirect}
options.presets = [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset];
const ui = SwaggerUIBundle(options);
{init}
</script>"""
    return _page(title, swagger_favicon_url, head, body)


def get_redoc_html(
    *,
    openapi_url: str,
    title: str,
    redoc_js_url: str = _REDOC_JS,
    redoc_favicon_url: str = "",
    with_google_fonts: bool = True,
) -> HTMLResponse:
    head = "<style>body{margin:0;padding:0}</style>"
    if with_google_fonts:
        head += '<link rel="stylesheet" href="https://fonts.googleapis.com/css?family=Montserrat:300,400,700|Roboto:300,400,700">'
    body = f"""<noscript>ReDoc requires JavaScript.</noscript>
<redoc spec-url="{escape(openapi_url)}"></redoc>
<script src="{escape(redoc_js_url)}"></script>"""
    return _page(title, redoc_favicon_url, head, body)


def get_swagger_ui_oauth2_redirect_html() -> HTMLResponse:
    body = """<script>
(() => {
    const oauth = window.opener?.swaggerUIRedirectOauth2;
    if (!oauth) return;
    const {auth, redirectUrl} = oauth;
    const fragment = new URLSearchParams(location.hash.slice(1));
    const params = fragment.has("access_token") || fragment.has("code") || fragment.has("error")
        ? fragment : new URLSearchParams(location.search);
    const result = Object.fromEntries(params);
    const codeFlow = ["authorization_code", "authorizationCode", "accessCode"].includes(auth.schema.get("flow"));
    if (!oauth.state || result.state !== oauth.state || result.error || (codeFlow && !result.code)) {
        oauth.errCb({authId: auth.name, source: "auth", level: "error",
                     message: "OAuth authorization failed or state did not match."});
    } else if (codeFlow) {
        delete oauth.state;
        auth.code = result.code;
        oauth.callback({auth, redirectUrl});
    } else {
        oauth.callback({auth, redirectUrl, token: result, isValid: true});
    }
    window.close();
})();
</script>"""
    return _page("Swagger UI: OAuth2 Redirect", "", "", body)


def _pages(app, prefix: str):
    from .openapi import documentation_page

    schema = prefix + app.openapi_url
    if app.docs_url is not None:
        if app._swagger_ui:
            redirect = app.swagger_ui_oauth2_redirect_url
            page = get_swagger_ui_html(
                title=f"{app.title} - Swagger UI",
                openapi_url=schema,
                oauth2_redirect_url=prefix + redirect if redirect else None,
                swagger_ui_parameters=app.swagger_ui_parameters,
                init_oauth=app.swagger_ui_init_oauth,
            )
            yield app.docs_url, page.body
            if redirect:
                yield redirect, get_swagger_ui_oauth2_redirect_html().body
        else:
            yield app.docs_url, documentation_page(app.title, schema)
    if app.redoc_url is not None:
        page = get_redoc_html(
            title=f"{app.title} - ReDoc", openapi_url=schema, with_google_fonts=False
        )
        yield app.redoc_url, page.body


def documentation_routes(app, document, root_path: str, prefix: str = ""):
    from .application import _Route
    from .openapi import encode_document

    if app.openapi_url is None:
        return
    yield _Route(
        "GET",
        prefix + app.openapi_url,
        None,
        200,
        None,
        "static",
        include_in_schema=False,
        content=encode_document(document),
    )
    for path, content in _pages(app, root_path + prefix):
        yield _Route(
            "GET",
            prefix + path,
            None,
            200,
            None,
            "static",
            include_in_schema=False,
            content=content,
            content_type="text/html; charset=utf-8",
        )
