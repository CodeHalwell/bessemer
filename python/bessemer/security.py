"""FastAPI-style security dependencies that also document themselves in OpenAPI.

Each scheme is a callable dependency: ``Depends(HTTPBearer())`` reads the
credentials from the request and returns them, or answers ``401`` with a
``WWW-Authenticate`` challenge when they are missing or malformed. With
``auto_error=False`` it returns ``None`` instead, so several schemes can be
tried in turn. The schemes only extract credentials; verifying them is the
application's job (use ``App(jwt=JWTAuth(...))`` for native JWT checks).
Routes that depend on a scheme list it under ``security`` in OpenAPI.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.util import find_spec
from typing import Annotated, Any, Literal

from .params import Form
from .request import HTTPConnection, Request
from .responses import HTTPException

__all__ = [
    "APIKeyCookie",
    "APIKeyHeader",
    "APIKeyQuery",
    "HTTPAuthorizationCredentials",
    "HTTPBasic",
    "HTTPBasicCredentials",
    "HTTPBearer",
    "HTTPDigest",
    "OAuth2",
    "OAuth2AuthorizationCodeBearer",
    "OAuth2PasswordBearer",
    "OAuth2PasswordRequestForm",
    "OAuth2PasswordRequestFormStrict",
    "OpenIdConnect",
    "SecurityBase",
    "SecurityScopes",
]


class SecurityScopes:
    """The scopes every ``Security()`` above a dependency requires.

    Annotate a dependency parameter with it to receive them: ``scopes`` in
    the order they were declared, outermost first, and ``scope_str`` as the
    space-separated form an OAuth2 ``WWW-Authenticate`` challenge uses.
    """

    __slots__ = ("scope_str", "scopes")

    def __init__(self, scopes: list[str] | None = None) -> None:
        self.scopes: list[str] = list(scopes or ())
        self.scope_str: str = " ".join(self.scopes)

    def __repr__(self) -> str:
        return f"SecurityScopes(scopes={self.scopes!r})"


@dataclass(frozen=True)
class HTTPAuthorizationCredentials:
    scheme: str
    credentials: str


@dataclass(frozen=True)
class HTTPBasicCredentials:
    username: str
    password: str = field(repr=False)


def _text(value: Any, name: str, *, optional: bool = True) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a nonempty string")
    return value


def _flag(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a boolean")
    return value


def _scopes(scopes: Mapping[str, str] | None) -> dict[str, str]:
    if scopes is None:
        return {}
    if not isinstance(scopes, Mapping) or any(
        not isinstance(key, str) or not key or not isinstance(value, str)
        for key, value in scopes.items()
    ):
        raise TypeError("scopes must map scope names to descriptions")
    return dict(scopes)


def get_authorization_scheme_param(
    authorization_header_value: str | None,
) -> tuple[str, str]:
    scheme, _, credentials = (authorization_header_value or "").partition(" ")
    return scheme, credentials.strip()


def _authorization(request: HTTPConnection) -> tuple[str, str] | None:
    if len(request.headers.getlist("authorization")) > 1:
        raise HTTPException(400, "Multiple authorization headers are not allowed")
    value = request.headers.get("authorization")
    if not value:
        return None
    scheme, credentials = get_authorization_scheme_param(value.strip())
    if not scheme or not credentials:
        return None
    return scheme, credentials


class SecurityBase:
    """A dependency that names an OpenAPI security scheme."""

    scheme_name: str
    model: dict[str, Any]
    auto_error: bool

    def _setup(
        self, scheme_name: str | None, description: str | None, auto_error: bool
    ) -> None:
        self.scheme_name = _text(scheme_name, "scheme_name") or type(self).__name__
        description = _text(description, "description")
        if description is not None:
            self.model["description"] = description
        self.auto_error = _flag(auto_error, "auto_error")

    def _reject(self, challenge: str, detail: str = "Not authenticated"):
        if self.auto_error:
            raise HTTPException(401, detail, headers={"WWW-Authenticate": challenge})


class HTTPBase(SecurityBase):
    """Extract credentials for a custom HTTP authentication scheme."""

    def __init__(
        self,
        *,
        scheme: str,
        scheme_name: str | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        self.model = {"type": "http", "scheme": _text(scheme, "scheme", optional=False)}
        self._setup(scheme_name, description, auto_error)

    def make_authenticate_headers(self) -> dict[str, str]:
        return {"WWW-Authenticate": self.model["scheme"].title()}

    def make_not_authenticated_error(self) -> HTTPException:
        return HTTPException(
            401, "Not authenticated", headers=self.make_authenticate_headers()
        )

    async def __call__(
        self, request: HTTPConnection
    ) -> HTTPAuthorizationCredentials | None:
        found = _authorization(request)
        if found is not None:
            return HTTPAuthorizationCredentials(*found)
        if self.auto_error:
            raise self.make_not_authenticated_error()
        return None


class HTTPBearer(HTTPBase):
    """``Authorization: Bearer <token>``, returned as credentials."""

    def __init__(
        self,
        *,
        bearerFormat: str | None = None,
        scheme_name: str | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        self.model = {"type": "http", "scheme": "bearer"}
        if _text(bearerFormat, "bearerFormat") is not None:
            self.model["bearerFormat"] = bearerFormat
        self._setup(scheme_name, description, auto_error)

    async def __call__(self, request: Request) -> HTTPAuthorizationCredentials | None:
        found = _authorization(request)
        if found is None:
            return self._reject("Bearer")
        if found[0].lower() != "bearer":
            return self._reject("Bearer", "Invalid authentication credentials")
        return HTTPAuthorizationCredentials(*found)


class HTTPBasic(HTTPBase):
    """``Authorization: Basic <base64>``, decoded into a username and password."""

    def __init__(
        self,
        *,
        scheme_name: str | None = None,
        realm: str | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        self.model = {"type": "http", "scheme": "basic"}
        realm = _text(realm, "realm")
        if realm is not None and ('"' in realm or "\\" in realm):
            raise ValueError("realm must not contain quotes or backslashes")
        self.realm = realm
        self._setup(scheme_name, description, auto_error)

    async def __call__(self, request: Request) -> HTTPBasicCredentials | None:
        challenge = "Basic" if self.realm is None else f'Basic realm="{self.realm}"'
        found = _authorization(request)
        if found is None:
            return self._reject(challenge)
        if found[0].lower() != "basic":
            return self._reject(challenge, "Invalid authentication credentials")
        try:
            decoded = base64.b64decode(found[1], validate=True).decode("utf-8")
        except ValueError:  # Bad base64 (including non-ASCII) or UTF-8.
            return self._reject(challenge, "Invalid authentication credentials")
        username, separator, password = decoded.partition(":")
        if not separator:
            return self._reject(challenge, "Invalid authentication credentials")
        return HTTPBasicCredentials(username, password)


class HTTPDigest(HTTPBase):
    """``Authorization: Digest <credentials>``, returned as credentials."""

    def __init__(
        self,
        *,
        scheme_name: str | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        self.model = {"type": "http", "scheme": "digest"}
        self._setup(scheme_name, description, auto_error)

    async def __call__(self, request: Request) -> HTTPAuthorizationCredentials | None:
        found = _authorization(request)
        if found is None:
            return self._reject("Digest")
        if found[0].lower() != "digest":
            return self._reject("Digest", "Invalid authentication credentials")
        return HTTPAuthorizationCredentials(*found)


_OAUTH2_FLOW_URLS: dict[str, tuple[str, ...]] = {
    "implicit": ("authorizationUrl",),
    "password": ("tokenUrl",),
    "clientCredentials": ("tokenUrl",),
    "authorizationCode": ("authorizationUrl", "tokenUrl"),
}


def _flows(flows: Any) -> dict[str, dict[str, Any]]:
    if flows is None:
        return {}
    dump = getattr(flows, "model_dump", None)
    if callable(dump):
        flows = dump(by_alias=True, exclude_none=True)
    if not isinstance(flows, Mapping):
        raise TypeError("flows must be a mapping of OAuth2 flows")
    normalized: dict[str, dict[str, Any]] = {}
    for name, flow in flows.items():
        required_urls = _OAUTH2_FLOW_URLS.get(name)
        if required_urls is None or not isinstance(flow, Mapping):
            raise ValueError(f"unsupported OAuth2 flow {name!r}")
        raw = {key: value for key, value in flow.items() if value is not None}
        allowed = {*required_urls, "refreshUrl", "scopes"}
        unknown = set(raw) - allowed
        if unknown:
            raise ValueError(
                f"unsupported OAuth2 flow option {min(unknown)!r} in {name!r}"
            )
        entry: dict[str, Any] = {}
        for url_key in required_urls:
            entry[url_key] = _text(raw.get(url_key), url_key, optional=False)
        if "refreshUrl" in raw:
            entry["refreshUrl"] = _text(raw["refreshUrl"], "refreshUrl", optional=False)
        entry["scopes"] = _scopes(raw.get("scopes"))
        normalized[name] = entry
    return normalized


class OAuth2(SecurityBase):
    """Base OAuth2 security dependency returning the ``Authorization`` header."""

    def __init__(
        self,
        *,
        flows: Any = None,
        scheme_name: str | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        self.model = {"type": "oauth2", "flows": _flows(flows)}
        self._setup(scheme_name, description, auto_error)

    async def __call__(self, request: Request) -> str | None:
        if len(request.headers.getlist("authorization")) > 1:
            raise HTTPException(400, "Multiple authorization headers are not allowed")
        value = request.headers.get("authorization")
        if not value:
            return self._reject("Bearer")
        return value


class _OAuth2Bearer(OAuth2):
    async def __call__(self, request: Request) -> str | None:
        found = _authorization(request)
        if found is None or found[0].lower() != "bearer":
            return self._reject("Bearer")
        return found[1]


class OAuth2PasswordBearer(_OAuth2Bearer):
    """An OAuth2 password-flow bearer token, returned as a string."""

    def __init__(
        self,
        tokenUrl: str,
        scheme_name: str | None = None,
        scopes: Mapping[str, str] | None = None,
        description: str | None = None,
        auto_error: bool = True,
        refreshUrl: str | None = None,
    ) -> None:
        flow: dict[str, Any] = {"tokenUrl": _text(tokenUrl, "tokenUrl", optional=False)}
        if _text(refreshUrl, "refreshUrl") is not None:
            flow["refreshUrl"] = refreshUrl
        flow["scopes"] = _scopes(scopes)
        super().__init__(
            flows={"password": flow},
            scheme_name=scheme_name,
            description=description,
            auto_error=auto_error,
        )


class OAuth2AuthorizationCodeBearer(_OAuth2Bearer):
    """An OAuth2 authorization-code bearer token, returned as a string."""

    def __init__(
        self,
        authorizationUrl: str,
        tokenUrl: str,
        refreshUrl: str | None = None,
        scheme_name: str | None = None,
        scopes: Mapping[str, str] | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        flow: dict[str, Any] = {
            "authorizationUrl": _text(
                authorizationUrl, "authorizationUrl", optional=False
            ),
            "tokenUrl": _text(tokenUrl, "tokenUrl", optional=False),
        }
        if _text(refreshUrl, "refreshUrl") is not None:
            flow["refreshUrl"] = refreshUrl
        flow["scopes"] = _scopes(scopes)
        super().__init__(
            flows={"authorizationCode": flow},
            scheme_name=scheme_name,
            description=description,
            auto_error=auto_error,
        )


class OpenIdConnect(SecurityBase):
    """OpenID Connect discovery URL security dependency."""

    def __init__(
        self,
        *,
        openIdConnectUrl: str,
        scheme_name: str | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        self.model = {
            "type": "openIdConnect",
            "openIdConnectUrl": _text(
                openIdConnectUrl, "openIdConnectUrl", optional=False
            ),
        }
        self._setup(scheme_name, description, auto_error)

    async def __call__(self, request: Request) -> str | None:
        if len(request.headers.getlist("authorization")) > 1:
            raise HTTPException(400, "Multiple authorization headers are not allowed")
        value = request.headers.get("authorization")
        if not value:
            return self._reject("Bearer")
        return value


class APIKeyBase(SecurityBase):
    """Common OpenAPI declaration and missing-key handling for API keys."""

    def __init__(
        self,
        location: str,
        name: str,
        description: str | None,
        scheme_name: str | None,
        auto_error: bool,
    ) -> None:
        self.name = _text(name, "name", optional=False)
        if location not in ("query", "header", "cookie"):
            raise ValueError("API key location must be query, header or cookie")
        self.model = {"type": "apiKey", "in": location, "name": self.name}
        self._setup(scheme_name, description, auto_error)

    def make_not_authenticated_error(self) -> HTTPException:
        return HTTPException(
            401, "Not authenticated", headers={"WWW-Authenticate": "APIKey"}
        )

    def check_api_key(self, api_key: str | None) -> str | None:
        if api_key:
            return api_key
        if self.auto_error:
            raise self.make_not_authenticated_error()
        return None


class _APIKey(APIKeyBase):
    location = ""

    def __init__(
        self,
        *,
        name: str,
        scheme_name: str | None = None,
        description: str | None = None,
        auto_error: bool = True,
    ) -> None:
        super().__init__(self.location, name, description, scheme_name, auto_error)

    def _value(self, request: Request) -> str | None:
        raise NotImplementedError

    async def __call__(self, request: Request) -> str | None:
        return self.check_api_key(self._value(request))


class APIKeyHeader(_APIKey):
    """An API key read from the named request header."""

    location = "header"

    def _value(self, request: Request) -> str | None:
        if len(request.headers.getlist(self.name)) > 1:
            raise HTTPException(400, "Multiple API key headers are not allowed")
        return request.headers.get(self.name)


class APIKeyQuery(_APIKey):
    """An API key read from the named query parameter."""

    location = "query"

    def _value(self, request: Request) -> str | None:
        if len(request.query_params.getlist(self.name)) > 1:
            raise HTTPException(
                400, "Multiple API key query parameters are not allowed"
            )
        return request.query_params.get(self.name)


class APIKeyCookie(_APIKey):
    """An API key read from the named cookie.

    The framework's cookie contract applies: when a cookie name is repeated the
    first one wins and the request is never refused for its cookies.
    """

    location = "cookie"

    def _value(self, request: Request) -> str | None:
        return request.cookies.get(self.name)


# Keep the grant check usable without Pydantic's pattern validator.
try:
    _has_patterns = find_spec("pydantic_core") is not None
except ImportError:
    _has_patterns = False

if _has_patterns:
    _Grant = Annotated[str | None, Form(pattern="^password$")]
    _RequiredGrant = Annotated[str, Form(pattern="^password$")]
else:
    _Grant = Annotated[Literal["password"] | None, Form()]
    _RequiredGrant = Annotated[Literal["password"], Form()]


class OAuth2PasswordRequestForm:
    """The OAuth2 password-grant form, for a token endpoint.

    Use it as ``form: OAuth2PasswordRequestForm = Depends()``. ``scopes`` is
    the space-separated ``scope`` field split into a list.
    """

    def __init__(
        self,
        username: Annotated[str, Form()],
        password: Annotated[str, Form(json_schema_extra={"format": "password"})],
        grant_type: _Grant = None,
        scope: Annotated[str, Form()] = "",
        client_id: Annotated[str | None, Form()] = None,
        client_secret: Annotated[
            str | None, Form(json_schema_extra={"format": "password"})
        ] = None,
    ) -> None:
        self.grant_type = grant_type
        self.username = username
        self.password = password
        self.scopes = scope.split()
        self.client_id = client_id
        self.client_secret = client_secret


class OAuth2PasswordRequestFormStrict(OAuth2PasswordRequestForm):
    """The password-grant form, requiring ``grant_type=password``."""

    def __init__(
        self,
        grant_type: _RequiredGrant,
        username: Annotated[str, Form()],
        password: Annotated[str, Form()],
        scope: Annotated[str, Form()] = "",
        client_id: Annotated[str | None, Form()] = None,
        client_secret: Annotated[str | None, Form()] = None,
    ) -> None:
        super().__init__(
            username=username,
            password=password,
            grant_type=grant_type,
            scope=scope,
            client_id=client_id,
            client_secret=client_secret,
        )


def _register_submodules() -> None:
    """Expose the same classes under the nested security import paths."""
    import sys
    from importlib.machinery import ModuleSpec
    from importlib.util import module_from_spec

    exports = {
        "base": (SecurityBase,),
        "api_key": (APIKeyBase, APIKeyQuery, APIKeyHeader, APIKeyCookie),
        "http": (
            HTTPBasicCredentials,
            HTTPAuthorizationCredentials,
            HTTPBase,
            HTTPBasic,
            HTTPBearer,
            HTTPDigest,
        ),
        "oauth2": (
            OAuth2PasswordRequestForm,
            OAuth2PasswordRequestFormStrict,
            OAuth2,
            OAuth2PasswordBearer,
            OAuth2AuthorizationCodeBearer,
            SecurityScopes,
        ),
        "open_id_connect_url": (OpenIdConnect,),
        "utils": (get_authorization_scheme_param,),
    }
    for name, members in exports.items():
        fullname = f"{__name__}.{name}"
        module = module_from_spec(ModuleSpec(fullname, loader=None))
        module.__all__ = [member.__name__ for member in members]
        for member in members:
            setattr(module, member.__name__, member)
        sys.modules[fullname] = module
        globals()[name] = module


__path__: list[str] = []
_register_submodules()
