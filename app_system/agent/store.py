"""Files of the agent access in <ILVO_PATH>/agent/: config.json, proposals.json, audit.jsonl and backups/."""
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from datetime import datetime, timezone

from django.contrib.auth.hashers import check_password, make_password

import artof_utils.paths as paths

# One lock for all agent state. The app runs as one worker process (gunicorn_conf.py).
lock = threading.RLock()

PERMISSIONS = ('fields', 'parameters')
DEFAULT_CONFIG = {'enabled': False, 'pin': '', 'token_sha256': '', 'permissions': {name: False for name in PERMISSIONS}}
MIN_PIN_LENGTH = 6
MAX_PIN_FAILURES = 5
PIN_LOCK_SECONDS = 300
MAX_AUDIT_BYTES = 1_000_000

_pin_failures = {'count': 0, 'locked_until': 0.0}


class AgentError(Exception):
    """A refused request; the message is shown to the agent or the operator."""


def folder(*parts):
    return os.path.join(paths.base, 'agent', *parts)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _read(name, default):
    try:
        with open(folder(name)) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _write(name, data):
    # Written to a temporary file (mode 0600) and moved, so a power cut never leaves half a file
    os.makedirs(folder(), mode=0o700, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=folder())
    try:
        with os.fdopen(handle, 'w') as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, folder(name))
    except BaseException:
        os.unlink(temporary)
        raise


def config():
    """The stored configuration; an unreadable file counts as switched off."""
    try:
        stored = _read('config.json', {})
        permissions = stored.get('permissions', {})
        return {**DEFAULT_CONFIG, **stored, 'enabled': stored.get('enabled') is True,
                'permissions': {name: permissions.get(name) is True for name in PERMISSIONS}}
    except (OSError, ValueError, AttributeError):
        return {**DEFAULT_CONFIG, 'permissions': dict(DEFAULT_CONFIG['permissions']), 'unreadable': True}


def save_config(**changes):
    with lock:
        current = config()
        if current.pop('unreadable', False):
            raise AgentError('agent/config.json cannot be read. Repair or remove it on the robot first.')
        _write('config.json', {**current, **changes})


# Operator PIN
def set_first_pin(pin):
    if config()['pin']:
        raise AgentError('There already is a PIN.')
    if len(pin) < MIN_PIN_LENGTH:
        raise AgentError(f'Choose a PIN of at least {MIN_PIN_LENGTH} characters.')
    save_config(pin=make_password(pin))


def require_pin(pin):
    with lock:
        wait = _pin_failures['locked_until'] - time.monotonic()
        if wait > 0:
            raise AgentError(f'Too many wrong PINs. Try again in {int(wait) + 1} s.')
        stored = config()['pin']
        if stored and check_password(pin or '', stored):
            _pin_failures['count'] = 0
            return
        _pin_failures['count'] += 1
        if _pin_failures['count'] >= MAX_PIN_FAILURES:
            _pin_failures.update(count=0, locked_until=time.monotonic() + PIN_LOCK_SECONDS)
        audit('operator', 'wrong PIN', ok=False)
    raise AgentError('Wrong PIN.')


# Agent token: only its hash is stored
def new_token():
    token = 'artof_' + secrets.token_urlsafe(32)
    save_config(token_sha256=hashlib.sha256(token.encode()).hexdigest())
    return token


def token_valid(token):
    stored = config()['token_sha256']
    return bool(stored) and hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), stored)


# Proposals, oldest first
def proposals():
    return _read('proposals.json', [])


def save_proposals(items):
    _write('proposals.json', items)


# Audit log, one JSON object per line
def audit(source, action, ok=True, **details):
    with lock:
        os.makedirs(folder(), mode=0o700, exist_ok=True)
        log = folder('audit.jsonl')
        if os.path.exists(log) and os.path.getsize(log) > MAX_AUDIT_BYTES:
            os.replace(log, folder('audit.1.jsonl'))
        with open(log, 'a') as f:
            f.write(json.dumps({'time': now(), 'source': source, 'action': action, 'ok': ok, **details}) + '\n')


def audit_tail(count=50):
    """The latest entries, newest first."""
    try:
        with open(folder('audit.jsonl')) as f:
            lines = f.readlines()[-count:]
    except FileNotFoundError:
        return []
    entries = []
    for line in reversed(lines):
        try:
            entries.append(json.loads(line))
        except ValueError:
            pass  # half a line after a power cut
    return entries
