#!/usr/bin/env python3
"""Manage the optional local proxy. No command executes automatically on import."""
import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = Path.home() / '.claude-vision-proxy'
SETTINGS = Path.home() / '.claude/settings.json'
URL = 'http://127.0.0.1:15722'
MODEL = 'ccs-claude-zhipu--glm-5.3[1M]'


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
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


def enable():
    if not owned_pid() or not health():
        raise RuntimeError('Start the proxy before enabling.')
    active = STATE / 'active.json'
    config = json.loads(SETTINGS.read_text())
    env = config.setdefault('env', {})
    current_base = env.get('ANTHROPIC_BASE_URL', '').rstrip('/')
    if current_base == URL and active.exists():
        config['model'] = MODEL
        atomic(SETTINGS, config)
        print('Proxy endpoint retained; main model set to GLM-5.3. Original backup retained.')
        return
    if current_base != 'http://127.0.0.1:15721':
        raise RuntimeError('Current Claude endpoint is not the expected CC Switch loopback endpoint.')
    backup = STATE / ('settings-backup-%s.json' % time.time_ns())
    atomic(backup, config)
    record = {'backup': str(backup), 'base_present': 'ANTHROPIC_BASE_URL' in env,
              'base': env.get('ANTHROPIC_BASE_URL'), 'model_present': 'model' in config,
              'model': config.get('model')}
    # Save rollback data before changing the live settings.
    if active.exists():
        atomic(STATE / ('previous-enable-%s.json' % time.time_ns()), json.loads(active.read_text()))
    atomic(active, record)
    env['ANTHROPIC_BASE_URL'] = URL
    config['model'] = MODEL
    atomic(SETTINGS, config)
    print('Enabled: restart Claude Code. Main model is GLM-5.3; backup is private.')


def rollback():
    active = STATE / 'active.json'
    if not active.exists():
        print('No active settings change to roll back.')
        return
    record = json.loads(active.read_text())
    config = json.loads(SETTINGS.read_text())
    env = config.setdefault('env', {})
    conflicts = []
    if env.get('ANTHROPIC_BASE_URL') == URL:
        if record['base_present']:
            env['ANTHROPIC_BASE_URL'] = record['base']
        else:
            env.pop('ANTHROPIC_BASE_URL', None)
    elif env.get('ANTHROPIC_BASE_URL') != record.get('base'):
        conflicts.append('ANTHROPIC_BASE_URL')
    if config.get('model') == MODEL:
        if record['model_present']:
            config['model'] = record['model']
        else:
            config.pop('model', None)
    elif config.get('model') != record.get('model'):
        conflicts.append('model')
    atomic(SETTINGS, config)
    if conflicts:
        print('Restored unchanged fields; kept later edits to: ' + ', '.join(conflicts))
        print('Rollback record retained for inspection; private backup remains available.')
    else:
        active.unlink()
        print('Restored previous endpoint/model; restart Claude Code. Other settings preserved.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['start', 'stop', 'status', 'enable', 'rollback'])
    args = parser.parse_args()
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(STATE, 0o700)
    try:
        if args.command == 'start':
            start()
        elif args.command == 'status':
            print('Process: ' + ('running' if owned_pid() and health() else 'not running'))
            config = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
            print('Endpoint: ' + ('enabled' if config.get('env', {}).get('ANTHROPIC_BASE_URL') == URL else 'not enabled / overwritten'))
            print('Main model: ' + ('GLM-5.3' if config.get('model') == MODEL else 'different / overwritten'))
        elif args.command == 'stop':
            config = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
            if config.get('env', {}).get('ANTHROPIC_BASE_URL') == URL:
                raise RuntimeError('Run rollback before stopping the proxy used by Claude Code.')
            pid = owned_pid()
            if pid:
                os.kill(pid, signal.SIGTERM)
                (STATE / 'proxy.pid').unlink(missing_ok=True)
            print('Proxy stopped.')
        elif args.command == 'enable':
            enable()
        else:
            rollback()
    except Exception as exc:
        # These messages are controlled metadata, not settings or request payloads.
        print('Operation failed: ' + (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
