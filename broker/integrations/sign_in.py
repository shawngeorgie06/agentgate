"""Remembers when a service refused the saved sign-in, so the app never shows a connection that does not work."""
from __future__ import annotations

import functools


def saved_as(name: str, account: str) -> str:
    """Where an account's sign-in is kept. The main account, '', keeps the name it always had."""
    return f'{name}:{account}' if account else name


class SignInState:
    """For an integration with a ``_lock``. Installing a new sign-in sets ``refused`` back to False."""

    refused = False


def remembers_refusal(call):
    @functools.wraps(call)
    def wrapper(self, *args, **kwargs):
        with self._lock:  # the sign-in cannot change between the call and the note about it
            try:
                result = call(self, *args, **kwargs)
            except Exception as exc:
                # Every integration words a refused sign-in this way. Other failures say nothing about it.
                if 'authorization needs renewal' in str(exc):
                    self.refused = True
                raise
            self.refused = False
            return result
    return wrapper
