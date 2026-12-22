from __future__ import annotations

import datetime
import json
import os
import sys

_VALID_DECISIONS = {"approved", "denied", "escalated", "expired", "completed", "failed"}


class AuditLogger:
    def __init__(self, path: str) -> None:
        self._path = path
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
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "agent": agent,
            "credential_requested": credential_requested,
            "policy_matched": policy_matched,
            "decision": decision,
            "mode": mode,
            "token_expiry": token_expiry,
        }
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")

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
