#!/usr/bin/env python3
"""Loopback-only model picker panel; reads CC Switch read-only and never exposes credentials."""
import argparse
import contextlib
import http.server
import io
import json
import sqlite3
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

import config
import manage

PANEL_PORT = 15723
DB = Path.home() / '.cc-switch/cc-switch.db'
CC_SETTINGS = Path.home() / '.cc-switch/settings.json'
VISION_HOST = 'open.bigmodel.cn'
SLOTS = [('opus', 'ANTHROPIC_DEFAULT_OPUS_MODEL'), ('sonnet', 'ANTHROPIC_DEFAULT_SONNET_MODEL'),
         ('haiku', 'ANTHROPIC_DEFAULT_HAIKU_MODEL'), ('fable', 'ANTHROPIC_DEFAULT_FABLE_MODEL'),
         ('asked', 'ANTHROPIC_MODEL')]
MAX_APPLY_BODY = 64 * 1024


def providers(db_path):
    try:
        uri = Path(db_path).resolve().as_uri() + '?mode=ro'
        with sqlite3.connect(uri, uri=True) as conn:
            rows = conn.execute('SELECT id, name, category, settings_config FROM providers '
                                'WHERE app_type=? ORDER BY sort_index, name', ('claude',)).fetchall()
    except Exception:
        return [], 'Cannot read the CC Switch database.'
    result = []
    for pid, name, category, raw in rows:
        try:
            env = json.loads(raw).get('env') or {}
        except (ValueError, AttributeError, TypeError):
            # A single malformed row (e.g. NULL settings_config) must not break the panel.
            env = {}
        if not isinstance(env, dict):
            env = {}
        base = env.get('ANTHROPIC_BASE_URL') or ''
        host = urllib.parse.urlsplit(base).hostname or ''
        models, seen = [], set()
        for slot, key in SLOTS:
            value = env.get(key)
            if not isinstance(value, str) or not value:
                continue
            value = value.removesuffix('[1M]')
            if value and value not in seen:
                seen.add(value)
                models.append({'name': value, 'slot': slot})
        result.append({'id': pid, 'name': name or base or pid[:8], 'category': category or '',
                       'base': base, 'models': models, 'vision_eligible': host == VISION_HOST})
    return result, None


def current_provider():
    try:
        return json.loads(CC_SETTINGS.read_text()).get('currentProviderClaude') or ''
    except (OSError, ValueError):
        return ''


def proxy_state():
    # manage.URL (and thus this status) only covers the default port 15722, like the CLI.
    running = bool(manage.owned_pid()) and manage.health()
    info = {}
    if running:
        try:
            with urllib.request.urlopen(manage.URL + '/healthz', timeout=2) as r:
                info = json.load(r)
        except Exception:
            running = False
    return {'running': running, 'health': info}


def claude_settings():
    try:
        data = json.loads(manage.SETTINGS.read_text())
        return {'base': data.get('env', {}).get('ANTHROPIC_BASE_URL', ''), 'model': data.get('model', '')}
    except (OSError, ValueError):
        return {'base': '', 'model': ''}


def state():
    stored = config.load()
    db_path = Path(stored['db']) if stored.get('db') else DB
    plist, error = providers(db_path)
    return {'providers': plist, 'provider_error': error, 'current_provider': current_provider(),
            'aliases': manage.alias_map(), 'config': stored, 'target_model': manage.target_model(stored),
            'proxy': proxy_state(), 'claude': claude_settings()}


def _run(action):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        action()
    return buffer.getvalue().splitlines()


def _flag(body, key, default):
    value = body.get(key, default)
    return value if isinstance(value, bool) else default


def apply_selection(body):
    try:
        return _apply_selection(body)
    except Exception as exc:
        # Same posture as manage.py: RuntimeError/ValueError carry safe messages, others only a type name.
        detail = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
        return 500, {'ok': False, 'error': '应用失败：%s' % detail}


def _apply_selection(body):
    if not isinstance(body, dict):
        return 400, {'error': 'Invalid request body.'}
    stored = config.load()
    db_path = Path(stored['db']) if stored.get('db') else DB
    plist, provider_error = providers(db_path)
    if provider_error:
        return 503, {'ok': False, 'error': provider_error}
    by_id = {p['id']: p for p in plist}
    text_model = body.get('text_model')
    text_provider = body.get('text_provider_id')
    vision_model = body.get('vision_model')
    provider_id = body.get('provider_id')
    suffix_1m = _flag(body, 'suffix_1m', True)
    sync_default = _flag(body, 'sync_default', True)
    if not config.valid_name(text_model) or not isinstance(text_provider, str) or text_provider not in by_id:
        return 400, {'error': '文本主模型必须从 CC Switch 供应商列表中选择。'}
    if text_model not in [m['name'] for m in by_id[text_provider]['models']]:
        if text_model not in stored['text_models'] or text_provider != stored['text_provider_id']:
            return 400, {'error': '文本主模型必须属于所选供应商。'}
    if not config.valid_name(vision_model):
        return 400, {'error': '视觉模型名无效。'}
    if not isinstance(provider_id, str):
        return 400, {'error': '视觉凭据供应商必须是 open.bigmodel.cn 官方智谱供应商。'}
    holder = by_id.get(provider_id)
    if holder is None or not holder['vision_eligible']:
        return 400, {'error': '视觉凭据供应商必须是 open.bigmodel.cn 官方智谱供应商。'}
    new = dict(stored)
    new.update({'text_models': [text_model], 'text_provider_id': text_provider,
                'vision_model': vision_model, 'provider_id': provider_id, 'suffix_1m': suffix_1m})
    try:
        config.save(new)
    except ValueError as exc:
        return 400, {'error': str(exc)}
    messages, restarted, enabled, ok = [], False, False, True
    if manage.owned_pid():
        try:
            messages += _run(manage.restart)
            restarted = True
        except RuntimeError as exc:
            ok = False
            messages.append('Restart failed: %s' % exc)
    else:
        try:
            messages.append('Proxy was not running; started it.')
            messages += _run(manage.start)
        except RuntimeError as exc:
            ok = False
            messages.append('Start failed: %s' % exc)
    if sync_default:
        try:
            messages += _run(manage.enable)
            enabled = True
        except RuntimeError as exc:
            ok = False
            messages.append('Enable failed: %s' % exc)
    return (200 if ok else 500), {'ok': ok, 'restarted': restarted, 'enabled': enabled,
                                  'messages': messages, 'config': config.load(),
                                  'proxy': proxy_state(), 'target_model': manage.target_model()}


def exit_service():
    try:
        return _exit_service()
    except Exception as exc:
        detail = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
        return 500, {'ok': False, 'error': '退出失败：%s' % detail}


def _exit_service():
    # Leave proxy mode only: restore Claude Code and stop the proxy. The panel stays open so the
    # user can apply again. One lock across both steps so a concurrent apply cannot restart between.
    with manage._LOCK:
        messages = []
        if claude_settings()['base'] == manage.URL:
            messages += _run(manage.rollback)
        try:
            messages += _run(manage.stop)  # refuses while Claude Code still points at the proxy
        except RuntimeError as exc:
            return 500, {'ok': False, 'error': '退出未完成：Claude Code 仍指向代理，已保留代理和面板。',
                         'messages': messages + [str(exc)], 'proxy': proxy_state(),
                         'claude': claude_settings()}
    return 200, {'ok': True, 'messages': messages, 'proxy': proxy_state(), 'claude': claude_settings()}


PAGE = '''<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>视觉代理 · 模型选择</title>
<style>
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; margin: 0;
       background: #f5f6f8; color: #1c1e21; }
header { background: #1f2937; color: #fff; padding: 14px 22px; }
header h1 { font-size: 17px; margin: 0 0 4px; }
.status { font-size: 12.5px; color: #cbd5e1; }
.status b { color: #7ee2a8; font-weight: 600; }
.status b.off { color: #f3b563; }
main { max-width: 780px; margin: 18px auto; padding: 0 14px; }
section { background: #fff; border: 1px solid #e5e7eb; border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; }
h2 { font-size: 14.5px; margin: 0 0 10px; }
h2 small { color: #6b7280; font-weight: 400; margin-left: 6px; }
.group { margin-bottom: 10px; }
.gname { font-size: 13px; color: #374151; margin-bottom: 5px; font-weight: 600; }
.tag { font-size: 11px; background: #eef2ff; color: #4f46e5; border-radius: 4px; padding: 1px 6px; margin-left: 4px; font-weight: 400; }
.tag.v { background: #ecfdf5; color: #047857; }
.items { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 4px 12px; }
.item { display: flex; align-items: center; gap: 7px; font-size: 13px; padding: 3px 4px; border-radius: 6px; }
.item:hover { background: #f3f4f6; }
.slot { color: #9ca3af; font-size: 11px; }
label.opt { display: flex; align-items: center; gap: 8px; font-size: 13.5px; margin: 8px 0; }
.preview { font-size: 12.5px; color: #4b5563; margin-top: 8px; }
.preview code { background: #f3f4f6; padding: 2px 7px; border-radius: 5px; font-size: 12px; }
.custom { margin-top: 8px; font-size: 13px; }
.custom input { width: 240px; padding: 5px 8px; border: 1px solid #d1d5db; border-radius: 6px; font-size: 13px; }
.hint { color: #6b7280; font-size: 12.5px; }
button { background: #2563eb; color: #fff; border: 0; border-radius: 8px; padding: 9px 22px;
         font-size: 14px; cursor: pointer; }
button:disabled { background: #9ca3af; cursor: not-allowed; }
button.secondary { background: #fff; color: #b91c1c; border: 1px solid #fca5a5; margin-left: 10px; }
button.secondary:hover { background: #fef2f2; }
button.secondary:disabled { background: #fff; color: #fca5a5; border-color: #fecaca; }
#messages { margin-top: 10px; font-size: 12.5px; color: #374151; white-space: pre-line; }
#messages .err { color: #b91c1c; }
</style>
</head>
<body>
<header>
  <h1>Claude 视觉代理 · 模型选择面板</h1>
  <div class="status" id="status">加载中…</div>
</header>
<main>
  <section>
    <h2>文本主模型<small>接收图片转写文字后继续推理和调度工具</small></h2>
    <div id="text-list"></div>
  </section>
  <section>
    <h2>视觉模型<small>把图片解析成文字；凭据限 open.bigmodel.cn 官方智谱供应商</small></h2>
    <div id="vision-list"></div>
    <div class="custom">自定义视觉模型名（列表外，如 glm-4.6v）：
      <input id="vision-custom" placeholder="留空则使用上方勾选"></div>
  </section>
  <section>
    <label class="opt"><input type="checkbox" id="sync-default" checked> 同步设为 Claude Code 默认模型（写入 settings.json 的 model 字段）</label>
    <label class="opt"><input type="checkbox" id="suffix-1m" checked> 默认模型带 [1M] 后缀（长上下文变体）</label>
    <div class="preview">将写入 settings.json 的 model：<code id="preview"></code></div>
  </section>
  <section>
    <button id="apply">应用并重启代理</button>
    <button id="exit" class="secondary">退出</button>
    <div class="hint" style="margin-top:8px">退出只退出图片解析能力：恢复 Claude Code 直连并停止代理，本面板保持打开；点「应用并重启代理」即可重新启用。</div>
    <div id="messages"></div>
  </section>
</main>
<script>
let S = null;

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function textSel() {
  const r = document.querySelector('input[name=text]:checked');
  if (r) return {model: r.value, provider: r.dataset.p};
  return {model: (S.config.text_models || [])[0] || '', provider: S.config.text_provider_id};
}

function visionSel() {
  const custom = document.getElementById('vision-custom').value.trim();
  if (custom) return {model: custom, provider: S.config.provider_id};
  const r = document.querySelector('input[name=vision]:checked');
  if (r) return {model: r.value, provider: r.dataset.p};
  return {model: S.config.vision_model, provider: S.config.provider_id};
}

function updatePreview() {
  const sel = textSel();
  const alias = (S.aliases || {})[sel.provider];
  const sfx = document.getElementById('suffix-1m').checked ? '[1M]' : '';
  document.getElementById('preview').textContent =
    alias ? ('ccs-claude-' + alias + '--' + sel.model + sfx) : (sel.model + sfx);
}

function render() {
  const px = S.proxy.running
    ? '<b>代理运行中</b>' + (S.proxy.health.vision ? '（视觉 ' + esc(S.proxy.health.vision) + '）' : '')
    : '<b class="off">代理未运行</b>';
  const ep = S.claude.base === 'http://127.0.0.1:15722'
    ? '已接入 Claude Code' : '<b class="off">未接入 Claude Code</b>（当前 base：' + esc(S.claude.base || '无') + '）';
  document.getElementById('status').innerHTML =
    px + ' · ' + ep + ' · 当前默认模型：' + esc(S.claude.model || '（未设置）');

  let html = '';
  if (S.provider_error) html += '<div class="hint">' + esc(S.provider_error) + '</div>';
  const cur = (S.config.text_models || [])[0], curP = S.config.text_provider_id;
  let found = false;
  S.providers.forEach(p => {
    if (!p.models.length) return;
    html += '<div class="group"><div class="gname">' + esc(p.name) +
      (p.id === S.current_provider ? '<span class="tag">当前供应商</span>' : '') +
      (p.vision_eligible ? '<span class="tag v">智谱官方</span>' : '') + '</div><div class="items">';
    p.models.forEach(m => {
      const checked = (m.name === cur && p.id === curP);
      if (checked) found = true;
      html += '<label class="item"><input type="radio" name="text" value="' + esc(m.name) +
        '" data-p="' + esc(p.id) + '"' + (checked ? ' checked' : '') + '> ' + esc(m.name) +
        ' <span class="slot">' + esc(m.slot) + '</span></label>';
    });
    html += '</div></div>';
  });
  if (!found && cur) {
    html += '<div class="group"><div class="gname">当前配置（未在 CC Switch 中发现）</div><div class="items">' +
      '<label class="item"><input type="radio" name="text" value="' + esc(cur) + '" data-p="' + esc(curP) +
      '" checked> ' + esc(cur) + '</label></div></div>';
  }
  document.getElementById('text-list').innerHTML = html || '<div class="hint">未发现任何供应商。</div>';

  let vh = '', visionNames = [];
  // Several providers list the same model; one radio only: the configured provider, else the
  // first provider listing the model. Otherwise the last rendered radio wins and apply sends it.
  const exactVision = S.providers.some(p => p.vision_eligible && p.id === S.config.provider_id &&
    p.models.some(m => m.name === S.config.vision_model));
  let fallbackChecked = false;
  S.providers.filter(p => p.vision_eligible).forEach(p => {
    vh += '<div class="group"><div class="gname">' + esc(p.name) + '</div><div class="items">';
    p.models.forEach(m => {
      visionNames.push(m.name);
      const checked = m.name === S.config.vision_model &&
        (exactVision ? p.id === S.config.provider_id : !fallbackChecked);
      if (checked) fallbackChecked = true;
      vh += '<label class="item"><input type="radio" name="vision" value="' + esc(m.name) + '" data-p="' +
        esc(p.id) + '"' + (checked ? ' checked' : '') + '> ' + esc(m.name) +
        ' <span class="slot">' + esc(m.slot) + '</span></label>';
    });
    vh += '</div></div>';
  });
  document.getElementById('vision-list').innerHTML = vh ||
    '<div class="hint">未发现 open.bigmodel.cn 供应商，请在下方手动输入视觉模型名。</div>';
  document.getElementById('vision-custom').value =
    visionNames.indexOf(S.config.vision_model) === -1 ? (S.config.vision_model || '') : '';
  document.getElementById('suffix-1m').checked = S.config.suffix_1m !== false;
  document.getElementById('sync-default').checked = true;
  updatePreview();

  document.getElementById('text-list').onchange = e => {
    if (e.target.name === 'text') {
      document.getElementById('suffix-1m').checked = e.target.value.indexOf('glm-') === 0;
      updatePreview();
    }
  };
  document.getElementById('vision-list').onchange = e => {
    if (e.target.name === 'vision') document.getElementById('vision-custom').value = '';
  };
  document.getElementById('vision-custom').oninput = () => {
    document.querySelectorAll('input[name=vision]').forEach(r => { r.checked = false; });
  };
  document.getElementById('suffix-1m').onchange = updatePreview;
}

async function load() {
  try {
    S = await (await fetch('/api/state')).json();
    render();
    document.getElementById('apply').disabled = !S.providers.length;
  } catch (e) {
    document.getElementById('status').textContent = '加载失败：' + e;
  }
}

document.getElementById('apply').onclick = async () => {
  const btn = document.getElementById('apply'), box = document.getElementById('messages');
  btn.disabled = true;  // serialize applies: concurrent restart/start would race on the proxy
  box.textContent = '应用中…';
  const sel = textSel(), vis = visionSel();
  try {
    const r = await fetch('/api/apply', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text_model: sel.model, text_provider_id: sel.provider,
                            vision_model: vis.model, provider_id: vis.provider,
                            sync_default: document.getElementById('sync-default').checked,
                            suffix_1m: document.getElementById('suffix-1m').checked})});
    const data = await r.json();
    box.innerHTML = (data.ok ? '' : '<span class="err">部分步骤失败。</span>') +
      esc((data.messages || []).join('\\n') || (data.error || '完成'));
    load();
  } catch (e) {
    box.innerHTML = '<span class="err">请求失败：' + esc(String(e)) + '</span>';
  } finally {
    btn.disabled = false;
  }
};

document.getElementById('exit').onclick = async () => {
  if (!confirm('退出会恢复 Claude Code 直连并停止图片解析代理，已打开的 Claude Code 需要重新打开。确定退出？')) return;
  const btn = document.getElementById('exit'), box = document.getElementById('messages');
  btn.disabled = true;  // same serialization as apply: exit must not race a restart
  document.getElementById('apply').disabled = true;
  box.textContent = '退出中…';
  try {
    const r = await fetch('/api/exit', {method: 'POST'});
    const data = await r.json();
    box.innerHTML = (r.ok && data.ok ? '' : '<span class="err">退出未完成。</span>') +
      esc((data.messages || []).join('\\n') || data.error || '完成');
  } catch (e) {
    box.innerHTML = '<span class="err">请求失败：' + esc(String(e)) + '</span>';
  } finally {
    btn.disabled = false;
    load();  // the panel stays open: refresh the status line and lists
  }
};

load();
</script>
</body>
</html>
'''


class PanelHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def reply(self, code, body, content_type):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def json_reply(self, code, payload):
        self.reply(code, json.dumps(payload, ensure_ascii=False).encode(), 'application/json; charset=utf-8')

    def guard(self):
        # Same-origin browser POST fetches carry Origin; only foreign origins are rejected.
        # Host is pinned as well: rebinding pages reach us without Origin but cannot forge Host.
        port = self.server.server_address[1]
        if self.headers.get('Host', '') not in ('127.0.0.1:%s' % port, 'localhost:%s' % port, '[::1]:%s' % port):
            self.json_reply(403, {'error': 'Unexpected Host header.'})
            return False
        origin = self.headers.get('Origin')
        if origin and origin not in ('http://127.0.0.1:%s' % port, 'http://localhost:%s' % port, 'http://[::1]:%s' % port):
            self.json_reply(403, {'error': 'Browser-origin requests are not supported.'})
            return False
        return True

    def do_GET(self):
        if not self.guard():
            return
        if self.path == '/':
            self.reply(200, PAGE.encode(), 'text/html; charset=utf-8')
        elif self.path == '/api/state':
            self.json_reply(200, state())
        else:
            self.json_reply(404, {'error': 'Not found.'})

    def do_POST(self):
        if not self.guard():
            return
        if self.path == '/api/exit':
            code, result = exit_service()
            self.json_reply(code, result)
            return
        if self.path != '/api/apply':
            self.json_reply(404, {'error': 'Not found.'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_APPLY_BODY:
            self.json_reply(413, {'error': 'Request body exceeds limit.'})
            return
        body = self.rfile.read(length) if length else b''
        if length and len(body) != length:
            self.json_reply(400, {'error': 'Incomplete request body.'})
            return
        try:
            payload = json.loads(body or b'{}')
        except (ValueError, UnicodeDecodeError):
            self.json_reply(400, {'error': 'Invalid JSON request.'})
            return
        code, result = apply_selection(payload)
        self.json_reply(code, result)


class PanelServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=PANEL_PORT)
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    server = PanelServer(('127.0.0.1', args.port), PanelHandler)
    url = 'http://127.0.0.1:%s' % args.port
    print('Model panel listening on ' + url + ' (Ctrl-C to stop)', flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
