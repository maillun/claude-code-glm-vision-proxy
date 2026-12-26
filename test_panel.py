import contextlib
import http.client
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import config
import manage
import panel


def make_db(path):
    conn = sqlite3.connect(str(path))
    conn.execute('CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, category TEXT, '
                 'sort_index INTEGER, settings_config TEXT)')
    rows = [
        ('p1', 'claude', 'ZhipuGLM', 'cn_official', 0, json.dumps({'env': {
            'ANTHROPIC_BASE_URL': 'https://open.bigmodel.cn/api/anthropic',
            'ANTHROPIC_AUTH_TOKEN': 'SECRET-ZHIPU-TOKEN',
            'ANTHROPIC_DEFAULT_OPUS_MODEL': 'glm-5.3-flash',
            'ANTHROPIC_DEFAULT_SONNET_MODEL': 'glm-5.3[1M]',
            'ANTHROPIC_DEFAULT_HAIKU_MODEL': 'glm-5-turbo'}})),
        ('p2', 'claude', 'LongCat', '', 1, json.dumps({'env': {
            'ANTHROPIC_BASE_URL': 'https://api.longcat.chat/anthropic',
            'ANTHROPIC_AUTH_TOKEN': 'SECRET-LONGCAT-TOKEN',
            'ANTHROPIC_DEFAULT_SONNET_MODEL': 'LongCat-2.0'}})),
        ('p3', 'codex', 'Zhipu GLM codex', '', 0, json.dumps({'env': {
            'ANTHROPIC_BASE_URL': 'https://open.bigmodel.cn/api/v1'}})),
        ('p4', 'claude', 'BrokenRow', '', 2, None),
    ]
    conn.executemany('INSERT INTO providers VALUES (?,?,?,?,?,?)', rows)
    conn.commit()
    conn.close()
    return path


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


class ConfigTests(unittest.TestCase):
    def test_load_falls_back_on_missing_or_broken_file(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / 'config.json'
            self.assertEqual(config.load(file), config.DEFAULTS)
            file.write_text('{ broken')
            self.assertEqual(config.load(file), config.DEFAULTS)
            file.write_text('["not", "a", "dict"]')
            self.assertEqual(config.load(file), config.DEFAULTS)

    def test_load_rejects_lookalike_upstream_hosts(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / 'config.json'
            file.write_text(json.dumps({'main_upstream': 'http://127.0.0.1.evil.com'}))
            self.assertEqual(config.load(file)['main_upstream'], config.DEFAULTS['main_upstream'])

    def test_load_per_key_fallback_and_save_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / 'config.json'
            file.write_text(json.dumps({'text_models': ['gpt-6.1-sol'], 'port': 'bad', 'extra': 1}))
            loaded = config.load(file)
            self.assertEqual(loaded['text_models'], ['gpt-6.1-sol'])
            self.assertEqual(loaded['port'], config.DEFAULTS['port'])
            config.save({'vision_model': 'glm-4.6v'}, file)
            self.assertEqual(json.loads(file.read_text()), {'vision_model': 'glm-4.6v'})
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_save_rejects_invalid_values(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / 'config.json'
            for bad in ({'text_models': []}, {'text_models': ['glm-5.3'], 'vision_model': 'glm-5.3'},
                        {'text_models': ['bad name']}, {'port': 70000}):
                with self.assertRaises(ValueError):
                    config.save(bad, file)
            self.assertFalse(file.exists())


class ProviderTests(unittest.TestCase):
    def test_parse_models_slots_and_flags(self):
        with tempfile.TemporaryDirectory() as d:
            db = make_db(Path(d) / 'cc.db')
            plist, error = panel.providers(db)
            self.assertIsNone(error)
            self.assertEqual([p['name'] for p in plist], ['ZhipuGLM', 'LongCat', 'BrokenRow'])
            zhipu = plist[0]
            self.assertEqual([m['name'] for m in zhipu['models']],
                             ['glm-5.3-flash', 'glm-5.3', 'glm-5-turbo'])
            self.assertEqual(zhipu['models'][1]['slot'], 'sonnet')
            self.assertTrue(zhipu['vision_eligible'])
            self.assertFalse(plist[1]['vision_eligible'])
            self.assertEqual(plist[2]['models'], [])  # NULL settings_config row tolerated
            self.assertNotIn('SECRET-ZHIPU-TOKEN', json.dumps(plist))

    def test_missing_db_reports_error(self):
        plist, error = panel.providers(Path('/nonexistent/cc.db'))
        self.assertEqual(plist, [])
        self.assertTrue(error)


class PanelHttpTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        d = Path(self.temp)
        self.db = make_db(d / 'cc.db')
        (d / 'cc-settings.json').write_text(json.dumps({'currentProviderClaude': 'p1'}))
        self.settings = d / 'settings.json'
        self.settings.write_text(json.dumps(
            {'env': {'ANTHROPIC_BASE_URL': 'http://127.0.0.1:15721'}, 'model': 'old'}))
        self.cfg = d / 'config.json'
        self.real_enable = manage.enable  # captured before the mock below replaces it
        live = d / 'live-state.json'
        live.write_text(json.dumps({'apps': {'claude': {'stack': {'keys': {'zhipu': 'p1'}}}}}))
        state = d / 'state'
        state.mkdir()
        self.owned = self.stack.enter_context(patch.object(manage, 'owned_pid', return_value=None))
        self.stack.enter_context(patch.object(manage, 'health', return_value=False))
        self.start_mock = self.stack.enter_context(patch.object(manage, 'start', MagicMock()))
        self.enable_mock = self.stack.enter_context(patch.object(manage, 'enable', MagicMock()))
        self.restart_mock = self.stack.enter_context(patch.object(manage, 'restart', MagicMock()))
        for target, attr, value in ((panel, 'DB', self.db), (panel, 'CC_SETTINGS', d / 'cc-settings.json'),
                                    (config, 'FILE', self.cfg), (manage, 'STATE', state),
                                    (manage, 'SETTINGS', self.settings), (manage, 'LIVE_STATE', live)):
            self.stack.enter_context(patch.object(target, attr, value))
        self.server = panel.PanelServer(('127.0.0.1', 0), panel.PanelHandler)
        self.stack.enter_context(running(self.server))

    def tearDown(self):
        self.stack.close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_address[1], timeout=3)
        conn.request(method, path, body, headers or {})
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, data

    def apply(self, **overrides):
        body = {'text_model': 'glm-5.3', 'text_provider_id': 'p1', 'vision_model': 'glm-5.3-flash',
                'provider_id': 'p1', 'sync_default': True, 'suffix_1m': True}
        body.update(overrides)
        return self.request('POST', '/api/apply', json.dumps(body).encode(),
                            {'Content-Type': 'application/json'})

    def test_state_page_and_no_token_leak(self):
        status, data = self.request('GET', '/api/state')
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertEqual(len(payload['providers']), 3)
        self.assertEqual(payload['current_provider'], 'p1')
        self.assertEqual(payload['aliases'], {'p1': 'zhipu'})
        self.assertEqual(payload['config'], config.DEFAULTS)
        # Default provider id is absent from the fake alias map, so the bare form is used.
        self.assertEqual(payload['target_model'], 'glm-5.3[1M]')
        self.assertEqual(payload['proxy'], {'running': False, 'health': {}})
        self.assertEqual(payload['claude'], {'base': 'http://127.0.0.1:15721', 'model': 'old'})
        self.assertNotIn(b'SECRET', data)
        status, data = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn('文本主模型'.encode(), data)
        self.assertIn(b'vision-custom', data)
        self.assertIn(b'id="exit"', data)
        self.assertIn(b'/api/exit', data)

    def test_foreign_origin_rejected_and_same_origin_allowed(self):
        status, _ = self.request('GET', '/api/state', headers={'Origin': 'https://evil.com'})
        self.assertEqual(status, 403)
        port = self.server.server_address[1]
        status, _ = self.request('POST', '/api/apply', b'{}',
                                 {'Origin': 'http://127.0.0.1:%s' % port, 'Content-Type': 'application/json'})
        self.assertEqual(status, 400)  # passed the origin guard, failed validation

    def test_forged_host_header_rejected(self):
        # DNS-rebent pages arrive without Origin; the Host pin still blocks them.
        status, _ = self.request('GET', '/api/state', headers={'Host': 'evil.com'})
        self.assertEqual(status, 403)
        status, _ = self.request('GET', '/api/state')
        self.assertEqual(status, 200)

    def test_apply_saves_config_starts_and_enables(self):
        status, data = self.apply()
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['enabled'])
        self.assertFalse(payload['restarted'])
        self.start_mock.assert_called_once()
        self.enable_mock.assert_called_once()
        self.restart_mock.assert_not_called()
        saved = json.loads(self.cfg.read_text())
        self.assertEqual(saved['text_models'], ['glm-5.3'])
        self.assertEqual(saved['text_provider_id'], 'p1')
        self.assertEqual(saved['vision_model'], 'glm-5.3-flash')
        self.assertEqual(saved['provider_id'], 'p1')
        self.assertEqual(saved['suffix_1m'], True)
        self.assertEqual(json.loads(self.settings.read_text())['model'], 'old')

    def test_apply_restarts_when_running(self):
        self.owned.return_value = 4321
        status, data = self.apply()
        self.assertEqual(status, 200)
        self.restart_mock.assert_called_once()
        self.start_mock.assert_not_called()
        self.enable_mock.assert_called_once()

    def test_apply_sync_false_skips_enable(self):
        status, data = self.apply(sync_default=False)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)['ok'])
        self.enable_mock.assert_not_called()
        self.assertTrue(self.cfg.exists())

    def test_apply_rejects_foreign_vision_provider_and_unknown_text_model(self):
        status, data = self.apply(provider_id='p2', vision_model='LongCat-2.0')
        self.assertEqual(status, 400)
        self.assertIn('open.bigmodel.cn', json.loads(data)['error'])
        self.assertFalse(self.cfg.exists())
        status, data = self.apply(text_model='nope', text_provider_id='p1')
        self.assertEqual(status, 400)
        self.assertFalse(self.cfg.exists())
        status, data = self.apply(text_model='LongCat-2.0', text_provider_id='p1')
        self.assertEqual(status, 400)

    def test_apply_accepts_custom_vision_model(self):
        status, data = self.apply(vision_model='glm-4.6v')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(self.cfg.read_text())['vision_model'], 'glm-4.6v')

    def test_apply_reports_enable_failure(self):
        self.enable_mock.side_effect = RuntimeError('Start the proxy before enabling.')
        status, data = self.apply()
        self.assertEqual(status, 500)
        payload = json.loads(data)
        self.assertFalse(payload['ok'])
        self.assertTrue(any('Enable failed' in m for m in payload['messages']))
        self.assertTrue(self.cfg.exists())

    def test_apply_unexpected_exception_returns_json_500(self):
        # e.g. a broken settings.json makes manage internals raise ValueError past the guards
        self.restart_mock.side_effect = ValueError('Expecting value: line 1 column 1 (char 0)')
        self.owned.return_value = 4321
        status, data = self.apply()
        self.assertEqual(status, 500)
        payload = json.loads(data)
        self.assertFalse(payload['ok'])
        self.assertIn('应用失败', payload['error'])

    def test_apply_db_error_returns_503(self):
        with patch.object(panel, 'providers', return_value=([], 'Cannot read the CC Switch database.')):
            status, data = self.apply()
        self.assertEqual(status, 503)
        self.assertFalse(json.loads(data)['ok'])
        self.assertFalse(self.cfg.exists())

    def test_apply_rejects_text_equals_vision_and_unhashable_provider(self):
        status, data = self.apply(vision_model='glm-5.3')
        self.assertEqual(status, 400)
        status, data = self.apply(text_provider_id=['p1'])
        self.assertEqual(status, 400)

    def test_apply_non_bool_flags_fall_back_to_default(self):
        # JSON strings like "false" must not be truthy-coerced.
        status, data = self.apply(sync_default='false', suffix_1m='no')
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)['ok'])
        self.enable_mock.assert_called_once()  # default True applied
        self.assertTrue(json.loads(self.cfg.read_text())['suffix_1m'])

    def exit(self, headers=None):
        return self.request('POST', '/api/exit', None, headers or {})

    def test_exit_reverses_enable_and_keeps_panel(self):
        self.owned.return_value = 4321
        terminate = self.stack.enter_context(patch.object(manage, '_terminate', MagicMock()))
        original = json.loads(self.settings.read_text())
        self.enable_mock.side_effect = self.real_enable
        with patch.object(manage, 'health', return_value=True):
            status, _ = self.apply()
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(self.settings.read_text())['env']['ANTHROPIC_BASE_URL'], manage.URL)
        status, data = self.exit()
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertTrue(payload['ok'])
        self.assertEqual(json.loads(self.settings.read_text()), original)
        self.assertFalse((manage.STATE / 'active.json').exists())
        terminate.assert_called_once_with(4321)
        # Exit only leaves proxy mode: the panel keeps serving and reflects the direct endpoint.
        status, data = self.request('GET', '/api/state')
        self.assertEqual(status, 200)
        current = json.loads(data)
        self.assertFalse(current['proxy']['running'])
        self.assertEqual(current['claude'], {'base': 'http://127.0.0.1:15721', 'model': 'old'})

    def test_exit_without_rollback_record_keeps_proxy_and_panel(self):
        # Claude Code points at the proxy but no enable record exists: stopping would strand it.
        self.settings.write_text(json.dumps({'env': {'ANTHROPIC_BASE_URL': manage.URL}, 'model': 'x'}))
        self.owned.return_value = 4321
        terminate = self.stack.enter_context(patch.object(manage, '_terminate', MagicMock()))
        before = self.settings.read_bytes()
        status, data = self.exit()
        self.assertEqual(status, 500)
        payload = json.loads(data)
        self.assertFalse(payload['ok'])
        self.assertIn('退出未完成', payload['error'])
        self.assertTrue(any('rollback' in m for m in payload['messages']))
        self.assertEqual(self.settings.read_bytes(), before)
        terminate.assert_not_called()
        status, _ = self.request('GET', '/api/state')
        self.assertEqual(status, 200)

    def test_exit_with_nothing_to_undo_keeps_panel(self):
        status, data = self.exit()
        self.assertEqual(status, 200)
        payload = json.loads(data)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['messages'], ['Proxy stopped.'])
        status, _ = self.request('GET', '/api/state')
        self.assertEqual(status, 200)

    def test_exit_unexpected_exception_returns_json_500(self):
        self.settings.write_text(json.dumps({'env': {'ANTHROPIC_BASE_URL': manage.URL}, 'model': 'x'}))
        self.owned.return_value = 4321
        terminate = self.stack.enter_context(patch.object(manage, '_terminate', MagicMock()))
        broken = self.stack.enter_context(patch.object(manage, 'rollback', MagicMock()))
        broken.side_effect = ValueError('Expecting value: line 1 column 1 (char 0)')
        status, data = self.exit()
        self.assertEqual(status, 500)
        payload = json.loads(data)
        self.assertFalse(payload['ok'])
        self.assertIn('退出失败', payload['error'])
        terminate.assert_not_called()
        status, _ = self.request('GET', '/api/state')
        self.assertEqual(status, 200)

    def test_exit_rejects_foreign_origin(self):
        status, _ = self.exit({'Origin': 'https://evil.com'})
        self.assertEqual(status, 403)
        status, _ = self.request('GET', '/api/state')
        self.assertEqual(status, 200)


if __name__ == '__main__':
    unittest.main()
