from __future__ import annotations

import datetime
import fcntl
import json
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

_VALID_DECISIONS = {"approved", "denied", "escalated", "expired", "completed", "failed"}
MAX_BYTES = 10 * 1024 * 1024
KEEP = 10  # older files, audit.log.1 being the newest
_TAIL_BYTES = 65536


def utc_text(value: datetime.datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _tail(path: str, limit: int) -> list[dict]:
    try:
        with Path(path).open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - _TAIL_BYTES))
            lines = stream.read().splitlines()
    except FileNotFoundError:
        return []
    if size > _TAIL_BYTES:
        lines = lines[1:]  # probably cut in half
    rows = []
    for line in reversed(lines[-limit:]):
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


class AuditLogger:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def log(
        self,
        *,
        agent: str,
        credential_requested: str,
        policy_matched: str,
        decision: str,
        mode: str,
        token_expiry: str | None,
    ) -> None:
        if decision not in _VALID_DECISIONS:
            raise ValueError(f"decision must be one of {_VALID_DECISIONS}, got {decision!r}")
        entry = {
            "timestamp": utc_text(datetime.datetime.now(datetime.timezone.utc)),
            "agent": agent,
            "credential_requested": credential_requested,
            "policy_matched": policy_matched,
            "decision": decision,
            "mode": mode,
            "token_expiry": token_expiry,
        }
        with self._exclusive():
            self._rotate()
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")

    @contextmanager
    def _exclusive(self):
        """Hold off other threads, and other brokers sharing this log, so that rotation cannot lose a file."""
        with self._lock:
            fd = os.open(self._path + ".lock", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def _older(self, number: int) -> str:
        return f"{self._path}.{number}"

    def _rotate(self) -> None:
        """Move a full log aside. If that fails, keep appending: a long log beats a lost record."""
        try:
            if os.path.getsize(self._path) < MAX_BYTES:
                return
            # Shift only as far as the first gap, so a rotation that failed halfway does not discard a file.
            last = next((n for n in range(1, KEEP) if not os.path.exists(self._older(n))), KEEP)
            for number in range(last, 1, -1):
                os.replace(self._older(number - 1), self._older(number))
            os.replace(self._path, self._older(1))
        except OSError:
            pass

    def recent(self, limit: int) -> list[dict]:
        """The newest entries, newest first. Reads only the end of the log."""
        rows: list[dict] = []
        with self._lock:
            for path in (self._path, self._older(1)):
                rows += _tail(path, limit - len(rows))
                if len(rows) >= limit:
                    break
        return rows

    def log_applied(self, **entry) -> None:
        """Record an operator change that has already taken effect.

        Failing here would tell the operator that the change did not happen, so the
        record goes to the broker's own output when the log cannot be written.
        Agent requests use ``log``, which must succeed before access is given.
        """
        try:
            self.log(**entry)
        except OSError:
            print(f"[AgentGate] could not write the audit log; unrecorded entry: {json.dumps(entry)}", file=sys.stderr)
