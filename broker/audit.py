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

_VALID_DECISIONS = {"approved", "denied", "escalated", "expired", "completed", "failed", "uncertain"}
MAX_BYTES = 10 * 1024 * 1024
KEEP = 10  # older files, audit.log.1 being the newest
_TAIL_BYTES = 65536
_LISTED = 20  # problems described one by one
KEY_NAME = "__agentgate:audit-key"  # in the vault, so a program that can only edit files cannot seal a record


def utc_text(value: datetime.datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _read_end(path: str) -> bytes:
    """The last line of a file, with its line break if it has one. Empty when the file cannot be read."""
    try:
        with open(path, "rb") as stream:
            size, want = stream.seek(0, os.SEEK_END), _TAIL_BYTES
            while True:
                stream.seek(max(0, size - want))
                data = stream.read()
                start = data.rfind(b"\n", 0, -1) + 1
                if start or want >= size:
                    return data[start:]
                want *= 4  # a long line
    except (FileNotFoundError, PermissionError):
        return b""


def _claimed(line: bytes) -> int | None:
    """The number that a changed record gives itself. One that was cut short gives none."""
    try:
        number = json.loads(line)["number"]
        return number if type(number) is int else None
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def _entry(line: bytes) -> dict | None:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return row if isinstance(row, dict) and isinstance(row.get("timestamp"), str) else None


def _missing(first: int, end: int, changed: set) -> str | None:
    """Which records up to ``end`` are gone, in words. A changed one is still there and was reported already."""
    gone, start = [], first
    for number in [*sorted(n for n in changed if n is not None and first <= n <= end), end + 1]:
        if number > start:
            gone.append((start, number - 1))
        start = number + 1
    if not gone:
        return None
    words = ", ".join(str(a) if a == b else f"{a} to {b}" for a, b in gone)
    return f"record {words} is missing" if words.isdigit() else f"records {words} are missing"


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
        logger._begin()
        store.store(KEY_NAME, base64.b64encode(key).decode("ascii"))
    except OSError:
        print("[AgentGate] warning: could not set up the seal on the audit log. Records are kept without it, and "
              "AgentGate will try again the next time it starts.", file=sys.stderr)
        return AuditLogger(path)
    return logger


class AuditLogger:
    """Appends one JSON object per line.

    With a key, each record also gets the next number and a seal over all of it, and ``<path>.end`` holds the
    last number and where each file starts, sealed too. An edited record then no longer fits its seal, and a
    removed one leaves a gap.
    """

    def __init__(self, path: str, key: bytes | None = None) -> None:
        self._path = path
        self._key = key
        self._end: dict | None = None  # as this process last saved it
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
            if self._key is None:
                self._rotate()
                self._append(json.dumps(entry) + "\n", None)
                return
            end = self._rotate(self._place())
            entry["number"] = end["number"] + 1
            entry["seal"] = self._seal("record", json.dumps(entry))
            self._append(json.dumps(entry) + "\n", {**end, "number": entry["number"]})

    def _append(self, line: str, end: dict | None) -> None:
        there = _read_end(self._path)
        cut_short = there and not there.endswith(b"\n")  # keep this record apart from it
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            size = os.fstat(fd).st_size
            data = (("\n" if cut_short else "") + line).encode("utf-8")
            try:
                while data:
                    data = data[os.write(fd, data):]
                if end is not None:
                    self._save_end(end)
            except OSError:
                os.ftruncate(fd, size)  # the caller is told that nothing was recorded
                raise
        finally:
            os.close(fd)
        self._end = end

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

    def _save_end(self, end: dict) -> None:
        temporary = self._path + ".end.new"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(json.dumps({**end, "seal": self._seal("end", json.dumps(end))}) + "\n")
        os.replace(temporary, self._path + ".end")

    def _saved_end(self) -> dict | None:
        """What the end file says, or None if it is missing or was changed.

        ``number`` is the last number. ``starts`` has the first number of each kept file, oldest first, or None for
        one that is not known. ``before`` counts the records there were before the first seal, None if not known.
        ``moving`` is there only while a full file is being moved aside.
        """
        try:
            with open(self._path + ".end", "rb") as stream:
                end = json.loads(stream.read(4096))
            seal = end.pop("seal")
            return end if hmac.compare_digest(seal, self._seal("end", json.dumps(end))) else None
        except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def _known_end(self, saved: dict | None) -> dict | None:
        """The end file, unless memory knows better because the file was lost or an older copy was put back."""
        end = max((end for end in (saved, self._end) if end is not None), key=lambda end: end["number"], default=None)
        return end and self._settled(end)

    def _place(self) -> dict:
        """The end that the next record follows."""
        saved = self._saved_end()
        end = self._known_end(saved)
        if end is None:
            # Number 0 will mark this place, so that check() can say ever after that the end was lost.
            return {"number": -1, "starts": [None], "before": None}
        # A record is written before the end is, so a crash between the two leaves one more.
        if self._number(_read_end(self._path).removesuffix(b"\n")) == end["number"] + 1:
            end = {**end, "number": end["number"] + 1}
        if saved is not None and end != saved:
            self._save_end(end)  # what a crash left open is settled once, before another one can add to it
        return end

    def _begin(self) -> None:
        """Start numbering, after counting the records that are there already."""
        with self._exclusive():
            before = 0
            for number in range(KEEP, -1, -1):
                try:
                    with open(self._older(number) if number else self._path, "rb") as stream:
                        before += sum(1 for line in stream if line.strip())
                except FileNotFoundError:
                    pass
            self._save_end({"number": 0, "starts": [1], "before": before})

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
                saved = self._saved_end()
                end = self._known_end(saved)
                for number in range(KEEP, -1, -1):
                    path = self._older(number) if number else self._path
                    try:
                        stream = open(path, "rb")
                    except FileNotFoundError:
                        continue
                    streams.append((os.path.basename(path), stream, os.fstat(stream.fileno()).st_size))
            self._look_through(streams, saved, end, result)
        finally:
            for _, stream, _ in streams:
                stream.close()
        result["more_problems"] = max(0, len(problems) - _LISTED)
        del problems[_LISTED:]
        return result

    def _look_through(self, streams: list, saved: dict | None, end: dict | None, result: dict) -> None:
        problems, last = result["problems"], None
        first = end["starts"][0] if end else None  # later than 1 once the oldest files were deleted
        changed = set()  # the numbers that changed records gave themselves since the last good one
        for name, stream, size in streams:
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
                        changed.add(_claimed(line))
                    elif last is None and line.strip():
                        result["unsealed"] += 1  # from before there were seals, if there were this many
                    elif line.strip():
                        problems.append(f"{where}: this was not written by this AgentGate, or was cut short. "
                                        "An older version leaves records like this.")
                    continue
                result["checked"] += 1
                if last is None:
                    result["since"] = json.loads(line)["timestamp"]
                    gone = first is not None and _missing(first, number - 1, changed)
                else:
                    gone = _missing(last + 1, number - 1, changed)
                if gone:
                    problems.append(f"{where}: {gone} before this one.")
                if last is not None and 0 < number <= last:
                    problems.append(f"{where}: record {number} is here again, or out of order.")
                    continue
                if number == 0:
                    problems.append(f"{where}: the numbers start again here, because the file that says where the log "
                                    "ends was missing or changed. Records from before this may be missing too. "
                                    "Moving or deleting the log does this as well.")
                last, changed = number, set()
        last = last or 0
        before = end["before"] if first == 1 else 0  # they went with the file that held record 1
        if first is not None and result["unsealed"] > before:
            added = result["unsealed"] - before
            problems.append(f"{added} of the older records without a seal {'was' if added == 1 else 'were'} "
                            "added after AgentGate began to seal them, or cut short.")
        if saved is None:
            problems.append("The file that says where the log ends is missing or was changed"
                            + (", so the newest records may be missing." if end is None else
                               ". AgentGate still knew, and puts it right with the next record."))
        elif saved["number"] < end["number"] or last > end["number"] + 1:
            problems.append("The file that says where the log ends is an older copy.")
        gone = end and _missing(last + 1, end["number"], changed)
        if gone:
            problems.append(f"At the end of the log, {gone}.")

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

    def _first_gap(self) -> int:
        """The first number that no older file has, or KEEP when moving files on would replace the oldest."""
        return next((n for n in range(1, KEEP) if not os.path.exists(self._older(n))), KEEP)

    def _settled(self, end: dict) -> dict:
        """The end after a crash while files were being moved: the files show how far that got."""
        if "moving" not in end:
            return end
        try:
            moved = os.path.getsize(self._path) < MAX_BYTES  # only a full file is moved, and a new one is not full
        except FileNotFoundError:
            moved = True
        starts = end["starts"]
        if moved:
            starts = starts[-(KEEP + 1):]
        else:
            starts = starts[:-1]
            if self._first_gap() < KEEP:
                starts = starts[-KEEP:]  # the oldest file was replaced already
        return {**{key: value for key, value in end.items() if key != "moving"}, "starts": starts}

    def _rotate(self, end: dict | None = None) -> dict | None:
        """Move a full log aside. If that fails, keep appending: a long log beats a lost record.

        Gives back the end with the first number of each file as they now are.
        """
        try:
            if os.path.getsize(self._path) < MAX_BYTES:
                return end
            moved = end
            if end is not None:
                moved = {**end, "starts": [*end["starts"], end["number"] + 1]}
                self._save_end({**moved, "moving": True})
            # Shift only as far as the first gap, so a rotation that failed halfway does not discard a file.
            for number in range(self._first_gap(), 1, -1):
                os.replace(self._older(number - 1), self._older(number))
                if number == KEEP and end is not None:
                    end = {**end, "starts": end["starts"][-KEEP:]}  # the oldest file is gone, whatever happens next
            os.replace(self._path, self._older(1))
            return moved and {**moved, "starts": moved["starts"][-(KEEP + 1):]}
        except OSError:
            return end

    def recent(self, limit: int) -> list[dict]:
        """The newest entries, newest first. Reads only the end of the log."""
        rows: list[dict] = []
        with self._lock:
            for path in (self._path, self._older(1)):
                rows += _tail(path, limit - len(rows))
                if len(rows) >= limit:
                    break
        return rows

    def since(self, when: datetime.datetime) -> list[dict]:
        """Every readable entry from then on, oldest first. Reads whole files, so not for a page that asks often."""
        first, streams, found = utc_text(when.astimezone(datetime.timezone.utc)), [], []
        try:
            with self._lock:  # only until the files are open: a new record must not wait for the reading
                for path in (self._path, *map(self._older, range(1, KEEP + 1))):
                    try:
                        streams.append(open(path, "rb"))
                    except FileNotFoundError:
                        break
            for number, stream in enumerate(streams):
                rows = [row for row in map(_entry, stream) if row is not None and row["timestamp"] >= first]
                found.append(rows)
                if number and not rows:  # always one more than the newest: a clock that was set back leaves times out of order
                    break
        finally:
            for stream in streams:
                stream.close()
        return [row for rows in reversed(found) for row in rows]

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
