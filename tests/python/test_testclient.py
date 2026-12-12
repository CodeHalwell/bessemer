"""The in-process test client and dependency overrides."""

import asyncio
import http.client
import http.cookiejar
import select
import signal
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from unittest import mock

from bessemer import App, Depends, HTTPException, Query, RedirectResponse, Request
from bessemer.testclient import TestClient


def database():
    return "real"


def current_user():
    raise HTTPException(401, "Not authenticated")


def build_app(events):
    @asynccontextmanager
    async def lifespan(app):
        events.append("startup")
        yield
        events.append("shutdown")

    app = App(lifespan=lifespan, allowed_hosts=["testserver"])

    @app.get("/items/{item_id}")
    async def read_item(item_id: int, q: str = "none", db=Depends(database)):  # noqa: B008
        return {"id": item_id, "q": q, "db": db}

    @app.get("/me")
    async def me(user=Depends(current_user)):  # noqa: B008
        return {"user": user}

    @app.post("/echo")
    async def echo(payload: dict):
        return payload

    @app.post("/raw")
    async def raw(request: Request):
        return {
            "body": (await request.body()).decode(),
            "type": request.headers.get("content-type"),
            "custom": request.headers.get("x-custom"),
            "cookie": request.cookies.get("theme"),
        }

    @app.post("/login")
    async def login():
        response = RedirectResponse("/session", status_code=303)
        response.set_cookie("session", "abc")
        return response

    @app.get("/session")
    async def session(request: Request):
        return {"session": request.cookies.get("session")}

    @app.post("/logout")
    async def logout():
        response = RedirectResponse("https://elsewhere.example/")
        response.delete_cookie("session")
        return response

    return app


class TestClientTests(unittest.TestCase):
    def test_https_override_reaches_nested_mounts_and_is_reset(self):
        from bessemer.middleware import HTTPSRedirectMiddleware

        app, child, nested = App(), App(), App()
        app.add_middleware(HTTPSRedirectMiddleware)

        @app.get("/scheme")
        @child.get("/scheme")
        @nested.get("/scheme")
        async def scheme(request: Request):
            return request.scheme

        child.mount("/nested", nested)
        app.mount("/child", child)
        with TestClient(
            app, base_url="https://testserver", follow_redirects=False
        ) as client:
            for path in ("/scheme", "/child/scheme", "/child/nested/scheme"):
                with self.subTest(path=path):
                    reply = client.get(path)
                    self.assertEqual(reply.status_code, 200)
                    self.assertEqual(reply.json(), "https")
                    self.assertEqual(
                        client.get("http://testserver" + path).status_code, 307
                    )

    def test_https_override_stays_on_its_own_test_server(self):
        parent, child = App(), App()
        parent.mount("/child", child)
        entered, release = threading.Event(), threading.Event()

        @child.get("/scheme")
        async def scheme(request: Request):
            return request.scheme

        @child.get("/hold")
        async def hold(request: Request):
            entered.set()
            await asyncio.to_thread(release.wait, 5)
            return request.scheme

        with (
            TestClient(parent, base_url="https://testserver") as secure,
            TestClient(child) as plain,
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            pending = executor.submit(secure.get, "/child/hold")
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(plain.get("/scheme").json(), "http")
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=5).json(), "https")

    def setUp(self):
        self.events = []
        self.app = build_app(self.events)

    def test_requests_reach_the_native_server_with_lifespan(self):
        with TestClient(self.app) as client:
            self.assertEqual(self.events, ["startup"])
            response = client.get("/items/3", params={"q": "x"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.is_success)
            self.assertEqual(response.json(), {"id": 3, "q": "x", "db": "real"})
            self.assertEqual(response.headers["content-type"], "application/json")
            # Validation and routing errors come from the native server.
            self.assertEqual(client.get("/items/nope").status_code, 422)
            self.assertEqual(client.get("/missing").status_code, 404)
            self.assertEqual(
                client.post("/echo", json={"a": [1, 2]}).json(), {"a": [1, 2]}
            )
            with self.assertRaises(AssertionError):
                client.get("/missing").raise_for_status()
        self.assertEqual(self.events, ["startup", "shutdown"])

    def test_bodies_headers_and_cookies(self):
        with TestClient(
            self.app, headers={"X-Custom": "client"}, cookies={"theme": "dark"}
        ) as client:
            form = client.post("/raw", data={"a": "1", "b": ["2", "3"]}).json()
            self.assertEqual(form["body"], "a=1&b=2&b=3")
            self.assertEqual(form["type"], "application/x-www-form-urlencoded")
            self.assertEqual(form["custom"], "client")
            self.assertEqual(form["cookie"], "dark")
            text = client.post(
                "/raw",
                content="plain",
                headers={"Content-Type": "text/plain", "X-Custom": "request"},
                cookies={"theme": "light"},
            ).json()
            self.assertEqual(
                text,
                {
                    "body": "plain",
                    "type": "text/plain",
                    "custom": "request",
                    "cookie": "light",
                },
            )
            with self.assertRaises(ValueError):
                client.post("/raw", json={}, content="x")

    def test_redirects_and_the_cookie_jar(self):
        with TestClient(self.app) as client:
            response = client.post("/login")
            self.assertEqual(response.json(), {"session": "abc"})
            self.assertEqual([item.status_code for item in response.history], [303])
            self.assertEqual(response.url, "http://testserver/session")
            self.assertEqual(client.cookies, {"session": "abc"})
            # A redirect off the application host is returned, not followed.
            response = client.post("/logout")
            self.assertEqual(response.status_code, 307)
            self.assertNotIn("session", client.cookies)
            # A redirect that drops the body also drops its explicit length.
            response = client.post(
                "/login", content="x" * 8, headers={"Content-Length": "8"}, timeout=5
            )
            self.assertEqual(response.json(), {"session": "abc"})
            manual = client.post("/login", follow_redirects=False)
            self.assertEqual(manual.status_code, 303)
            self.assertTrue(manual.is_redirect)
            self.assertEqual(manual.cookies, {"session": "abc"})

    def test_a_base_url_prefix_applies_once(self):
        app = App()

        @app.get("/api/start")
        async def start():
            return RedirectResponse("next")

        @app.get("/api/next")
        async def next_page():
            return {"ok": True}

        with TestClient(app, base_url="http://testserver/api") as client:
            response = client.get("/start")
            self.assertEqual(response.json(), {"ok": True})
            self.assertEqual(response.url, "http://testserver/api/next")
            self.assertEqual(response.history[0].url, "http://testserver/api/start")

    def test_host_checks_apply_to_the_base_url(self):
        with TestClient(self.app, base_url="http://other.example") as client:
            self.assertEqual(client.get("/items/1").status_code, 400)

    def test_server_options_reach_the_native_limits(self):
        with TestClient(self.app, server_options={"max_body_size": 16}) as client:
            self.assertEqual(
                client.post("/echo", json={"long": "x" * 32}).status_code, 413
            )
        with self.assertRaises(ValueError):
            TestClient(self.app, server_options={"port": 1})

    def test_requests_need_a_started_client(self):
        client = TestClient(self.app)
        with self.assertRaises(RuntimeError):
            client.get("/items/1")
        client.start()
        try:
            self.assertEqual(client.get("/items/1").status_code, 200)
        finally:
            client.close()
        client.close()  # Idempotent.

    def test_startup_failures_are_raised_from_enter(self):
        @asynccontextmanager
        async def broken(app):
            raise RuntimeError("database unavailable")
            yield

        app = App(lifespan=broken)

        @app.get("/")
        async def index():
            return {}

        with self.assertRaises(RuntimeError), TestClient(app):
            pass

    def test_native_startup_failures_are_raised_from_enter(self):
        events = []

        @asynccontextmanager
        async def slow_shutdown(app):
            yield
            await asyncio.sleep(0.2)
            events.append("shutdown")

        app = App(lifespan=slow_shutdown)

        @app.get("/")
        async def index():
            return {}

        # The generated OpenAPI document exceeds this response limit, which
        # the native server rejects after lifespan startup has run.
        client = TestClient(app, server_options={"max_response_size": 16})
        with self.assertRaises(ValueError):
            client.__enter__()
        self.assertEqual(events, ["shutdown"])
        with self.assertRaises(RuntimeError):
            client.get("/")

    def test_cookies_keep_their_path_and_secure_scope(self):
        app = App()

        @app.get("/admin/login")
        async def admin_login():
            response = RedirectResponse("/admin/me", status_code=303)
            response.set_cookie("session", "private", path="/admin")
            response.set_cookie("token", "secret", secure=True)
            return response

        @app.get("/public/login")
        async def public_login():
            response = RedirectResponse("/public/me", status_code=303)
            response.set_cookie("session", "public", path="/public")
            return response

        @app.get("/{area}/me")
        async def me(area: str, request: Request):
            return {
                "session": request.cookies.get("session"),
                "token": request.cookies.get("token"),
            }

        with TestClient(app) as client:
            self.assertEqual(
                client.get("/admin/login").json(), {"session": "private", "token": None}
            )
            self.assertEqual(
                client.get("/public/login").json(), {"session": "public", "token": None}
            )
            self.assertEqual(client.get("/admin/me").json()["session"], "private")
            self.assertIsNone(client.get("/other/me").json()["session"])
            self.assertEqual(
                client.get("/other/me", cookies={"session": "explicit"}).json(),
                {"session": "explicit", "token": None},
            )
            del client.cookies["session"]
            self.assertIsNone(client.get("/admin/me").json()["session"])
        with TestClient(app, base_url="https://testserver") as client:
            self.assertEqual(client.get("/admin/login").json()["token"], "secret")

    def test_cookies_set_refuses_a_scope_the_jar_cannot_give(self):
        app = App()

        @app.get("/{area}/me")
        async def me(area: str, request: Request):
            return dict(request.cookies)

        with TestClient(app) as client:
            client.cookies.set("plain", "1")
            # httpx's defaults, and the client's own host, mean what the jar does.
            client.cookies.set("defaults", "2", domain="", path="/")
            client.cookies.set("host", "3", domain="testserver")
            for scope in (
                {"domain": "example.com"},
                {"domain": ".testserver"},
                {"path": "/admin"},
                {"domain": "testserver", "path": "/admin"},
            ):
                with self.subTest(scope=scope), self.assertRaises(ValueError) as caught:
                    client.cookies.set("scoped", "4", **scope)
                self.assertIn(
                    "TestClient cookies are stored for", str(caught.exception)
                )
            with self.assertRaises(TypeError):
                client.cookies.set("unknown", "5", secure=True)
            # Nothing refused was stored, so no request carries it anywhere.
            self.assertEqual(
                client.get("/admin/me").json(),
                {"plain": "1", "defaults": "2", "host": "3"},
            )
            self.assertEqual(
                client.get("/other/me").json(),
                {"plain": "1", "defaults": "2", "host": "3"},
            )

    def test_redirects_carry_their_scheme_into_cookie_scope(self):
        app = App()

        @app.get("/secure/login")
        async def secure_login():
            response = RedirectResponse("http://testserver/plain", status_code=303)
            response.set_cookie("token", "secret", secure=True)
            return response

        @app.get("/plain")
        async def plain(request: Request):
            return {"token": request.cookies.get("token")}

        @app.get("/upgrade")
        async def upgrade():
            return RedirectResponse("https://testserver/plain", status_code=303)

        with TestClient(app, base_url="https://testserver") as client:
            response = client.get("/secure/login")
            self.assertEqual(response.json(), {"token": None})
            self.assertEqual(response.url, "http://testserver/plain")
        with TestClient(app) as client:
            client.cookies.jar.set_cookie(
                http.cookiejar.Cookie(
                    0, "token", "secret", None, False, "testserver.local", False,
                    False, "/", True, True, None, False, None, None, {},
                )
            )  # fmt: skip
            self.assertEqual(client.get("/plain").json(), {"token": None})
            response = client.get("/upgrade")
            self.assertEqual(response.json(), {"token": "secret"})
            self.assertEqual(response.url, "https://testserver/plain")
            # An absolute URL's scheme scopes cookies like a redirect's does.
            response = client.get("https://testserver/plain")
            self.assertEqual(response.json(), {"token": "secret"})
            self.assertEqual(response.url, "https://testserver/plain")
            self.assertEqual(
                client.get("http://testserver/plain").json(), {"token": None}
            )

    def test_the_client_leaves_process_signals_alone(self):
        before = signal.getsignal(signal.SIGINT)
        with TestClient(self.app) as client:
            client.get("/items/1")
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_threads_can_share_a_client(self):
        results = []
        with TestClient(self.app) as client:

            def worker():
                for item in range(20):
                    results.append(client.get(f"/items/{item}").json()["id"])

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(results), sorted(list(range(20)) * 4))

    def test_a_per_request_timeout_does_not_stick_to_the_connection(self):
        with TestClient(self.app, timeout=7.0) as client:
            client.get("/items/1", timeout=0.5)
            connection = client._connection
            client.get("/items/2")
            self.assertIs(client._connection, connection)
            self.assertEqual(connection.timeout, 7.0)
            self.assertEqual(connection.sock.gettimeout(), 7.0)

    def test_a_server_closed_idle_connection_is_replaced_before_sending(self):
        with TestClient(self.app) as client:
            client.get("/items/1")
            stale = client._connection
            # Simulate the server closing the idle keep-alive connection.
            stale.sock.shutdown(2)
            # Linux reports the socket readable at once; Windows only when
            # the server's own close has come back, which the client waits
            # for here as it would have between two real requests.
            select.select([stale.sock], [], [], 5)
            self.assertEqual(client.post("/echo", json={"a": 1}).json(), {"a": 1})
            self.assertIsNot(client._connection, stale)

    def test_only_idempotent_requests_are_replayed_after_a_disconnect(self):
        class Dropped:
            sock = None
            timeout = None

            def __init__(self):
                self.sent = []

            def request(self, method, target, body=None, headers=None):
                self.sent.append(method)

            def getresponse(self):
                raise http.client.RemoteDisconnected("closed")

            def close(self):
                pass

        with TestClient(self.app) as client:
            dropped = Dropped()
            client._connection = dropped
            with self.assertRaises(http.client.RemoteDisconnected):
                client.post("/echo", json={"a": 1})
            self.assertEqual(dropped.sent, ["POST"])
            dropped = Dropped()
            client._connection = dropped
            self.assertEqual(client.get("/items/1").status_code, 200)
            self.assertEqual(dropped.sent, ["GET"])

    def test_a_client_in_a_worker_child_never_hands_its_listener_over(self):
        # Every child of a supervised worker inherits this variable; it must
        # not make the native server close the client's own listening socket.
        import os
        import socket

        from bessemer import _native

        owned = []
        real_serve = _native.serve

        def serve(*args, **kwargs):
            owned.append(kwargs["own_listener"])
            return real_serve(*args, **kwargs)

        listeners = []

        class Spy(socket.socket):
            def listen(self, *args):
                listeners.append(self)
                return super().listen(*args)

        app = App()

        @app.get("/")
        def index():
            return {"ok": True}

        with (
            mock.patch.dict(os.environ, {"BESSEMER_SUPERVISED_WORKER": "1"}),
            mock.patch.object(_native, "serve", serve),
            mock.patch("bessemer.testclient.socket.socket", Spy),
            TestClient(app) as client,
        ):
            listener = listeners[0]
            # Still the client's own listening socket after a request: a
            # closed one has no address, and Windows has no inode to compare.
            address = listener.getsockname()
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(listener.getsockname(), address)
            self.assertEqual(address[1], client._port)
        self.assertEqual(owned, [False])
        self.assertEqual(listener.fileno(), -1)


class DependencyOverrideTests(unittest.TestCase):
    def setUp(self):
        self.app = build_app([])

    def test_overrides_replace_dependencies_until_cleared(self):
        self.app.dependency_overrides[database] = lambda: "fake"
        self.app.dependency_overrides[current_user] = lambda: "alice"
        with TestClient(self.app) as client:
            self.assertEqual(client.get("/items/1").json()["db"], "fake")
            self.assertEqual(client.get("/me").json(), {"user": "alice"})
        self.app.dependency_overrides.clear()
        with TestClient(self.app) as client:
            self.assertEqual(client.get("/items/1").json()["db"], "real")
            self.assertEqual(client.get("/me").status_code, 401)

    def test_an_override_contributes_its_own_inputs(self):
        def database_for(tenant: str = Query("default")):
            return f"db:{tenant}"

        self.app.dependency_overrides[database] = database_for
        with TestClient(self.app) as client:
            self.assertEqual(
                client.get("/items/1", params={"tenant": "acme"}).json()["db"],
                "db:acme",
            )
        schema = self.app.openapi()
        names = [
            parameter["name"]
            for parameter in schema["paths"]["/items/{item_id}"]["get"]["parameters"]
        ]
        self.assertIn("tenant", names)

    def test_overrides_never_change_a_running_server(self):
        with TestClient(self.app) as client:
            self.app.dependency_overrides[database] = lambda: "fake"
            self.app.openapi()  # Rebuilds the app, but not the running worker.
            self.assertEqual(client.get("/items/1").json()["db"], "real")
        with TestClient(self.app) as client:
            self.assertEqual(client.get("/items/1").json()["db"], "fake")

    def test_an_override_need_not_take_the_original_path_inputs(self):
        def get_item(item_id: int):
            return {"id": item_id}

        app = App()

        @app.get("/things/{item_id}")
        async def read_thing(item=Depends(get_item)):  # noqa: B008
            return item

        app.dependency_overrides[get_item] = lambda: {"id": "fake"}
        with TestClient(app) as client:
            self.assertEqual(client.get("/things/7").json(), {"id": "fake"})
        app.dependency_overrides.clear()
        with TestClient(app) as client:
            self.assertEqual(client.get("/things/7").json(), {"id": 7})

    def test_unhashable_dependencies_still_build(self):
        class Unhashable:
            __hash__ = None

            def __call__(self):
                return "instance"

        dependency = Unhashable()
        app = App()

        @app.get("/")
        async def index(value=Depends(dependency)):  # noqa: B008
            return {"value": value}

        app.dependency_overrides[database] = lambda: "unrelated"
        with TestClient(app) as client:
            self.assertEqual(client.get("/").json(), {"value": "instance"})

    def test_overrides_must_be_callables(self):
        self.app.dependency_overrides[database] = "fake"
        with self.assertRaises(TypeError):
            self.app.build()
        self.app.dependency_overrides = []
        with self.assertRaises(TypeError):
            self.app.build()


if __name__ == "__main__":
    unittest.main()
