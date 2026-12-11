"""HTTP/1 delivery over buffered TLS and on a declined protocol upgrade."""

import http.client
import socket
import ssl
import tempfile
import threading
import time
import unittest
from contextlib import closing
from unittest.mock import patch

from bessemer import App, BackgroundTasks, Response, StreamingResponse
from bessemer.testclient import TestClient
from test_tls import certificate


class SmallBufferListener(socket.socket):
    def listen(self, *args, **kwargs):
        # The accepted socket inherits this on Linux, so a 64 KiB response
        # can leave a final TLS record waiting for room in the send buffer.
        self.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)
        return super().listen(*args, **kwargs)


class HTTP1DeliveryTests(unittest.TestCase):
    def test_declined_upgrade_runs_background_tasks(self):
        app = App()
        delivered = threading.Event()

        @app.get("/task")
        def task(bg: BackgroundTasks):
            bg.add_task(delivered.set)
            return {"answer": 1}

        headers = {
            "Upgrade": "h2c",
            "Connection": "Upgrade, HTTP2-Settings",
            "HTTP2-Settings": "AAMAAABkAAQAAAAA",
        }
        with TestClient(app) as client:
            for offered in ({}, headers):
                with (
                    self.subTest(upgrade=bool(offered)),
                    closing(
                        http.client.HTTPConnection("127.0.0.1", client._port, timeout=5)
                    ) as conn,
                ):
                    delivered.clear()
                    conn.request("GET", "/task", headers=offered)
                    with conn.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.read(), b'{"answer":1}')
                        if offered:
                            self.assertTrue(response.will_close)
                    self.assertTrue(delivered.wait(2))

    def test_tls_flushes_before_waiting_for_next_request_or_chunk(self):
        app = App()
        payload = b"x" * 65536
        delivered = threading.Event()
        release = threading.Event()

        @app.get("/buffered")
        def buffered(bg: BackgroundTasks):
            bg.add_task(delivered.set)
            return Response(payload)

        @app.get("/json")
        def json(bg: BackgroundTasks):
            bg.add_task(delivered.set)
            return {"data": payload.decode()}

        @app.get("/stream")
        def stream():
            def chunks():
                yield payload
                if release.wait(10):
                    yield b"end"

            return StreamingResponse(chunks())

        directory = self.enterContext(tempfile.TemporaryDirectory())
        cert, key = certificate(directory)
        ctx = ssl.create_default_context(cafile=cert)
        options = {"tls_cert": cert, "tls_key": key, "header_timeout": 2.0}
        client = TestClient(app, server_options=options)
        self.addCleanup(client.close)
        with patch("socket.socket", SmallBufferListener):
            client.start()
        for route in ("buffered", "json", "stream"):
            with self.subTest(route=route), socket.socket() as raw:
                delivered.clear()
                raw.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
                raw.settimeout(5)
                raw.connect(("127.0.0.1", client._port))
                with ctx.wrap_socket(raw, server_hostname="localhost") as tls:
                    tls.sendall(
                        f"GET /{route} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode()
                    )
                    # Let the server fill the small socket buffers.
                    time.sleep(0.05)
                    with http.client.HTTPResponse(tls) as response:
                        response.begin()
                        self.assertEqual(response.status, 200)
                        self.assertFalse(response.will_close)
                        if route == "stream":
                            try:
                                self.assertEqual(response.read(len(payload)), payload)
                            finally:
                                release.set()
                            self.assertEqual(response.read(), b"end")
                        else:
                            expected = (
                                b'{"data":"' + payload + b'"}'
                                if route == "json"
                                else payload
                            )
                            self.assertEqual(response.read(), expected)
                            self.assertTrue(delivered.wait(2))
