"""The saved iMessage pairing, and the reason codes that go with it."""
from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path

SETTINGS_FILE = 'imessage.json'
SETTINGS_LIMIT = 4096

ERR_UNAVAILABLE = 'unavailable'
ERR_NOT_PAIRED = 'not_paired'
ERR_MODEL = 'model_unavailable'
ERR_EXPIRED = 'pairing_expired'
ERR_UNREADABLE = 'settings_unreadable'
ERR_SAVE = 'settings_not_saved'
ERR_LOOP = 'loop_failed'
ERR_REVOKED = 'agent_revoked'
ERR_STALE = 'messages_database_changed'
ERR_LEDGER = 'ledger_unavailable'
ERR_STYLE_RESET = 'style_not_reset'
ERR_ACCESS = 'access_denied'
# Bridge failures that say what to fix. Any other failure is reported as ERR_LOOP.
CONNECT_CODES = frozenset({ERR_ACCESS, 'unsafe_helper', 'startup_failed', 'chat_mismatch', 'database_unavailable',
                           'timeout'})
RESTART_CODES = frozenset({'send_uncertain', 'send_blocked'})
HALT_CODES = frozenset({ERR_STALE, ERR_REVOKED})


def _valid_settings(value) -> bool:
    if not isinstance(value, dict) or not {'enabled', 'paired'} <= set(value) <= {
            'enabled', 'paired', 'halted', 'approvals', 'summaries'}:
        return False
    if type(value['enabled']) is not bool:
        return False
    paired = value['paired']
    if paired is None:
        return value['enabled'] is False
    return (isinstance(paired, dict) and set(paired) == {'chat_id', 'agent_id'}
            and type(paired['chat_id']) is int and paired['chat_id'] > 0
            and isinstance(paired['agent_id'], str) and paired['agent_id'] != '')


def read_settings(path: Path):
    """Return (settings, error). A missing file means unpaired; anything unsafe fails closed."""
    empty = {'enabled': False, 'paired': None, 'halted': None, 'approvals': False, 'summaries': False}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0))
    except FileNotFoundError:
        return empty, None
    except OSError:
        return empty, ERR_UNREADABLE
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
            return empty, ERR_UNREADABLE
        raw = os.read(fd, SETTINGS_LIMIT + 1)
    except OSError:
        return empty, ERR_UNREADABLE
    finally:
        os.close(fd)
    if len(raw) > SETTINGS_LIMIT:
        return empty, ERR_UNREADABLE
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return empty, ERR_UNREADABLE
    if not _valid_settings(value):
        return empty, ERR_UNREADABLE
    halted = value.get('halted')
    value['halted'] = halted if isinstance(halted, str) and halted in HALT_CODES else None
    value['approvals'] = value.get('approvals') is True
    value['summaries'] = value.get('summaries') is True
    return value, None


def write_settings(config_dir: Path, path: Path, settings) -> None:
    # Left out while off, so that an older AgentGate can still read the file.
    settings = {key: value for key, value in settings.items() if key != 'summaries' or value}
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=config_dir, prefix='.imessage-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(json.dumps(settings, sort_keys=True).encode())
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
