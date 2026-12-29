"""Remembers when a service refused the saved sign-in, so the app never shows a connection that does not work."""
from __future__ import annotations

import functools

# How each integration words a sign-in that is missing or no longer accepted.
_REFUSALS = ('authorization needs renewal', 'is not connected')


class SignInState:
    """For an integration with ``_lock`` and ``_connection_generation``, which advances when the sign-in changes."""

    _refused_generation: int | None = None

    @property
    def refused(self) -> bool:
        return self._refused_generation == self._connection_generation


def remembers_refusal(call):
    @functools.wraps(call)
    def wrapper(self, *args, **kwargs):
        with self._lock:  # the sign-in cannot change between the call and the note about it
            try:
                result = call(self, *args, **kwargs)
            except Exception as exc:
                if any(text in str(exc) for text in _REFUSALS):
                    self._refused_generation = self._connection_generation
                raise
            self._refused_generation = None
            return result
    return wrapper
