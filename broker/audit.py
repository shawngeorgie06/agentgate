from __future__ import annotations

import base64
import datetime
import fcntl
import hashlib
import hmac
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
_LISTED = 20  # problems described one by one
KEY_NAME = "__agentgate:audit-key"  # in the vault, so a program that can only edit files cannot seal a record


def utc_text(value: datetime.datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _last_line(path: str) -> bytes:
    try:
        with open(path, "rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - _TAIL_BYTES))
            return stream.read().removesuffix(b"\n").rpartition(b"\n")[2]
    except FileNotFoundError:
        return b""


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


def open_log(path: str, store) -> AuditLogger:
    """The log, sealed with a key kept in the vault. Only the holder of the vault lock may call this."""
    if KEY_NAME in store.list_names():
        return AuditLogger(path, base64.b64decode(store.retrieve(KEY_NAME)))
    key = os.urandom(32)
    logger = AuditLogger(path, key)
    try:
        # The end first: once the vault holds the key, a missing end means that someone removed it.
        logger._save_end(0)
        store.store(KEY_NAME, base64.b64encode(key).decode("ascii"))
    except OSError:
        print("[AgentGate] warning: could not set up the seal on the audit log. Records are kept without it, and "
              "AgentGate will try again the next time it starts.", file=sys.stderr)
        return AuditLogger(path)
    return logger


class AuditLogger:
    """Appends one JSON object per line.

    With a key, each record also gets the next number and a seal over all of it, and ``<path>.end`` holds the
    last number, sealed too. An edited record then no longer fits its seal, and a removed one leaves a gap.
    """

    def __init__(self, path: str, key: bytes | None = None) -> None:
        self._path = path
        self._key = key
        self._last: int | None = None  # the last number this process wrote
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
            number = None
            if self._key is not None:
                last = self._place()
                # Number 0 marks a place where the end was lost, so that check() can say so ever after.
                number = 0 if last is None else last + 1
                entry["number"] = number
                entry["seal"] = self._seal("record", json.dumps(entry))
            self._rotate()
            self._append(json.dumps(entry) + "\n", number)

    def _append(self, line: str, number: int | None) -> None:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                line = "\n" + line  # what is there was cut short; keep this record apart from it
            data = line.encode("utf-8")
            try:
                while data:
                    data = data[os.write(fd, data):]
                if number is not None:
                    self._save_end(number)
            except OSError:
                os.ftruncate(fd, size)  # the caller is told that nothing was recorded
                raise
        finally:
            os.close(fd)
        self._last = number

    # --- seals -----------------------------------------------------------
    def _seal(self, kind: str, text: str) -> str:
        return hmac.new(self._key, f"{kind}\n{text}".encode("utf-8"), hashlib.sha256).hexdigest()

    def _number(self, line: bytes) -> int | None:
        """The number of a record that is exactly as it was written, or None."""
        try:
            row = json.loads(line)
            # Compared as text, so that nothing can be added that reading would hide, such as a name given twice.
            if json.dumps(row).encode("ascii") != line:
                return None
            seal, number = row.pop("seal"), row["number"]
            return number if hmac.compare_digest(seal, self._seal("record", json.dumps(row))) else None
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return None

    def _save_end(self, number: int) -> None:
        temporary = self._path + ".end.new"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(json.dumps({"number": number, "seal": self._seal("end", str(number))}) + "\n")
        os.replace(temporary, self._path + ".end")

    def _saved_end(self) -> int | None:
        """The last number, from the file or from memory. None if the file is missing or was changed."""
        try:
            with open(self._path + ".end", "rb") as stream:
                row = json.loads(stream.read(1024))
            number = row["number"]
            if type(number) is not int or not hmac.compare_digest(row["seal"], self._seal("end", str(number))):
                number = None
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            number = None
        # Memory wins over an older copy of the file that was put back.
        return max((n for n in (number, self._last) if n is not None), default=None)

    def _place(self) -> int | None:
        """The number that the next record follows."""
        end = self._saved_end()
        if end is None:
            return None
        # A record is written before the end is, so a crash between the two leaves one more.
        return end + 1 if self._number(_last_line(self._path)) == end + 1 else end

    def check(self) -> dict:
        """Look through every kept record for ones that were changed, added or removed."""
        problems: list[str] = []
        result = {"available": self._key is not None, "checked": 0, "unsealed": 0, "since": None,
                  "problems": problems, "more_problems": 0}
        if self._key is None:
            return result
        streams = []
        try:
            with self._exclusive():  # only to open them: a file keeps its place here when it is moved aside
                end = self._saved_end()
                for number in range(KEEP, -1, -1):
                    path = self._older(number) if number else self._path
                    try:
                        stream = open(path, "rb")
                    except FileNotFoundError:
                        continue
                    streams.append((number, os.path.basename(path), stream, os.fstat(stream.fileno()).st_size))
            self._look_through(streams, end, result)
        finally:
            for _, _, stream, _ in streams:
                stream.close()
        result["more_problems"] = max(0, len(problems) - _LISTED)
        del problems[_LISTED:]
        return result

    def _look_through(self, streams: list, end: int | None, result: dict) -> None:
        problems, last = result["problems"], None
        changed = 0  # since the last good record: each of these explains one number that is not there
        for _, name, stream, size in streams:
            for position, line in enumerate(stream, 1):
                size -= len(line)
                if size < 0:
                    break  # written after the check began
                line = line.removesuffix(b"\n")
                where = f"{name}, line {position}"
                number = self._number(line)
                if number is None:
                    if b'"seal"' in line:
                        problems.append(f"{where}: this record was changed.")
                        changed += 1
                    elif last is None:
                        result["unsealed"] += 1  # from before there were seals, unless what follows says otherwise
                    elif line:
                        problems.append(f"{where}: this was not written by this AgentGate, or was cut short. "
                                        "An older version leaves records like this.")
                    continue
                result["checked"] += 1
                if last is None:
                    result["since"] = json.loads(line)["timestamp"]
                    # The first records are gone for good reason only once there are as many files as are kept.
                    if number > 1 + changed and (result["unsealed"] or streams[0][0] != KEEP):
                        problems.append(f"{where}: this is record {number}, and the ones before it are missing.")
                elif number > last + 1 + changed:
                    gone = f"record {last + 1} is" if number == last + 2 else f"records {last + 1} to {number - 1} are"
                    problems.append(f"{where}: {gone} missing before this one.")
                elif 0 < number <= last:
                    problems.append(f"{where}: record {number} is here again, or out of order.")
                    continue
                if number == 0:
                    problems.append(f"{where}: the numbers start again here, because the file that says where the log "
                                    "ends was missing or changed. Records from before this may be missing too. "
                                    "Moving or deleting the log does this as well.")
                last, changed = number, 0
        last = last or 0
        if end is None:
            problems.append("The file that says where the log ends is missing or was changed, "
                            "so the newest records may be missing.")
        elif last + changed < end:
            problems.append(f"The newest records are missing. The log should end with record {end}, "
                            + (f"but ends with record {last}." if last else "but none is left."))
        elif last > end + 1:
            problems.append("The file that says where the log ends is an older copy.")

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
