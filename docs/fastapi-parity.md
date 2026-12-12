# FastAPI parity

Bessemer supports the familiar FastAPI route decorators, parameter markers,
dependency injection and Pydantic models. Port a route by changing the
imports, then check the differences below before switching servers.

## Compatibility check on 12 December 2026

The local Bessemer 1.0.0 development wheels and FastAPI 0.165.0 with
Starlette 1.7.0 passed **110 shared scenarios** on macOS arm64 CPython
3.13.18 and Linux arm64 CPython 3.13.11 and 3.14.3t. The GIL remained
disabled on 3.14.3t. Each scenario ran against both frameworks. The count
excludes Bessemer-only regressions, import checks, constant comparisons
and 95 additional replays through Starlette's test client. Separate tests
also compare complete generated schemas. The counts describe the tested
contracts, including cases where the frameworks accept different error codes.

| Tested behaviour | Shared scenarios |
| --- | ---: |
| Request binding, dependencies, background tasks and errors | 18 |
| Parameter models and validation options | 13 |
| OpenAPI generation and interactive documentation | 13 |
| Registration, route wrappers, typed bodies and host routing | 9 |
| Request size, multipart limits, CORS and ASGI requests | 7 |
| WebSocket declarations, inputs, dependencies, ASGI messages and HTTP denials | 18 |
| External ASGI hosting, middleware, lifespan, overrides and errors | 7 |
| Generator responses and event streams | 5 |
| Frontends, ASGI messages, responses and uploads | 7 |
| Test client, proxy settings, prepared requests and streams | 7 |
| Migration cases for typed inputs, repeated forms, response models and CORS | 6 |

Bessemer also exposes all 19 public top-level callables and all 78
`HTTP_` and `WS_` values defined directly by the pinned reference.
The test also checks every constructor and marker keyword listed in
`test_application_router_and_marker_keywords`. These checks cover common
application code. See the [remaining differences](#remaining-improvements)
before switching a production application.

To reproduce the comparison, install a local Bessemer wheel in a Python
3.13 virtual environment, then run the following commands at the repository root.

```sh
uv pip install fastapi==0.165.0 starlette==1.7.0 httpx2==2.18.1 python-multipart==0.0.33 pydantic==2.14.4 email-validator==2.4.0
PYTHONPATH=tests/python BESSEMER_REQUIRE_NATIVE=1 BESSEMER_REQUIRE_FASTAPI=1 \
  python -m unittest -v test_fastapi_reference test_parameter_parity test_openapi_parity \
  test_client_options test_docs_options test_frontend_parity test_generator_routes \
  test_registration_parity test_route_limits test_transport_parity \
  test_validation_options test_ws_parity test_websocket_asgi_parity \
  test_asgi_host test_asgi_contracts test_import_parity test_encoder_parity \
  test_migration_inputs test_migration_parity test_host_lifecycle
```

The [shared tests](../tests/python/test_fastapi_reference.py) exercise the native
loopback server for Bessemer and the reference client for FastAPI.
[Hosted tests](../tests/python/test_asgi_host.py) send ASGI calls to both
applications. The [replays](../tests/python/test_asgi_contracts.py) run
existing contracts with Starlette's client in place of Bessemer's.
`BESSEMER_REQUIRE_FASTAPI=1` makes missing comparison packages fail this run.
The Python 3.13 CI job sets the same flag. Bessemer itself has no FastAPI dependency.

## Porting imports

```python
# Before
from fastapi import FastAPI, APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Shop")

# After
from bessemer import FastAPI, APIRouter, Depends, HTTPException, Query, status
from bessemer.responses import HTMLResponse
from bessemer.middleware import CORSMiddleware

app = FastAPI(title="Shop")
```

`FastAPI` is an alias of `App`. Install `bessemer[asgi]` to use the Starlette
adapters for external ASGI hosting, frontends, host routing, WSGI and package-based static files.
`bessemer[pydantic]` enables typed model validation.

| FastAPI import | Bessemer import |
| --- | --- |
| `fastapi` (top-level names) | `bessemer` |
| `fastapi.FastAPI` | `bessemer.FastAPI` (an alias of `bessemer.App`) |
| `fastapi.APIRouter`, `fastapi.routing` | `bessemer.APIRouter`, `bessemer.routing` |
| `fastapi.status` | `bessemer.status` |
| `fastapi.requests` | `bessemer.requests` for `Request` and `HTTPConnection` |
| `fastapi.responses` | `bessemer.responses` |
| `fastapi.exceptions` | `bessemer.exceptions` |
| `fastapi.security` | `bessemer.security` and its `api_key`, `base`, `http`, `oauth2`, `open_id_connect_url` and `utils` imports |
| `fastapi.applications.FastAPI` | `bessemer.applications.FastAPI` |
| `fastapi.openapi.docs`, `fastapi.openapi.utils.get_openapi` | `bessemer.openapi.docs`, `bessemer.openapi.utils.get_openapi` |
| `fastapi.sse` | `bessemer.sse` |
| `fastapi.encoders` | `bessemer.encoders` |
| `fastapi.concurrency` | `bessemer.concurrency` |
| `fastapi.background` | `bessemer.background` |
| `fastapi.datastructures` | `bessemer.datastructures` |
| `fastapi.staticfiles` | `bessemer.staticfiles` |
| `fastapi.websockets` | `bessemer.websockets` |
| `fastapi.middleware.*` | `bessemer.middleware` and its `cors`, `gzip`, `trustedhost`, `httpsredirect` and `wsgi` imports |
| `fastapi.exception_handlers` | `bessemer.exception_handlers` |
| `fastapi.testclient` | `bessemer.testclient` |
| `fastapi.utils.generate_unique_id` | `bessemer.utils.generate_unique_id` |

## Status key

- **Same** means the existing feature supports the listed use.
- **Added** marks a compatibility feature implemented in Bessemer.
- **Differs** identifies behaviour to check when porting.

## Application (`FastAPI` / `App`)

| Feature | Status | Notes |
| --- | --- | --- |
| `title`, `description`, `version`, `openapi_url`, `docs_url`, `dependencies`, `lifespan` | Differs | Docs are opt-in. Setting `docs_url` alone serves a bundled page. Supplying Swagger UI options selects Swagger UI. |
| `summary`, `terms_of_service`, `contact`, `license_info`, `openapi_tags`, `servers`, `openapi_external_docs` | Added | Written to the OpenAPI document as FastAPI does. |
| `exception_handlers={...}`, `middleware=[Middleware(...)]` | Added | |
| `on_startup`, `on_shutdown`, `app.on_event(...)`, `add_event_handler` | Added | Run as one lifespan. As in Starlette, they cannot be combined with `lifespan=`. |
| `default_response_class`, `responses`, `deprecated`, `include_in_schema`, `generate_unique_id_function`, `redirect_slashes`, `root_path`, `root_path_in_servers` | Added | Same precedence as FastAPI: route, then router, then inclusion, then app. `root_path` sets `request.scope["root_path"]`, `request.base_url`, `request.url_for`, the docs page OpenAPI URL, and (unless `root_path_in_servers=False`) the first OpenAPI `servers` entry. |
| `redoc_url`, `swagger_ui_*` | Added | ReDoc, Swagger UI options, OAuth initialisation and the redirect page respect the configured prefix. These UIs load external assets. |
| `debug` | Differs | Only `False`. Errors are logged by the worker, never sent to clients. |
| `strict_content_type` | Differs | Set it on the app or a router. The default requires a JSON media type. Bessemer can return 415 where the reference returns 422. |
| `routes=`, `webhooks`, `callbacks`, `separate_input_output_schemas` | Added | Callbacks and webhooks describe the OpenAPI contract. Bessemer does not send outbound requests for them. |
| `telemetry=` | Differs | Supply OpenTelemetry providers explicitly with `bessemer[otel]`. The instrumentation covers Python dispatch. Native-only routes and network delivery are outside the spans. `auto_configure=True` is rejected. |
| `frontend()`, `host()` | Differs | Frontend files and host-bound HTTP ASGI apps act as fallbacks after explicit routes. Use one fallback per path. |
| `app.get/post/put/patch/delete/head/options/trace`, `api_route`, `add_api_route`, `add_route` | Added | `methods=["QUERY"]` also works. A plain `add_route` endpoint receives a request. |
| `app.websocket`, `app.add_api_websocket_route` | Same/Added | |
| `app.include_router(...)` | Same | Now also takes `default_response_class`, `responses`, `deprecated`, `include_in_schema`, `generate_unique_id_function`. Including another `App` (or its `.router`) takes its routes and lifespan only, as in FastAPI, but raises `TypeError` when that app has exception handlers, middleware, mounts, dependency overrides or server options, which FastAPI drops silently; use `mount` for those. |
| `app.mount(path, app, name=)` | Same/Added | Takes a Bessemer `App`, `StaticFiles` or any ASGI app (Starlette, a FastAPI app, Django, a plain ASGI callable). See [mounted ASGI apps](#mounted-asgi-apps). |
| `app.exception_handler(...)`, `app.add_exception_handler(...)` | Same/Added | Status-code keys (`@app.exception_handler(404)`, or an `http.HTTPStatus` member) added. A handler for `Exception` or `500` is the catch-all for unhandled exceptions; like one for `ValueError`, it does not replace the built-in handling of `HTTPException` and `RequestValidationError`. A handler may return a `StreamingResponse`. |
| `app(scope, receive, send)`, `app.asgi(...)` | Added | External asyncio ASGI hosts support HTTP, WebSockets and lifespan. See [hosting](application-api.md#external-asgi-hosting) for limits and settings. |
| `app.middleware("http")` | Differs | External ASGI hosting wraps HTTP routing, including docs and 404 responses. On the native server it wraps Python routes only. Native static files, health, metrics, documentation and early rejections bypass it. See [HTTP middleware](application-api.md#http-middleware). |
| `app.add_middleware(cls, **options)` | Added | Native, `BaseHTTPMiddleware` and standard ASGI middleware. See [middleware](#middleware). |
| `app.routes` | Differs | Read-only `APIRoute` descriptions. Routes compile once, so setting `route.operation_id` raises; use `generate_unique_id_function`. |
| `app.url_path_for`, `app.state`, `app.openapi()` | Same | Replacing `app.openapi` with a function does not change the served document. |
| `app.router` | Added | Returns `self` (`App` is a `Router` subclass), exposing `routes`, `lifespan_context`, `on_startup`, `on_shutdown`, `dependencies`, `redirect_slashes`, `url_path_for` and `include_router`. |
| Lifespan yielding a state dict | Added | Each request's `request.state` (and `websocket.state`) starts as a shallow copy of the yielded mapping, as in Starlette. Mounted apps see the outermost app's state. Yielding anything but a mapping or `None` fails startup. |

## Routers and route options (`APIRouter`)

`APIRouter` is `bessemer.Router` under FastAPI's name.

| Feature | Status | Notes |
| --- | --- | --- |
| `prefix`, `tags`, `dependencies` | Same | |
| `default_response_class`, `responses`, `deprecated`, `include_in_schema`, `generate_unique_id_function`, `on_startup`, `on_shutdown`, `redirect_slashes`, `lifespan` | Added | A router's `lifespan` (and `on_startup`/`on_shutdown` handlers) joins the app's when it is included, preserving FastAPI's entry/exit order and state merging. |
| `routes=`, `route_class`, `callbacks`, `default`, `strict_content_type`, `dependency_overrides_provider` | Differs | `get_route_handler()` wrappers can inspect the request and change response headers or status. The inner response body stays native. The default ASGI app serves unmatched HTTP paths. |
| Route `status_code`, `dependencies`, `response_model`, `response_model_*`, `tags`, `summary`, `description`, `operation_id`, `include_in_schema`, `name` | Added | Include and exclude accept sets, dictionaries and lists of field names. |
| Route `response_class` | Added | `JSONResponse`, `ORJSONResponse` and `UJSONResponse` keep the native JSON encoder. Other classes wrap return values that are not already a `Response`, as FastAPI does. |
| Route `responses`, `deprecated`, `response_description`, `openapi_extra`, `generate_unique_id_function` | Added | `responses` accepts `{"model": Model}` entries. |
| Route `callbacks`, `form_limits`, `max_body_size` | Added | Route settings take precedence over router and application defaults. Form limits merge by key. Server ceilings still apply to buffered and disk-spooled bodies. |
| Route `timeout` | Bessemer only | A per-route deadline. |
| `{name:path}`, `{name:int}`, `{name:float}`, `{name:uuid}`, `{name:str}` path converters | Added | A value that does not match `int`, `float` or `uuid` is a 404, checked natively after the route lookup. The handler's annotation decides the value's type, as in FastAPI. `{name:path}` must be the last segment and matches slashes and an empty remainder (`/files/`). Unlike Starlette, routes do not fall through: `/items/{id:int}` and `/items/{name}` together fail at startup. The OpenAPI document writes plain `{name}`. Custom converters (`register_url_convertor`) are not supported. |
| Several methods on one route | Differs | Each method is its own route, so each gets its own operation ID. |

### Generated clients

For FastAPI operation IDs and named Pydantic components, opt in when
constructing the application. The default retains the Bessemer 1.x operation
IDs and inline model schemas for existing clients.

```python
from bessemer import App
from bessemer.utils import generate_unique_id

app = App(generate_unique_id_function=generate_unique_id)
```

An application-level custom `generate_unique_id_function` also enables named
components. Form references use normalised keys while the operation IDs
keep their original punctuation. The compatibility mode retains body
constraints and computed output fields, shares definitions across inputs
and responses, resolves name collisions and respects
`separate_input_output_schemas`. The
[client schema tests](../tests/python/test_openapi_parity.py) compare
operations and components. In a five-route inventory example,
`openapi-python-client` 0.30.0 produced byte-identical 25-file clients.
Both clients successfully parsed five 200 responses and a 422 over loopback
against Bessemer. With distinct models sharing a title, the generator
warned and omitted some parsers for both frameworks. Give each model a
unique title before generating clients.

## Parameters

| Feature | Status | Notes |
| --- | --- | --- |
| `Path`, `Query`, `Header`, `Cookie`, `Body`, `Form`, `File`, as defaults or in `Annotated` | Same | Required `...` defaults work. |
| `alias`, `description`, `deprecated`, `gt`, `ge`, `lt`, `le`, `min_length`, `max_length`, `pattern`, `convert_underscores` | Same | Constraints run natively in Rust. |
| `title`, `examples`, `openapi_examples`, `json_schema_extra`, `include_in_schema` | Added | Documentation only. |
| `regex`, `example` | Added | FastAPI's deprecated spellings of `pattern` and `examples`. |
| `pattern` as a compiled `re.Pattern` | Added | Flags are refused, since only the source string reaches the validator; use inline flags such as `(?i)`. |
| `Body(media_type=...)` | Added | Must be JSON (`application/json` or `application/*+json`). |
| Blank form fields | Same | An empty scalar counts as missing. Required fields return 422 and optional fields use their defaults. Lists in Pydantic form models preserve empty entries. |
| Repeated form fields | Same | Declare a list to preserve submission order. A scalar uses the last value. Each occurrence counts towards the field limit. |
| Pydantic scalar types and nullable unions | Added | Email, URL and IP inputs use Pydantic validation. Install `email-validator` for `EmailStr`. A union such as `int \| str \| None` accepts a `None` default. |
| `Form(media_type=...)`, `File(media_type=...)` | Added | Sets the documented request encoding. `Form` takes urlencoded or `multipart/form-data`, and `File` only multipart; anything else is refused. The server parses either encoding whatever is declared. |
| `default_factory`, `multiple_of`, `strict`, `discriminator`, `validation_alias`, `serialization_alias` | Added | Supported on `Parameter` markers and `pydantic.Field(...)`. `validation_alias` must be a `str` on parameters. |
| `max_digits`, `decimal_places`, `allow_inf_nan`, `alias_priority`, `union_mode`, `fail_fast`, `validate_default` | Added | Pydantic validates supported targets. Inapplicable or invalid options fail during declaration or build. |
| `Body(embed=True)`, several body parameters | Added | Embedded parameters share one generated `Body_<operationId>` model, documented as FastAPI does, with errors at `["body", "<name>", ...]`. Bodies with exact field types still take the native model path; constraints on an embedded field send that route through Pydantic. Embedded scalars are coerced as in FastAPI. Requires Pydantic. |
| `Annotated[..., pydantic.Field(...)]` on a parameter | Added | Converted to the matching `Path`, `Query` or `Body` marker. |
| `Annotated[..., AfterValidator/BeforeValidator/PlainValidator/WrapValidator]` | Added | Validated through Pydantic's `TypeAdapter` on scalar, sequence and model inputs. |
| `Query()` and `Header()` sequences | Added | Declare repeated parameters explicitly. A bare typed list is a JSON body. |
| Pydantic model parameters (`Annotated[Model, Query()]`, `Header()`, `Cookie()`, `Form()`) | Added | Extracts scalar and sequence fields from `query_params`, `headers` (honouring `convert_underscores`), `cookies` or `await request.form()`, supports optional `Query(default=None)` models and `model_config = {"extra": "forbid"}`, and documents fields in OpenAPI. |
| Typed JSON collections and unions | Added | Pydantic validates nested lists, dictionaries and mixed union types. Unannotated parameters also bind by name and default. |
| `datetime.time`, `datetime.timedelta`, `decimal.Decimal` scalar inputs | Added | Validated and serialized (`timedelta` as total seconds, `time` as ISO 8601, `Decimal` as string/number) in parameters, bodies and `jsonable()`. |
| `response: Response` parameter injection | Added | Handlers and dependencies declaring `response: Response` receive an injectable `Response` whose headers, cookies and explicit `status_code` merge into the final response. |

## Dependencies

| Feature | Status | Notes |
| --- | --- | --- |
| `Depends(dependency, use_cache=)`, sub-dependencies, classes, `yield` dependencies, `dependencies=[...]` | Same | The first result seeds the request cache even with `use_cache=False`. Subsequent fresh calls leave that result in place. Uncached children still run when their parent is cached. |
| `dependency_overrides` | Differs | Overrides keep the original dependency's cache identity. Bessemer compiles them at startup. Restart the test client after changing them. |
| `Depends(scope="function")` | Added | Cleanup follows the handler and precedes streaming or background tasks. |
| `Depends(max_concurrency=...)`, `Security(max_concurrency=...)` | Added | Each declaration has its own per-event-loop limit. Reuse a marker to share it. A generator holds its slot through cleanup. |
| `Depends(dependency)` written with a bound method | Same | The callable itself identifies a dependency, so `Depends(db.session)` written in several places is one dependency per request (and one `scope="app"` resource), while methods of different instances stay separate. An unhashable callable is identified by the object. |
| `Depends(scope="request")` | Differs | Explicit request scope and limited generators defer request cleanup until after delivery and background work. Ordinary unscoped generators still close before delivery for buffered responses without tasks. |
| `Depends(scope="app")` | Bessemer only | One cached instance per worker. |
| `Security(dependency, scopes=)`, `SecurityScopes` | Same | Cache identity uses the set of scopes. A dependency that does not consume scopes can share its result across checks. |

## Request

| Feature | Status | Notes |
| --- | --- | --- |
| `method`, `path_params`, `state`, `app`, `body()`, `json()`, `url_for()` | Added | `url_for` returns a `URL`. Repeated `json()` calls reuse the parsed value. The native parser rejects non-finite numbers. |
| `cookies` | Differs | The native parser ignores malformed pairs and keeps the first cookie for a repeated name. |
| `HTTPConnection` | Added | Accepts an ASGI scope and works in HTTP and WebSocket dependencies. |
| `headers` | Differs | With a repeated header, `headers.get(name)` and `headers[name]` return the **last** value; Starlette's `Headers` returns the **first** (checked against `starlette==1.7.0`). `getlist(name)` returns every value, in order, as in Starlette. Code that reads an identity header a proxy sets (`X-Forwarded-For`, `X-Forwarded-User`, `X-Real-IP`) must decide which value it trusts, for example with `getlist`, rather than assume the first. |
| `url`, `base_url` | Added | Now a `URL`: a `str` subclass with `scheme`, `hostname`, `port`, `path`, `query`, `replace()` `include_query_params()`, `replace_query_params()` and `remove_query_params()`. |
| `query_params` | Added | Now a `QueryParams` with `getlist()` and `multi_items()`. It is parsed on first use, which is also slightly faster for handlers that never read it. |
| `client` | Differs | `Address` exposes `.host` and `.port`. A supplied ASGI scope or test client can provide a port. The native transport supplies only the IP. |
| `form()` | Differs | Supports `await` and `async with`. The first call controls `max_fields`, `max_files` and `max_part_size`. The default text limit follows the server body limit. Parses the buffered body off the event loop with the native grammar and limits (CRLF line endings, 1,000 parts, 8 KiB and 16 headers per part), or a 400. No `Content-Transfer-Encoding` decoding, which RFC 7578 deprecates. Prefer `Form()`/`File()` parameters, which are parsed natively. |
| `stream()` | Differs | Native requests yield a buffered body. Direct ASGI requests consume incoming chunks until the final message. |
| `scope`, `session`, `auth`, `user` | Added | `scope` is the ASGI scope as ASGI middleware passed it on, or one built from the request on first use. `session` needs `SessionMiddleware`, and `auth`/`user` need `AuthenticationMiddleware`, as in Starlette. |
| `state` | Added | Now created on first use, seeded from the lifespan state. |
| `is_disconnected()`, `receive` | Added | `receive()` yields `{"type": "http.request", "body": ..., "more_body": False}` then waits for the native disconnect signal to return `{"type": "http.disconnect"}`. `is_disconnected()` reads the native invocation's `disconnected` flag (`True` once the client disconnects) while deadline, shutdown and lane cancellations still propagate as `CancelledError`. |
| `send_push_promise` | Added | Forwards an ASGI push message only when the scope advertises the extension. |

## Responses

| Feature | Status | Notes |
| --- | --- | --- |
| `Response`, `JSONResponse`, `HTMLResponse`, `PlainTextResponse`, `RedirectResponse`, `StreamingResponse` | Same | `status_code` takes an `int` or an `http.HTTPStatus` member. `Headers(other_headers)` copies repeated fields. |
| `Response.render()`, `init_headers()`, `JSONResponse.body` | Differs | Custom rendering is supported. Built-in JSON responses use the native encoder on delivery and render lazily when reading `body`. |
| `background=` on every response | Added | Runs with the request's background tasks. |
| `JSONResponse(media_type=)` | Added | |
| `set_cookie(partitioned=)`, `delete_cookie(partitioned=)` | Added | Partitioned cookies must be `Secure`. |
| `FileResponse` | Added | Served natively on the static-file path in 64 KiB chunks with `Content-Disposition`, `ETag`, `Last-Modified`, `Accept-Ranges: bytes`, conditional requests (`If-None-Match`, `If-Modified-Since` -> `304`) and single byte ranges (`Range`, `If-Range` -> `206` / `416`). |
| `ORJSONResponse`, `UJSONResponse` | Added | Names only: Bessemer already encodes JSON natively in Rust, with no extra package. |
| Generator handlers, `EventSourceResponse`, `ServerSentEvent` | Added | Sync and async generators default to JSON Lines. Choose `EventSourceResponse` for server-sent events or `StreamingResponse` for raw chunks. |
| Return a value, return a `Response` directly, `response_model` | Same | |

## Exceptions

| Feature | Status | Notes |
| --- | --- | --- |
| `HTTPException(status_code, detail, headers)` | Same | `detail` now defaults to the status phrase, as in FastAPI. `status_code` takes an `int` or an `http.HTTPStatus` member. `@app.exception_handler(StarletteHTTPException)` also handles `bessemer.HTTPException`. |
| Logging of unhandled exceptions | Differs | Only an error that no handler for its class answered is logged, once, at `ERROR`. The traceback lists each frame's file, line and function and the exception class names (chained causes included) but no exception messages and no source lines, and `record.exc_info` is not set, so a secret or request data in a message does not reach the log. |
| `RequestValidationError` | Differs | `errors()` and `.body` added. Entries carry `loc`, `type` and a generic `msg`. The submitted `input` is deliberately not echoed back. |
| `WebSocketException(code, reason)`, `WebSocketRequestValidationError`, `FastAPIError` | Added | |
| `ResponseValidationError` | Added | Raised with `errors()` (`loc` starting at `["response"]`) and `body` when `response_model` or return-annotation validation fails; answers `500` unless handled by `@app.exception_handler(ResponseValidationError)` or the catch-all handler. A `ValueError` handler does not take it. |
| `bessemer.exception_handlers` (`http_exception_handler`, `request_validation_exception_handler`, `websocket_request_validation_exception_handler`) | Added | Matches `fastapi.exception_handlers` for custom exception handlers that delegate back to the default formatter. |

## Middleware

`app.add_middleware(cls, **options)` and `App(middleware=[Middleware(cls, ...)])`
accept these classes from `bessemer.middleware` (and submodules `bessemer.middleware.{cors,gzip,trustedhost,httpsredirect}`).

| Class | Status | Notes |
| --- | --- | --- |
| `CORSMiddleware` | Differs | Native CORS accepts `allow_private_network` and bounded full-match `allow_origin_regex` patterns compiled by Rust. Credentialed wildcard origins remain invalid. WebSocket cookie handshakes require explicit origins. |
| `GZipMiddleware` | Added | Native gzip honours `minimum_size` and `compresslevel` for buffered and streamed responses. `App(compression=...)` can also enable Brotli. |
| `TrustedHostMiddleware` | Added | Configures native host checks. The `www.` redirect is not performed. |
| `HTTPSRedirectMiddleware` | Differs | Redirects `http` requests for Python routes to `https` with `307 Temporary Redirect`. It runs as HTTP middleware, so requests that never enter HTTP middleware are not redirected: WebSocket handshakes, static files, the OpenAPI document and docs page, health and metrics. Redirect those at the proxy or load balancer. |
| `BaseHTTPMiddleware` subclasses | Added | `dispatch(request, call_next)` runs as `@app.middleware("http")`. As in Starlette, `call_next` returns the response of an error that an exception handler answered and raises an error that none did; see [HTTP middleware](application-api.md#http-middleware) for the differences. |
| Any other ASGI middleware (`SessionMiddleware`, `AuthenticationMiddleware`, Starlette's own `GZipMiddleware`, third-party classes) | Added | See [ASGI middleware](#asgi-middleware). |
| `Middleware` from `starlette.middleware` / `fastapi.middleware` in `App(middleware=[...])` | Added | Accepted as well as Bessemer's. |

### ASGI middleware

The native server recognises Starlette's exact `CORSMiddleware` class
before route matching. An allowed preflight through either CORS middleware
returns 200 with `OK`. The native `App(cors=...)` setting keeps its 204
response. A denied preflight can return 403 where Starlette returns 400.
Use an explicit origin list with credentials. A subclass runs as custom
ASGI middleware.

With an [external ASGI server](application-api.md#external-asgi-hosting),
application middleware runs in registration order with the last added
outermost. HTTP middleware runs before binding, and ASGI middleware can
handle lifespan and WebSocket events.

On Bessemer's native server, any class outside the list above is treated as standard ASGI
middleware and instantiated once per worker as `cls(app, *args, **kwargs)`,
the last added outermost, as in Starlette. It wraps every Python HTTP route,
and differs from Starlette in these ways:

- It runs outside all `@app.middleware("http")` and `BaseHTTPMiddleware`
  middleware, whatever order they were added in.
- The native router has already matched the route and parsed its
  parameters, so a middleware that rewrites `scope["path"]`, headers or the
  body does not change which route runs or what it receives. What it adds to
  the scope (`session`, `user`, `auth`, `state`) reaches the route through
  `request.scope`, `request.session` and so on.
- The request body arrives as one `http.request` message. A multipart body
  spooled to disk for `File()` parameters is not passed through it.
- Native routes (static files, health, metrics, the OpenAPI documents) and
  WebSockets do not pass through it.
- A route error that no exception handler answered is raised out of the
  application it wraps, as from a Starlette app. There is no
  `ServerErrorMiddleware` in the stack: if no middleware answers the error,
  the catch-all handler (for `Exception` or `500`) or the built-in `500`
  does, after the outermost middleware has seen it. Once middleware sends
  `http.response.start`, the native transport can send those headers. An
  exception during the remaining body ends the stream. A middleware that
  answers an error should return after sending its response.
- It can only be added to the outermost app, not to a mounted `App`.
- It moves every Python route of the app off the native fast path, since
  each request becomes an ASGI call. An app without ASGI middleware is
  unaffected. Prefer the native `CORSMiddleware`, `GZipMiddleware` and
  `TrustedHostMiddleware` from `bessemer.middleware` where they fit.

### Mounted ASGI apps

`app.mount("/legacy", asgi_app, name="legacy")` serves every request under
`/legacy` (any method but `TRACE`) through the ASGI app, with `path` the full
path and `root_path` the prefix, as Starlette's `Mount` sets them. The app's
HTTP and ASGI middleware wrap it, and `url_path_for("legacy", path="/x")`
builds its URLs. A response sent in several body messages is streamed to the
client. As in Starlette, the mounted app's own lifespan does not run; give
its startup work to the outermost app. Requests to the mount enter Python,
so it is a compatibility path rather than a fast one.

## WebSockets

Handshake dependencies run before validation of later endpoint inputs.
A registered HTTP exception handler can supply the denial response.
Typed sends require an accepted socket and fail during an HTTP denial.

| Feature | Status | Notes |
| --- | --- | --- |
| `accept(subprotocol=)`, `send_text/bytes/json`, `receive_text/bytes/json`, `iter_*`, `close`, `WebSocketDisconnect` | Same | `receive_json(mode=)` accepts `"text"` or `"binary"`, matching `send_json(mode=)`. |
| `url`, `base_url`, `app`, `state`, `scope`, `accept(headers=)`, `send(message)`, `client_state`, `application_state`, `WebSocketState` | Added | `accept(headers=)` writes extra handshake headers natively. `send(message)` accepts ASGI `websocket.accept`, `websocket.send` and `websocket.close` dicts. `WebSocketState` is in `bessemer.websockets`. |
| Typed handler parameters | Added | Path, query, header and cookie values support validation and dependency injection. |
| Raw `receive()` | Differs | A native socket returns `str` or `bytes` by default. Use `receive_asgi()` or `receive(asgi=True)` for ASGI message dictionaries on either transport. Hosted sockets use dictionaries by default. |
| `send_denial_response()`, HTTP errors before acceptance | Added | Native HTTP/1.1 and extended CONNECT support HTTP denials, including chunked ASGI messages. An external host needs the `websocket.http.response` extension. See [WebSockets](application-api.md#websockets). |

## Other modules

| Feature | Status | Notes |
| --- | --- | --- |
| `BackgroundTasks.add_task` | Same | Runs after response delivery, in registration order. Sync tasks use the bounded pool; errors are logged. Admission remains held through tasks and dependency cleanup. |
| `bessemer.background.BackgroundTask` | Added | A task and a `BackgroundTasks(tasks=[...])` collection are both awaitable by calling them, for example `await tasks()`. |
| `bessemer.security`: `HTTPBearer`, `HTTPBasic`, `OAuth2PasswordBearer`, `OAuth2AuthorizationCodeBearer`, `APIKeyHeader/Query/Cookie`, `OAuth2PasswordRequestForm(Strict)` | Same | |
| `HTTPDigest`, `OAuth2`, `OpenIdConnect`, `SecurityBase` | Added | |
| `UploadFile` | Added | Supply a binary stream positionally or with `file=`. Native spooled uploads remain read-only. |
| `status` | Added | Every Starlette name, plus older names such as `HTTP_422_UNPROCESSABLE_ENTITY`. |
| `jsonable_encoder` | Added | Pydantic models, dataclasses, enums, dates, UUIDs, decimals, paths and containers, with the same options. |
| `run_in_threadpool`, `iterate_in_threadpool` | Added | |
| `StaticFiles` | Differs | Uses native serving for a directory and Starlette for package searches. `follow_symlink=True` is refused. |
| `TestClient` | Differs | Use the context manager to start the native server. Supports prepared requests, Basic auth, proxy prefixes, peer addresses, incremental streams and optional HTTPX2 SSE decoding. Set `raise_server_exceptions=True` to re-raise Python HTTP errors. Trio and custom backend options are unsupported. |

## Historical performance measurements

The November measurements below predate the December compatibility fixes.
The original implementation used the following optimisations.

- Every new option is read when routes are registered or when the app
  builds, and stored in the compiled route or the OpenAPI document.
- `response_class` wraps only the routes that set a non-JSON class.
- Response `background` reuses the existing `isinstance` check on the
  lean path, so a handler returning a `dict` does the same work as before.
- Status-code exception handlers are looked up only after an exception.
- `CORSMiddleware`, `GZipMiddleware` and `TrustedHostMiddleware` configure
  native controls instead of adding Python middleware.
- `request.query_params` is now parsed on first use rather than on every
  request with a query string.
- Path converters are compiled into the route table; a route without them
  pays one emptiness check after the lookup.
- Embedded body parameters add one `is None` check to argument validation
  for routes that validate inputs.

Measured with the `benchmarks/compare` harness, main and this change were
within run-to-run noise on every route, with unchanged p99 latency
([results](../benchmarks/results/2026-11-05/fastapi-parity/)).
Adding ASGI middleware, ASGI mounts and lifespan state was checked the same
way and was also within noise
([results](../benchmarks/results/2026-11-05/asgi-interop/)), as were path
converters, embedded bodies and the `FastAPI` alias
([results](../benchmarks/results/2026-11-05/fastapi-gaps/)).

## Other differences

- Use a nullable annotation for a `None` default. A standalone integer
  JSON body requires a number. FastAPI can also convert a digit string.
  Pydantic response models read attributes on returned objects and
  filter undeclared fields, including fields on nested objects.

- A scalar `Header()` parameter rejects repeated fields. A scalar inside
  a Pydantic header model reads the first value. Declare a list to keep
  every value. The native `accept-encoding` and `x-request-id` headers
  are excluded from model extras unless explicitly declared.
- With an all-default form model, both servers accept an empty request.
  Bessemer's legacy schema marks the request body optional. In
  [client compatibility mode](#generated-clients), a model parameter
  with no default is required in OpenAPI, matching FastAPI 0.165.0.
- `RequestValidationError` describes the failed inputs without returning
  their submitted values. The native scalar parser can return its first
  error before Python dependencies execute.

## Remaining improvements

1. **Deployment coverage.** The hosted checks cover asyncio and a live
   Uvicorn loopback run. Exercise the application's proxy, middleware,
   streaming load and shutdown behaviour on its intended server. Native
   transport settings and admission budgets remain specific to Bessemer.
2. **Client generation.** Check generated clients for duplicate model
   titles and stable names before moving an existing API to named schemas.
   Extensions that import FastAPI's private dependency or OpenAPI models
   still require adaptation.
3. **Transport differences.** An abandoned idle native HTTP/1 stream can
   observe disconnect only at its next write or timeout. Native test
   client timeouts share one socket deadline. Cookies set manually are
   limited to the base host.
4. **Release qualification.** The [GCP run](production-readiness.md#gcp-comparison-of-the-local-build)
   compared an optimised local build against the published wheel on
   standard and free-threaded Python. Repeat the 256-model response
   measurement with longer rounds to investigate the free-threaded
   single-worker change. All four Windows supervisor tests passed on
   [Python 3.12](https://github.com/CodeHalwell/bessemer/actions/runs/48992594719/job/150690343503)
   and [3.13](https://github.com/CodeHalwell/bessemer/actions/runs/48992594719/job/150690343530)
   at `a8e76e6`, before the 1.1.0 version bump.

Keep the existing protections against debug tracebacks, credentialed
wildcard origins and static files outside the configured tree.
