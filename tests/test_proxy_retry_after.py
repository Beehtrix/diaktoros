"""A provider's short ``Retry-After`` reaches the agent through the proxy and the bridge.

Hermes waits as long as the provider asks; without the header it tries three times in under ten
seconds and ends the turn. Driven over the real unix socket and the real in-sandbox bridge.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import http.client
import http.server
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from diaktoros import inference_proxy
from diaktoros.inference_proxy import InferenceCapability, _UnixHTTP

LIMITED = json.dumps({'error': {'type': 'rate_limit_error', 'message': 'per-minute limit'}}).encode()


class RetryAfter(unittest.TestCase):
    def setUp(self):
        self.answer, self.body, self.label = (429, '30'), LIMITED, 'application/json'
        self.missing = 0             # bytes of the promised body that never arrive
        case = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                status, wait = case.answer
                self.send_response(status)
                self.send_header('Content-Type', case.label)
                self.send_header('Content-Length', str(len(case.body) + case.missing))
                if wait is not None:
                    self.send_header('Retry-After', wait)
                self.end_headers()
                self.wfile.write(case.body)

        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        root = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')))
        self.cap = self.enterContext(InferenceCapability(
            Path(root) / 'cap', f'http://127.0.0.1:{upstream.server_port}/v1/chat/completions',
            'DUMMY_KEY', model='m', quota=20))

    def ask(self, conn):
        conn.request('POST', '/v1/chat/completions', body=b'{"messages": []}',
                     headers={'Content-Type': 'application/json'})
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, response.getheader('Retry-After'), body

    def test_a_short_wait_reaches_the_agent_and_a_closed_window_does_not(self):
        for answer, want in (((429, '30'), '30'), ((529, '180'), '180'),
                             ((529, '181'), None),
                             ((429, '18000'), None),        # hours: the host's hold, not a wait
                             ((429, '0'), None), ((429, None), None),
                             ((429, 'soon\t\u00b2'), None), ((200, '30'), None)):
            with self.subTest(answer=answer):
                self.answer, self.cap.rate_limited_until = answer, None
                status, wait, body = self.ask(_UnixHTTP(str(self.cap.socket_path)))
                self.assertEqual((status, wait, body), (answer[0], want, LIMITED))

    def test_a_body_that_names_a_closed_window_outranks_a_short_header_whole_or_cut(self):
        self.answer, self.body = (429, '30'), json.dumps(
            {'error': {'type': 'usage_limit_reached', 'resets_in_seconds': 18_000}}).encode()
        for self.missing in (0, 5):
            with self.subTest(missing=self.missing):
                self.cap.rate_limited_until = None
                self.assertEqual(self.ask(_UnixHTTP(str(self.cap.socket_path))),
                                 (429, None, self.body))
                self.assertGreater(self.cap.rate_limited_until, time.time() + 17_000)

    def test_an_error_sent_as_an_event_stream_keeps_it(self):
        self.body, self.label = b'event: error\ndata: ' + LIMITED + b'\n\n', 'text/event-stream'
        self.assertEqual(self.ask(_UnixHTTP(str(self.cap.socket_path))), (429, '30', self.body))

    def test_it_passes_the_bridge_inside_the_sandbox(self):
        got = []
        with http.server.HTTPServer(('127.0.0.1', 0), http.server.BaseHTTPRequestHandler) as free:
            port = free.server_port

        def hermes(_entry):          # stands in for the agent, while the bridge is up
            got.append(self.ask(http.client.HTTPConnection('127.0.0.1', port, timeout=10)))
            return 0
        with mock.patch.object(inference_proxy, 'BRIDGE_PORT', port), \
                mock.patch.object(inference_proxy.subprocess, 'call', side_effect=hermes):
            inference_proxy.bridge(['hermes'], str(self.cap.socket_path))
        self.assertEqual(got, [(429, '30', LIMITED)])
        self.assertIsNotNone(self.cap.rate_limited_until)      # the host still notes the reset


if __name__ == '__main__':
    unittest.main()
