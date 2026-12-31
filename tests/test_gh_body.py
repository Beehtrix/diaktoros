"""#3541, #3542: a GitHub answer's body is read within a byte ceiling and the call's deadline, and
an error answer whose body cannot be read is still that answer.

A raw loopback socket stands in for the API, so a test can send a body one byte at a time, cut it
short of its declared length, reset the connection, or stop sending.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import socket
import struct
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from diaktoros import app_manifest, gh, gh_body, gh_cache, gh_calls, github_app  # noqa: E402

LOOP = {"repo": "owner/one", "read_token": "reader"}
PATH = "/repos/owner/one/pulls/7"


def head(status: int, length=None, extra: str = "") -> bytes:
    declared = "" if length is None else f"Content-Length: {length}\r\n"
    return (f"HTTP/1.1 {status} X\r\n{declared}{extra}Connection: close\r\n\r\n").encode()


class Peer(unittest.TestCase):
    """A server whose every connection is handed to ``self.serve(conn)``."""

    def setUp(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(self.listener.close)
        self.stop = threading.Event()
        self.addCleanup(self.stop.set)
        self.serve = lambda conn: None
        threading.Thread(target=self._accept, daemon=True).start()
        port = self.listener.getsockname()[1]
        self.records = []
        for patch in (mock.patch.dict("os.environ", {"DIAKTOROS_GH_STUB": ""}),
                      mock.patch.object(gh, "API", f"http://127.0.0.1:{port}"),
                      mock.patch.object(gh, "token", return_value="t"),
                      mock.patch.object(gh_calls, "record",
                                        side_effect=lambda *a, **k: self.records.append(a[3])),
                      mock.patch.object(gh_cache, "lookup", return_value=None)):
            patch.start()
            self.addCleanup(patch.stop)

    def _accept(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        with conn:
            conn.settimeout(5)
            try:
                seen = b""
                while b"\r\n\r\n" not in seen:
                    seen += conn.recv(65536)
                self.serve(conn)
            except OSError:
                pass

    def answers(self, raw: bytes):
        self.serve = lambda conn: conn.sendall(raw)

    def call(self, timeout: float = 5.0, method: str = "GET"):
        began = time.monotonic()
        response = gh._request(LOOP, PATH, method, None, None, timeout)
        return response, time.monotonic() - began

    def drip(self, conn, body: bytes, every: float):
        for byte in body:
            if self.stop.is_set():
                return
            conn.sendall(bytes([byte]))
            time.sleep(every)


class Deadline(Peer):
    def test_a_body_sent_a_byte_at_a_time_ends_at_the_calls_deadline(self):
        body = b'{"number": 7, "padding": "' + b"x" * 200 + b'"}'
        self.serve = lambda conn: (conn.sendall(head(200, len(body))), self.drip(conn, body, 0.03))
        response, took = self.call(timeout=0.4)
        self.assertIsNone(response.data)
        self.assertTrue(response.error.startswith("Late: "), response.error)
        self.assertLess(took, 1.2, "bounded by the call's timeout, not by how long the peer drips")
        self.assertEqual(len(self.records), 1, "the answer was counted once")

    def test_an_error_body_sent_a_byte_at_a_time_still_gives_its_status_in_time(self):
        self.serve = lambda conn: (conn.sendall(head(502, 500)), self.drip(conn, b"y" * 500, 0.03))
        response, took = self.call(timeout=0.4)
        self.assertEqual((response.status, response.error), (502, "HTTP 502"))
        self.assertLess(took, 1.2)

    def test_a_body_that_stops_arriving_ends_at_the_deadline_not_twice_it(self):
        def serve(conn):
            conn.sendall(head(200, 50) + b'{"a":')
            time.sleep(0.4)                         # most of the call's time is gone...
            conn.sendall(b" 1")
            self.stop.wait(3)                       # ...and then nothing more comes
        self.serve = serve
        response, took = self.call(timeout=0.5)
        self.assertIsNone(response.data)
        self.assertLess(took, 0.72, "the last read waits what is left of the call, not a new timeout")

    def test_a_whole_body_in_time_is_read_as_before(self):
        body = b'{"number": 7}'
        self.serve = lambda conn: conn.sendall(head(200, len(body)) + body)
        response, _ = self.call()
        self.assertEqual((response.data, response.error, response.status), ({"number": 7}, "", 200))


class ErrorBody(Peer):
    """#3542: the status line and headers are the answer, whatever became of the body."""

    def cut(self, status: int, extra: str = ""):
        self.serve = lambda conn: conn.sendall(head(status, 400, extra) + b'{"message": "Bad')

    def reset(self, status: int):
        def serve(conn):
            conn.sendall(head(status, 400) + b"{")
            time.sleep(0.05)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.serve = serve

    def stall(self, status: int):
        self.serve = lambda conn: (conn.sendall(head(status, 400) + b"{"), self.stop.wait(3))

    def test_a_cut_reset_or_stalled_error_body_is_still_its_status_counted_once(self):
        for name, shape in (("cut", self.cut), ("reset", self.reset), ("stalled", self.stall)):
            for method in ("GET", "POST"):
                with self.subTest(body=name, method=method):
                    self.records.clear()
                    shape(502)
                    response, took = self.call(timeout=0.5, method=method)
                    self.assertEqual(response.status, 502)
                    self.assertTrue(response.error.startswith("HTTP 502"), response.error)
                    self.assertEqual(len(self.records), 1, "one record for the one answer")
                    self.assertLess(took, 1.2)

    def test_a_rejected_token_is_recorded_though_the_401s_body_was_cut(self):
        self.cut(401)
        with mock.patch.object(gh, "refusal") as refusal:
            response, _ = self.call()
        self.assertEqual(response.status, 401)
        refusal.assert_called_once_with(LOOP, "reader", "t", 401)

    def test_a_304_whose_answer_ends_early_still_serves_the_stored_body(self):
        self.serve = lambda conn: conn.sendall(b"HTTP/1.1 304 Not Modified\r\nETag: \"v1\"\r\n\r\n")
        stored = {"etag": '"v1"', "data": {"number": 7}}
        with mock.patch.object(gh_cache, "lookup", return_value=stored), \
             mock.patch.object(gh_cache, "hit") as hit:
            response, _ = self.call()
        self.assertEqual((response.data, response.status), ({"number": 7}, 200))
        hit.assert_called_once()

    def test_only_the_start_of_a_huge_error_body_is_read(self):
        sent = []

        def serve(conn):
            conn.sendall(head(500))
            block = b"z" * 65536
            try:
                for _ in range(64):                 # 4 MiB, were anyone to take it
                    conn.sendall(block)
                    sent.append(len(block))
            except OSError:
                pass
        self.serve = serve
        with mock.patch.object(gh_body, "_chunks", wraps=gh_body._chunks) as chunks:
            response, _ = self.call()
        self.assertEqual(response.status, 500)
        self.assertLessEqual(len(response.error), 140)
        self.assertEqual(chunks.call_args.args[2], gh_body.MAX_ERROR - 1)

    def test_the_app_transport_keeps_the_status_too(self):
        self.cut(502)
        with mock.patch.object(github_app, "jwt", return_value="j"), \
             mock.patch.object(github_app, "entry", return_value={"app_id": 5}):
            response = github_app._as_app(LOOP, "an-app[bot]", "/app")
        self.assertEqual(response.status, 502)
        self.assertTrue(response.error.startswith("HTTP 502"), response.error)


class Ceiling(Peer):
    def test_a_body_at_the_ceiling_is_read_and_one_byte_over_is_refused_unstored(self):
        body = b'{"k": "' + b"x" * 91 + b'"}'                # 100 bytes
        for limit, fits in ((100, True), (99, False)):
            for declared in (len(body), None):               # stated, or simply sent
                with self.subTest(limit=limit, declared=declared):
                    self.answers(head(200, declared) + body)
                    with mock.patch.object(gh_body, "MAX_BODY", limit), \
                         mock.patch.object(gh_cache, "store") as store:
                        response, _ = self.call()
                    if fits:
                        self.assertEqual(response.data, {"k": "x" * 91})
                        store.assert_called_once()
                    else:
                        self.assertIsNone(response.data)
                        self.assertTrue(response.error.startswith("TooLarge: "), response.error)
                        store.assert_not_called()

    def test_a_declared_length_over_the_ceiling_is_refused_before_a_byte_is_read(self):
        self.serve = lambda conn: conn.sendall(head(200, 10 ** 9) + b"{")
        with mock.patch.object(gh_body, "MAX_BODY", 1000), \
             mock.patch.object(gh_body, "_chunks") as chunks:
            response, _ = self.call()
        self.assertEqual(response.error,
                         "TooLarge: the answer declares 1000000000 bytes; the limit is 1000")
        chunks.assert_not_called()

    def test_the_app_transport_and_the_manifest_exchange_are_bounded_too(self):
        self.serve = lambda conn: conn.sendall(head(200, 10 ** 9) + b"{")
        with mock.patch.object(github_app, "jwt", return_value="j"), \
             mock.patch.object(github_app, "entry", return_value={"app_id": 5}), \
             mock.patch.object(gh_body, "MAX_BODY", 1000):
            response = github_app._as_app(LOOP, "an-app[bot]", "/app")
        self.assertIn("TooLarge", response.error)
        opened = urllib.request.urlopen

        def loopback(req, timeout):
            return opened(urllib.request.Request(gh.API + "/x", data=b"", method="POST"), timeout=timeout)
        with mock.patch("urllib.request.urlopen", side_effect=loopback), \
             mock.patch("diaktoros.config.host_guards.guard_network"):
            with self.assertRaises(app_manifest.WizardError) as raised:
                app_manifest.convert("abc")
        self.assertIn("TooLarge", str(raised.exception))


class StandIn(unittest.TestCase):
    """A response with no socket to tell (a test's fake, a file): the count and the clock hold."""

    def test_a_plain_file_is_read_whole_and_bounded(self):
        far = time.monotonic() + 60
        self.assertEqual(gh_body.read(io.BytesIO(b"abc"), {}, far), b"abc")
        with self.assertRaises(gh_body.TooLarge):
            gh_body.read(io.BytesIO(b"abcd"), {}, far, 3)
        with self.assertRaises(gh_body.Late):
            gh_body.read(io.BytesIO(b"abc"), {}, time.monotonic() - 1)

    def test_an_error_whose_body_raises_is_empty_text_and_closed(self):
        class Broken:
            closed = False

            def read(self, size=-1):
                raise ConnectionResetError("reset")

            def close(self):
                self.closed = True
        broken = Broken()
        self.assertEqual(gh_body.error(broken, time.monotonic() + 60), "")
        self.assertTrue(broken.closed)


if __name__ == "__main__":
    unittest.main()
