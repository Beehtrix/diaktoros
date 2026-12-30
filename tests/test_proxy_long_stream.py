"""A streamed reply of the length the proxy itself allows reaches the agent whole.

Each streamed token is its own JSON event of some 300 to 450 bytes, so a reply within the output
cap is longer than the ceiling meant for one buffered reply. Through the real proxy and bridge.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import http.client
import http.server
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import time
import unittest
from unittest import mock

from diaktoros import inference_proxy
from diaktoros.inference_proxy import MAX_OUTPUT_TOKENS, InferenceCapability, _UnixHTTP

# DeepSeek's documented streamed chunk, carrying one token of reasoning.
TOKEN = {'id': '1f633d8bfc032625086f14113c411638', 'object': 'chat.completion.chunk',
         'created': 1718345013, 'model': 'deepseek-v4-pro', 'system_fingerprint': 'fp_a49d71b8a1',
         'choices': [{'index': 0, 'delta': {'content': None, 'reasoning_content': ' the'},
                      'finish_reason': None, 'logprobs': None}], 'usage': None}
LAST = {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}],
        'usage': {'prompt_tokens': 90_000, 'completion_tokens': MAX_OUTPUT_TOKENS}}


def event(payload: dict) -> bytes:
    return b'data: ' + json.dumps(payload).encode() + b'\n\n'


class LongStream(unittest.TestCase):
    def setUp(self):
        self.reply, self.label = event(TOKEN) * MAX_OUTPUT_TOKENS + event(LAST), 'text/event-stream'
        self.status, self.promised = 200, None      # ``promised``: a Content-Length to send
        case = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(case.status)
                self.send_header('Content-Type', case.label)
                if case.promised is not None:
                    self.send_header('Content-Length', str(case.promised))
                self.end_headers()
                try:
                    self.wfile.write(case.reply)
                except OSError:
                    pass

        self.upstream = Upstream
        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        root = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')))
        self.cap = self.enterContext(InferenceCapability(
            Path(root) / 'cap', f'http://127.0.0.1:{upstream.server_port}/v1/chat/completions',
            'DUMMY_KEY', model='m', quota=5))

    def ask(self, conn):
        conn.request('POST', '/v1/chat/completions', body=b'{"stream": true}',
                     headers={'Content-Type': 'application/json'})
        response = conn.getresponse()
        body = response.read()
        conn.close()
        return response.status, body

    def test_only_a_streamed_answer_passes_the_small_limit_and_it_is_counted(self):
        status, body = self.ask(_UnixHTTP(str(self.cap.socket_path)))
        self.assertEqual((status, len(body)), (200, len(self.reply)))
        self.assertTrue(body.endswith(event(LAST)))
        deadline = time.monotonic() + 2
        while not self.cap.tokens_out and time.monotonic() < deadline:
            time.sleep(0.01)                      # counted after the reply is relayed
        self.assertEqual((self.cap.tokens_in, self.cap.tokens_out), (90_000, MAX_OUTPUT_TOKENS))
        self.status = 500                         # a streamed error is not an answer
        status, body = self.ask(_UnixHTTP(str(self.cap.socket_path)))
        self.assertEqual(status, 500)
        self.assertLessEqual(len(body), inference_proxy.MAX_RESPONSE)
        self.status, self.label = 200, 'application/json'
        self.reply = b'{"x": "' + b'y' * inference_proxy.MAX_RESPONSE + b'"}'
        self.assertEqual(self.ask(_UnixHTTP(str(self.cap.socket_path)))[0], 502)

    def test_a_reply_over_its_limit_is_cut_and_the_reason_kept(self):
        stream, whole = event(TOKEN) * 1000, b'{"x": "' + b'y' * 200_000 + b'"}'
        why = 'reply cut short: ProxyError: upstream response too large'
        for status, self.reply, limit, answered, told in (
                (200, stream, 'MAX_STREAM', 200, why),
                (200, whole, 'MAX_RESPONSE', 502, why),
                (400, whole, 'MAX_RESPONSE', 400, f'; {why}'),
                (429, stream, 'MAX_RESPONSE', 429, f'; {why}'),
                (500, stream, 'MAX_RESPONSE', 500, f'; {why}')):
            with self.subTest(status=status, limit=limit), \
                    mock.patch.object(inference_proxy, limit, 100_000):
                self.status, self.cap.last_error = status, ''
                self.label = 'application/json' if self.reply is whole else 'text/event-stream'
                got, body = self.ask(_UnixHTTP(str(self.cap.socket_path)))
                self.assertEqual(got, answered)
                self.assertLessEqual(len(body), 100_000)
                deadline = time.monotonic() + 2
                while not self.cap.last_error and time.monotonic() < deadline:
                    time.sleep(0.01)              # recorded after the reply is relayed
                self.assertTrue(self.cap.last_error.endswith(told), self.cap.last_error[-200:])
                self.assertTrue(self.cap.last_error.startswith(
                    f'HTTP {status}: ' if status >= 400 else why), self.cap.last_error[:200])

    def test_a_reply_that_ends_early_is_no_whole_one(self):
        for self.label, self.reply, answered in (('text/event-stream', event(TOKEN), 200),
                                                 ('application/json', b'{"choices": []}', 502)):
            with self.subTest(self.label):
                self.promised, self.cap.last_error = len(self.reply) + 5, ''
                self.assertEqual(self.ask(_UnixHTTP(str(self.cap.socket_path)))[0], answered)
                deadline = time.monotonic() + 2
                while not self.cap.last_error and time.monotonic() < deadline:
                    time.sleep(0.01)              # recorded after the reply is relayed
                self.assertEqual(self.cap.last_error,
                                 'reply cut short: ProxyError: upstream closed 5 bytes early')

    def test_an_error_that_ends_early_keeps_its_status_and_message(self):
        self.reply, self.label = b'{"error": {"message": "context too long"}}', 'application/json'
        for self.status in (400, 429):
            with self.subTest(self.status):
                self.promised, self.cap.last_error = len(self.reply) + 5, ''
                self.assertEqual(self.ask(_UnixHTTP(str(self.cap.socket_path))),
                                 (self.status, self.reply))
                deadline = time.monotonic() + 2
                while not self.cap.last_error and time.monotonic() < deadline:
                    time.sleep(0.01)              # recorded after the reply is relayed
                self.assertEqual(self.cap.last_error, f'HTTP {self.status}: context too long; reply '
                                 'cut short: ProxyError: upstream closed 5 bytes early')

    def test_an_agent_that_hangs_up_on_a_stream_is_no_provider_error(self):
        relayed = threading.Event()               # set after a reason is kept
        with mock.patch.object(self.cap, 'add_usage', side_effect=lambda *_: relayed.set()):
            conn = _UnixHTTP(str(self.cap.socket_path))
            conn.request('POST', '/v1/chat/completions', body=b'{"stream": true}')
            response = conn.getresponse()         # 5 MB follow: more than the socket holds
            response.close()
            conn.close()
            self.assertTrue(relayed.wait(10))
        self.assertEqual(self.cap.last_error, '')

    def through_bridge(self, socket_path):
        got = []
        with http.server.HTTPServer(('127.0.0.1', 0), http.server.BaseHTTPRequestHandler) as free:
            port = free.server_port

        def hermes(_entry):          # stands in for the agent, while the bridge is up
            got.append(self.ask(http.client.HTTPConnection('127.0.0.1', port, timeout=20)))
            return 0
        with mock.patch.object(inference_proxy, 'BRIDGE_PORT', port), \
                mock.patch.object(inference_proxy.subprocess, 'call', side_effect=hermes):
            inference_proxy.bridge(['hermes'], str(socket_path))
        return got[0]

    def test_it_passes_the_bridge_inside_the_sandbox(self):
        status, body = self.through_bridge(self.cap.socket_path)
        self.assertEqual((status, len(body)), (200, len(self.reply)))

    def bare_host(self):
        path = self.cap.socket_path.with_name('host.sock')     # passes on whatever it is told to
        host = socketserver.UnixStreamServer(str(path), self.upstream)
        thread = threading.Thread(target=host.serve_forever)
        thread.start()
        self.addCleanup(path.unlink)
        self.addCleanup(thread.join)
        self.addCleanup(host.server_close)
        self.addCleanup(host.shutdown)
        return path

    def test_the_bridge_refuses_a_host_reply_that_ends_early(self):
        self.reply, self.label = b'{"choices": []}', 'application/json'
        self.promised = len(self.reply) + 5
        path = self.bare_host()
        for self.status in (200, 400, 429):
            with self.subTest(self.status):
                self.assertEqual(self.through_bridge(path)[0], 502)

    def test_the_bridge_keeps_the_limit_itself(self):
        self.reply, path = event(TOKEN) * 1000, self.bare_host()
        with mock.patch.object(inference_proxy, 'MAX_STREAM', 100_000):
            status, body = self.through_bridge(path)
        self.assertEqual(status, 200)
        self.assertLessEqual(len(body), 100_000)


if __name__ == '__main__':
    unittest.main()
