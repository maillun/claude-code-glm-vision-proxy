import contextlib
import http.client
import http.server
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import manage
import proxy

IMAGE = {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'aGVsbG8='}}


class FakeVision(proxy.Vision):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.calls = []
        self.fail = False

    def call(self, image, question):
        self.calls.append((image, question))
        if self.fail:
            raise proxy.VisionError('Vision upstream HTTP 429; image was not forwarded.')
        return '截图内容 abc123'


def payload(model='ccs-claude-zhipu--glm-5.3[1M]'):
    return {'model': model, 'max_tokens': 1000, 'stream': True,
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': '解释报错'}, IMAGE]}],
            'tools': [{'name': 'Read', 'input_schema': {'type': 'object'}}]}


@contextlib.contextmanager
def running(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


class TransformTests(unittest.TestCase):
    def test_target_only_and_no_mutation(self):
        v = FakeVision()
        for model in ['glm-5.3', 'glm-5.3[1M]', 'ccs-claude-zhipu--glm-5.3', 'ccs-claude-zhipu--glm-5.3[1M]']:
            p = payload(model)
            original = json.dumps(p)
            out, changed = proxy.transform(p, v)
            self.assertTrue(changed)
            self.assertEqual(out['model'], model)
            self.assertEqual(out['tools'], p['tools'])
            self.assertEqual(json.dumps(p), original)
            self.assertIn('abc123', out['messages'][0]['content'][1]['text'])
        for model in ['glm-5.3-flash', 'ccs-claude-zhipu--glm-5.3-flash[1M]', 'deepseek', 'other--glm-5.3']:
            p = payload(model)
            self.assertEqual(proxy.transform(p, v), (p, False))

    def test_text_passthrough_same_object(self):
        p = payload()
        p['messages'][0]['content'] = [{'type': 'text', 'text': '你好'}]
        out, changed = proxy.transform(p, FakeVision())
        self.assertIs(out, p)
        self.assertFalse(changed)

    def test_nested_tool_result_preserved(self):
        p = payload()
        p['messages'][0]['content'] = [{'type': 'tool_result', 'tool_use_id': 'tool_1',
                                       'is_error': False, 'content': [IMAGE]}]
        out, changed = proxy.transform(p, FakeVision())
        block = out['messages'][0]['content'][0]
        self.assertTrue(changed)
        self.assertEqual(block['tool_use_id'], 'tool_1')
        self.assertFalse(block['is_error'])
        self.assertEqual(block['content'][0]['type'], 'text')

    def test_history_cache_and_changed_question(self):
        v = FakeVision()
        p = payload()
        proxy.transform(p, v)
        p['messages'].append({'role': 'user', 'content': '再解释一下'})
        proxy.transform(p, v)
        self.assertEqual(len(v.calls), 1)
        p['messages'].append({'role': 'user', 'content': [{'type': 'text', 'text': '数字是什么'}, IMAGE]})
        proxy.transform(p, v)
        self.assertEqual(len(v.calls), 2)

    def test_cache_bounds_and_failure_not_cached(self):
        v = FakeVision(entries=1, byte_limit=100)
        v.describe(IMAGE, 'one')
        v.describe(IMAGE, 'two')
        v.describe(IMAGE, 'one')
        self.assertEqual(len(v.calls), 3)
        self.assertEqual(len(v.cache), 1)
        v.fail = True
        with self.assertRaises(proxy.VisionError):
            v.describe(IMAGE, 'failure')
        v.fail = False
        v.describe(IMAGE, 'failure')
        self.assertEqual(len(v.calls), 5)
        self.assertLessEqual(v.cache_bytes, 100)


class RecordingUpstream(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        self.server.requests.append((self.path, dict(self.headers), body))
        if getattr(self.server, 'error_status', None):
            error_body = self.server.error_body
            self.send_response(self.server.error_status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(error_body)))
            self.send_header('X-Upstream-Error', 'preserved')
            self.end_headers()
            self.wfile.write(error_body)
            self.wfile.flush()
            return
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Transfer-Encoding', 'chunked')
        self.end_headers()
        first = b'event: message_start\ndata: {"type":"message_start"}\n\n'
        second = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        for chunk in [first, second]:
            self.wfile.write(('%x\r\n' % len(chunk)).encode() + chunk + b'\r\n')
            self.wfile.flush()
        self.wfile.write(b'0\r\n\r\n')
        self.wfile.flush()


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.upstream = proxy.Server(('127.0.0.1', 0), 'http://127.0.0.1:1', FakeVision())
        self.upstream.RequestHandlerClass = RecordingUpstream
        self.upstream.requests = []
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(running(self.upstream))
        self.vision = FakeVision()
        self.server = proxy.Server(('127.0.0.1', 0),
                                   'http://127.0.0.1:%s' % self.upstream.server_port, self.vision)
        self.stack.enter_context(running(self.server))

    def tearDown(self):
        self.stack.close()

    def request(self, body, headers=None, path='/v1/messages?beta=true'):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn.request('POST', path, body, headers or {'Content-Type': 'application/json', 'Authorization': 'Bearer test'})
        response = conn.getresponse()
        return conn, response

    def test_stream_forwarding_and_query_headers(self):
        conn, response = self.request(json.dumps(payload()))
        self.assertEqual(response.status, 200)
        self.assertIsNone(response.getheader('Transfer-Encoding'))
        self.assertIn(b'event: message_start', response.readline())
        data = response.read()
        self.assertIn(b'message_stop', data)
        path, headers, raw = self.upstream.requests[0]
        self.assertEqual(path, '/v1/messages?beta=true')
        self.assertEqual(headers['Authorization'], 'Bearer test')
        transformed = json.loads(raw)
        self.assertEqual(transformed['model'], payload()['model'])
        self.assertFalse(proxy.has_image(transformed['messages'][0]['content']))
        conn.close()

    def test_upstream_http_errors_preserve_status_body_and_headers(self):
        for code in (401, 429):
            with self.subTest(status=code):
                expected = json.dumps({'type': 'error', 'error': {
                    'type': 'authentication_error' if code == 401 else 'rate_limit_error',
                    'message': 'upstream test error ' + str(code)}}).encode()
                self.upstream.error_status = code
                self.upstream.error_body = expected
                p = payload()
                p['messages'][0]['content'] = 'hello'
                conn, response = self.request(json.dumps(p))
                self.assertEqual(response.status, code)
                self.assertEqual(response.getheader('Content-Type'), 'application/json')
                self.assertEqual(response.getheader('X-Upstream-Error'), 'preserved')
                self.assertEqual(response.read(), expected)
                conn.close()
        self.assertEqual(self.vision.calls, [])

    def test_http10_connection_close_transport_error_returns_502(self):
        # Reserve an unused port, then release it so the OS rejects connect immediately.
        with socket.socket() as blocked:
            blocked.bind(('127.0.0.1', 0))
            self.server.upstream = 'http://127.0.0.1:%s' % blocked.getsockname()[1]
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn._http_vsn = 10
        conn._http_vsn_str = 'HTTP/1.0'
        conn.request('POST', '/v1/messages', json.dumps({'model': 'glm-5.3', 'messages': []}),
                     {'Connection': 'close', 'Content-Type': 'application/json'})
        response = conn.getresponse()
        self.assertEqual(response.status, 502)
        body = json.loads(response.read())
        self.assertEqual(body['error']['type'], 'proxy_error')
        self.assertIn('CC Switch', body['error']['message'])
        conn.close()

    def test_text_request_bytes_unchanged(self):
        p = payload()
        p['messages'][0]['content'] = '你好'
        raw = json.dumps(p, indent=3).encode()
        conn, response = self.request(raw)
        response.read()
        self.assertEqual(self.upstream.requests[0][2], raw)
        self.assertEqual(self.vision.calls, [])
        conn.close()

    def test_vision_failure_no_main_request(self):
        self.vision.fail = True
        conn, response = self.request(json.dumps(payload()))
        self.assertEqual(response.status, 502)
        body = response.read()
        self.assertIn(b'429', body)
        self.assertNotIn(b'aGVsbG8', body)
        self.assertEqual(self.upstream.requests, [])
        conn.close()

    def test_browser_origin_rejected(self):
        conn, response = self.request('{}', {'Origin': 'https://example.com'})
        self.assertEqual(response.status, 403)
        response.read()
        self.assertEqual(self.upstream.requests, [])
        conn.close()

    def test_invalid_json_and_oversize(self):
        conn, response = self.request('{')
        self.assertEqual(response.status, 400)
        response.read()
        conn.close()
        conn, response = self.request('', {'Content-Length': str(proxy.MAX_BODY + 1)})
        self.assertEqual(response.status, 413)
        response.read()
        conn.close()


class ManageTests(unittest.TestCase):
    def test_enable_and_rollback_preserve_unrelated_edits(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / 'state'
            state.mkdir()
            settings = Path(d) / 'settings.json'
            original = {'env': {'ANTHROPIC_BASE_URL': 'http://127.0.0.1:15721', 'SECRET': 'fake'}, 'model': 'old'}
            settings.write_text(json.dumps(original))
            with patch.object(manage, 'STATE', state), patch.object(manage, 'SETTINGS', settings), \
                    patch.object(manage, 'owned_pid', return_value=123), patch.object(manage, 'health', return_value=True):
                manage.enable()
                current = json.loads(settings.read_text())
                self.assertEqual(current['model'], manage.MODEL)
                self.assertEqual(current['env']['SECRET'], 'fake')
                current['extra'] = 'later'
                settings.write_text(json.dumps(current))
                manage.rollback()
                restored = json.loads(settings.read_text())
                self.assertEqual(restored, {**original, 'extra': 'later'})
                self.assertEqual(settings.stat().st_mode & 0o777, 0o600)

    def test_rollback_keeps_later_model_change(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / 'state'
            state.mkdir()
            settings = Path(d) / 'settings.json'
            settings.write_text(json.dumps({'env': {'ANTHROPIC_BASE_URL': 'http://127.0.0.1:15721'}, 'model': 'old'}))
            with patch.object(manage, 'STATE', state), patch.object(manage, 'SETTINGS', settings), \
                    patch.object(manage, 'owned_pid', return_value=123), patch.object(manage, 'health', return_value=True):
                manage.enable()
                current = json.loads(settings.read_text())
                current['model'] = 'user-changed'
                settings.write_text(json.dumps(current))
                manage.rollback()
                self.assertEqual(json.loads(settings.read_text())['model'], 'user-changed')
                self.assertTrue((state / 'active.json').exists())


if __name__ == '__main__':
    unittest.main()
