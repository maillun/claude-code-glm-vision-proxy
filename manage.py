#!/usr/bin/env python3
"""Manage the optional local proxy. No command executes automatically on import."""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import config

ROOT = Path(__file__).resolve().parent
STATE = Path.home() / '.claude-vision-proxy'
SETTINGS = Path.home() / '.claude/settings.json'
LIVE_STATE = Path.home() / '.cc-switch/live-state.json'
URL = 'http://127.0.0.1:15722'
# Pre-config.json enable records stored no model value; rollback still compares against this.
LEGACY_MODEL = 'ccs-claude-zhipu--glm-5.3[1M]'
# Aliases outside this charset would produce a model string the proxy regex never matches.
ALIAS_OK = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
# Serializes start/stop/restart within one process (panel threads and CLI share it).
_LOCK = threading.RLock()


def alias_map(path=None):
    # CC Switch stack keys map alias -> provider id; invert to find the routing prefix.
    try:
        keys = json.loads((Path(path) if path else LIVE_STATE).read_text())['apps']['claude']['stack']['keys']
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return {v: k for k, v in keys.items() if isinstance(k, str) and isinstance(v, str)}


def target_model(stored=None):
    stored = stored or config.load()
    base = stored['text_models'][0] if stored.get('text_models') else 'glm-5.3'
    suffix = '[1M]' if stored.get('suffix_1m', True) else ''
    alias = alias_map().get(stored.get('text_provider_id', ''))
    # An alias the proxy prefix regex cannot match would silently disable image conversion.
    if alias and not ALIAS_OK.fullmatch(alias):
        alias = None
    return ('ccs-claude-%s--%s%s' % (alias, base, suffix)) if alias else base + suffix


def atomic(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def health():
    try:
        with urllib.request.urlopen(URL + '/healthz', timeout=2) as r:
            return json.load(r).get('status') == 'ok'
    except Exception:
        return False


def owned_pid():
    try:
        pid = int((STATE / 'proxy.pid').read_text())
        command = subprocess.check_output(['/bin/ps', '-p', str(pid), '-o', 'command='], text=True)
        if str(ROOT / 'proxy.py') in command:
            return pid
    except (OSError, ValueError, subprocess.CalledProcessError):
        pass
    return None


def start():
    with _LOCK:
        if owned_pid() and health():
            print('Proxy already running.')
            return
        if health():
            raise RuntimeError('Port is occupied by an unmanaged proxy; leaving it unchanged.')
        with (STATE / 'proxy.log').open('ab') as log:
            os.chmod(STATE / 'proxy.log', 0o600)
            process = subprocess.Popen([sys.executable, str(ROOT / 'proxy.py')], stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=log, start_new_session=True)
        for _ in range(30):
            if process.poll() is not None:
                raise RuntimeError('Proxy startup failed; inspect the local proxy log.')
            if health():
                (STATE / 'proxy.pid').write_text(str(process.pid))
                print('Proxy running on ' + URL)
                return
            time.sleep(0.1)
        process.terminate()
        raise RuntimeError('Proxy did not become ready.')


def _terminate(pid):
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # the process already exited between the pid check and the kill
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.1)
    (STATE / 'proxy.pid').unlink(missing_ok=True)


def restart():
    with _LOCK:
        pid = owned_pid()
        if not pid:
            start()
            return
        settings = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
        points_at_proxy = settings.get('env', {}).get('ANTHROPIC_BASE_URL') == URL
        if points_at_proxy:
            print('Restarting; in-flight Claude Code requests will be interrupted briefly.')
        _terminate(pid)
        try:
            start()
        except Exception:
            if points_at_proxy:
                print('Proxy is down while Claude Code still points at it; run rollback to restore the direct endpoint.')
            raise


def enable():
    if not owned_pid() or not health():
        raise RuntimeError('Start the proxy before enabling.')
    model = target_model()
    active = STATE / 'active.json'
    settings = json.loads(SETTINGS.read_text())
    env = settings.setdefault('env', {})
    current_base = env.get('ANTHROPIC_BASE_URL', '').rstrip('/')
    if current_base == URL and active.exists():
        settings['model'] = model
        atomic(SETTINGS, settings)
        print('Proxy endpoint retained; main model set to %s. Original backup retained.' % model)
        return
    if current_base != 'http://127.0.0.1:15721':
        raise RuntimeError('Current Claude endpoint is not the expected CC Switch loopback endpoint.')
    backup = STATE / ('settings-backup-%s.json' % time.time_ns())
    atomic(backup, settings)
    record = {'backup': str(backup), 'base_present': 'ANTHROPIC_BASE_URL' in env,
              'base': env.get('ANTHROPIC_BASE_URL'), 'model_present': 'model' in settings,
              'model': settings.get('model'), 'model_set': model}
    # Save rollback data before changing the live settings.
    if active.exists():
        atomic(STATE / ('previous-enable-%s.json' % time.time_ns()), json.loads(active.read_text()))
    atomic(active, record)
    env['ANTHROPIC_BASE_URL'] = URL
    settings['model'] = model
    atomic(SETTINGS, settings)
    print('Enabled: restart Claude Code. Main model is %s; backup is private.' % model)


def rollback():
    active = STATE / 'active.json'
    if not active.exists():
        print('No active settings change to roll back.')
        return
    record = json.loads(active.read_text())
    settings = json.loads(SETTINGS.read_text())
    env = settings.setdefault('env', {})
    conflicts = []
    if env.get('ANTHROPIC_BASE_URL') == URL:
        if record.get('base_present', False):
            env['ANTHROPIC_BASE_URL'] = record['base']
        else:
            env.pop('ANTHROPIC_BASE_URL', None)
    elif env.get('ANTHROPIC_BASE_URL') != record.get('base'):
        conflicts.append('ANTHROPIC_BASE_URL')
    if settings.get('model') == record.get('model_set', LEGACY_MODEL):
        if record.get('model_present', False):
            settings['model'] = record['model']
        else:
            settings.pop('model', None)
    elif settings.get('model') != record.get('model'):
        conflicts.append('model')
    atomic(SETTINGS, settings)
    if conflicts:
        print('Restored unchanged fields; kept later edits to: ' + ', '.join(conflicts))
        print('Rollback record retained for inspection; private backup remains available.')
    else:
        active.unlink()
        print('Restored previous endpoint/model; restart Claude Code. Other settings preserved.')


def ui():
    return subprocess.run([sys.executable, str(ROOT / 'panel.py')]).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['start', 'stop', 'status', 'enable', 'rollback', 'restart', 'ui'])
    args = parser.parse_args()
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(STATE, 0o700)
    try:
        if args.command == 'start':
            start()
        elif args.command == 'status':
            print('Process: ' + ('running' if owned_pid() and health() else 'not running'))
            settings = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
            print('Endpoint: ' + ('enabled' if settings.get('env', {}).get('ANTHROPIC_BASE_URL') == URL else 'not enabled / overwritten'))
            stored = config.load()
            expected = target_model(stored)
            print('Main model: ' + (expected if settings.get('model') == expected else 'different / overwritten'))
            print('Config: text=%s vision=%s provider=%s' %
                  (','.join(stored['text_models']), stored['vision_model'], stored['provider_id'][:8]))
        elif args.command == 'stop':
            settings = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
            if settings.get('env', {}).get('ANTHROPIC_BASE_URL') == URL:
                raise RuntimeError('Run rollback before stopping the proxy used by Claude Code.')
            with _LOCK:
                pid = owned_pid()
                if pid:
                    _terminate(pid)
            print('Proxy stopped.')
        elif args.command == 'enable':
            enable()
        elif args.command == 'restart':
            restart()
        elif args.command == 'ui':
            return ui()
        else:
            rollback()
    except Exception as exc:
        # These messages are controlled metadata, not settings or request payloads.
        print('Operation failed: ' + (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
