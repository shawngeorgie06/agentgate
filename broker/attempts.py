"""Encrypted, persistent record of write attempts that must never be repeated automatically."""
from __future__ import annotations

import json
import threading


class AttemptLedger:
    """A set of attempt keys. A key counts as attempted only once it is safely stored."""

    def __init__(self, store, name: str):
        self._store = store
        self._name = name
        self._lock = threading.RLock()
        try:
            saved = json.loads(store.retrieve(name))
        except KeyError:
            saved = []
        except (ValueError, TypeError):
            saved = None
        # The entry is authenticated, so this means a broker bug or version mismatch.
        # Starting empty would allow a duplicate send, so refuse instead.
        if not isinstance(saved, list) or not all(isinstance(key, str) for key in saved):
            raise ValueError(f'The saved attempt record {name} is not readable by this version of AgentGate.')
        self._keys: set[str] = set(saved)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._keys

    def __iter__(self):
        with self._lock:
            return iter(sorted(self._keys))

    def __len__(self) -> int:
        with self._lock:
            return len(self._keys)

    def _replace(self, keys: set[str]) -> None:
        # Persist first: a failed write must not block a retry of work that never started.
        self._store.store(self._name, json.dumps(sorted(keys)))
        self._keys = keys

    def add(self, key: str) -> bool:
        """Record an attempt. False when it was already recorded."""
        with self._lock:
            if key in self._keys:
                return False
            self._replace(self._keys | {key})
            return True

    def discard(self, key: str) -> None:
        """Forget an attempt that is known not to have been dispatched."""
        with self._lock:
            if key in self._keys:
                self._replace(self._keys - {key})
