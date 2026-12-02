"""Keep OAuth callback URLs, codes, state and token responses out of logs during sign-in."""
from __future__ import annotations

import contextlib
import logging
import threading

# These libraries log the loopback callback request line (which carries the
# authorization code and state) and token responses at INFO or DEBUG.
OAUTH_LOGGERS = ('google_auth_oauthlib', 'requests_oauthlib', 'oauthlib', 'urllib3', 'google.auth')

_lock = threading.Lock()
_depth = 0
_saved: dict[str, int] = {}


@contextlib.contextmanager
def quiet_oauth_logs():
    global _depth
    with _lock:
        if _depth == 0:
            for name in OAUTH_LOGGERS:
                logger = logging.getLogger(name)
                _saved[name] = logger.level
                logger.setLevel(logging.WARNING)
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
