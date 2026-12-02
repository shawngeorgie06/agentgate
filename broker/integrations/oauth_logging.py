"""Keep OAuth callback URLs, codes, state and token responses out of logs during sign-in."""
from __future__ import annotations

import contextlib
import logging
import threading

# These libraries log the loopback callback request line (which carries the
# authorization code and state) and token traffic at INFO or DEBUG.
OAUTH_LOGGERS = ('google_auth_oauthlib', 'requests_oauthlib', 'oauthlib', 'urllib3', 'google.auth')

_lock = threading.Lock()
_depth = 0
_saved: dict[str, int] = {}
_filtered: list[logging.Handler] = []


class _DropOAuthRecords(logging.Filter):
    """Also drop records at the handler, in case a logger's level is lowered mid-sign-in."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return True
        return not any(record.name == prefix or record.name.startswith(prefix + '.') for prefix in OAUTH_LOGGERS)


_FILTER = _DropOAuthRecords()


def _handlers() -> list[logging.Handler]:
    handlers = list(logging.root.handlers)
    for logger in list(logging.root.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger):
            handlers.extend(logger.handlers)
    return list(dict.fromkeys(handlers))


def _targets() -> list[str]:
    # A descendant with its own explicit level would not inherit the parent's,
    # so every existing logger under each prefix is raised directly.
    names = set(OAUTH_LOGGERS)
    for name in list(logging.root.manager.loggerDict):
        if any(name.startswith(prefix + '.') for prefix in OAUTH_LOGGERS):
            names.add(name)
    return sorted(names)


@contextlib.contextmanager
def quiet_oauth_logs():
    global _depth
    with _lock:
        if _depth == 0:
            for name in _targets():
                logger = logging.getLogger(name)
                _saved[name] = logger.level
                logger.setLevel(logging.WARNING)
            for handler in _handlers():
                handler.addFilter(_FILTER)
                _filtered.append(handler)
        _depth += 1
    try:
        yield
    finally:
        with _lock:
            _depth -= 1
            if _depth == 0:
                for name, level in _saved.items():
                    logging.getLogger(name).setLevel(level)
                _saved.clear()
                for handler in _filtered:
                    handler.removeFilter(_FILTER)
                _filtered.clear()
