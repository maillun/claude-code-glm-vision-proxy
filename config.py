#!/usr/bin/env python3
"""Persisted model choices for the proxy; missing or broken files fall back to built-in defaults."""
import json
import os
import re
import tempfile
from pathlib import Path

STATE = Path.home() / '.claude-vision-proxy'
FILE = STATE / 'config.json'

# Personal CC Switch provider id is stripped before publishing; set your own
# (or leave blank and pick providers in the panel, which persists them itself).
DEFAULT_PROVIDER = ''
DEFAULTS = {
    'text_models': ['glm-5.3'],
    'text_provider_id': DEFAULT_PROVIDER,
    'vision_model': 'glm-5.3-flash',
    'provider_id': DEFAULT_PROVIDER,
    'suffix_1m': True,
    'port': 15722,
    'main_upstream': 'http://127.0.0.1:15721',
    'db': None,
}

FORBIDDEN = re.compile(r'[\x00-\x1f\x7f\s]')
LOOPBACK_URL = re.compile(r'http://127\.0\.0\.1(?::\d{1,5})?')


def valid_name(value):
    return isinstance(value, str) and 0 < len(value) <= 200 and not FORBIDDEN.search(value)


def _valid(key, value):
    if key == 'text_models':
        return isinstance(value, list) and bool(value) and all(valid_name(x) for x in value)
    if key in ('vision_model',):
        return valid_name(value)
    if key in ('text_provider_id', 'provider_id'):
        return isinstance(value, str) and 0 < len(value) <= 200 and not FORBIDDEN.search(value)
    if key == 'suffix_1m':
        return isinstance(value, bool)
    if key == 'port':
        return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535
    if key == 'main_upstream':
        # Exact loopback form only; 'http://127.0.0.1.evil.com' must not pass validation.
        return isinstance(value, str) and bool(LOOPBACK_URL.fullmatch(value))
    if key == 'db':
        return value is None or (isinstance(value, str) and bool(value))
    return False


def load(path=None):
    file = Path(path) if path else FILE
    try:
        raw = json.loads(file.read_text())
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    merged = {}
    for key, fallback in DEFAULTS.items():
        value = raw.get(key, fallback)
        merged[key] = value if _valid(key, value) else fallback
    return merged


def save(data, path=None):
    out = {}
    for key in DEFAULTS:
        if key in data:
            if not _valid(key, data[key]):
                raise ValueError('Invalid config value for %s.' % key)
            out[key] = data[key]
    if out.get('vision_model') and out.get('vision_model') in (out.get('text_models') or []):
        raise ValueError('Vision model must differ from text models.')
    atomic_json(Path(path) if path else FILE, out)
    return out


def atomic_json(path, value):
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
