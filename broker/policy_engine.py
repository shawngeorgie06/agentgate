from __future__ import annotations

import datetime
import difflib
import os
import tempfile
from dataclasses import dataclass

import yaml

_REQUIRED_FIELDS = ("name", "agent", "credential", "auto_approve")
# "access" is a note for the reader, and "managed_by" marks rules saved by the app.
_KNOWN_FIELDS = {*_REQUIRED_FIELDS, "escalate", "time_window", "access", "managed_by"}


class PolicyError(Exception):
    """Raised when the policy file is malformed or fails schema validation."""


@dataclass(frozen=True)
class Decision:
    policy_name: str
    auto_approve: bool
    escalate: bool


def _parse_hhmm(value: str) -> datetime.time:
    hh, mm = value.split(":")
    return datetime.time(int(hh), int(mm))


def _in_window(now: datetime.time, start: datetime.time, end: datetime.time) -> bool:
    if start <= end:
        return start <= now <= end
    # Window wraps past midnight (e.g. 22:00–06:00).
    return now >= start or now <= end


def _covers(outer: str, inner: str) -> bool:
    return outer in ("*", inner)


def _is_deny(pol: dict) -> bool:
    approve = pol.get("auto_approve", False)
    return not approve and not pol.get("escalate", not approve)


def _times(pol: dict) -> set[int]:
    """When a rule applies, exactly as evaluation sees it.

    Even slots are the instant a minute starts and odd slots the rest of that minute,
    because a window includes its end time but nothing after it.
    """
    window = pol.get("time_window")
    if window is None:
        return set(range(2 * 24 * 60))
    start, end = (2 * (at.hour * 60 + at.minute) for at in (_parse_hhmm(window["start"]), _parse_hhmm(window["end"])))
    if start <= end:
        return set(range(start, end + 1))
    return set(range(start, 2 * 24 * 60)) | set(range(end + 1))


def _covers_scope(pol: dict, agent: str, credential: str) -> bool:
    return _covers(pol["agent"], agent) and _covers(pol["credential"], credential)


def place_policy(policies: list[dict], new: dict) -> tuple[int, str | None]:
    """Where a valid proposed rule goes, and the deny that leaves it no effect, if any.

    A proposed rule goes first, except that it always goes behind every deny for something,
    and at some time, the proposal also covers. That includes a deny an earlier rule hides today:
    if the owner removes that rule, the deny must win, not the proposal.
    """
    if _is_deny(new):
        return 0, None
    wanted = _times(new)
    index = 0
    for i, pol in enumerate(policies):
        overlaps = all(_covers(pol[field], new[field]) or _covers(new[field], pol[field])
                       for field in ("agent", "credential"))
        if _is_deny(pol) and overlaps and _times(pol) & wanted:
            index = i + 1
    # Rules ahead of the proposal may leave it nothing to decide.
    for pol in policies[:index]:
        if _covers_scope(pol, new["agent"], new["credential"]):
            wanted -= _times(pol)
    return (index, None) if wanted else (0, policies[index - 1]["name"])


def load_policies(path: str) -> tuple[bytes, dict]:
    """The policy file's bytes and the valid document they hold, from one read."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise PolicyError(f"could not read policy file: {exc}") from None
    doc, errors = PolicyEngine.parse(raw)
    if errors:
        raise PolicyError("; ".join(errors))
    return raw, doc


def replace_policies(path: str, expected: bytes, doc: dict) -> "PolicyEngine | None":
    """Save doc atomically and return its engine, or None if the file no longer holds the expected bytes.

    Every broker write goes through here on the single event loop, so two cannot interleave.
    The last read is just before the replace, to keep an owner's edit made meanwhile.
    """
    fd, temporary = tempfile.mkstemp(prefix=".agentgate-policies-", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            yaml.safe_dump(doc, stream, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
        engine = PolicyEngine.from_file(temporary)
        with open(path, "rb") as fh:
            if fh.read() != expected:
                return None
        os.replace(temporary, path)
        return engine
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class PolicyEngine:
    def __init__(self, policies: list[dict]) -> None:
        self._policies = policies

    @classmethod
    def from_file(cls, path: str) -> "PolicyEngine":
        return cls(load_policies(path)[1]["policies"])

    @staticmethod
    def parse(raw: bytes) -> tuple[object, list[str]]:
        try:
            doc = yaml.safe_load(raw)
        except (yaml.YAMLError, ValueError) as exc:
            return None, [f"could not parse policy file: {exc}"]
        if not isinstance(doc, dict) or "policies" not in doc:
            return doc, ["policy file must have a top-level 'policies' list"]
        if not isinstance(doc["policies"], list):
            return doc, ["'policies' must be a list"]
        return doc, PolicyEngine.validate(doc["policies"])

    @staticmethod
    def validate_file(path: str) -> list[str]:
        try:
            with open(path, "rb") as fh:
                return PolicyEngine.parse(fh.read())[1]
        except OSError as exc:
            return [f"could not parse policy file: {exc}"]

    @staticmethod
    def validate(policies: list) -> list[str]:
        errors: list[str] = []
        for i, pol in enumerate(policies):
            if not isinstance(pol, dict):
                errors.append(f"policy #{i} is not a mapping")
                continue
            for field in _REQUIRED_FIELDS:
                if field not in pol:
                    errors.append(f"policy '{pol.get('name', i)}' missing required field '{field}'")
            # YAML quoting mistakes must not change access: bool("false") is True.
            for field in ("name", "agent", "credential"):
                if field in pol and (not isinstance(pol[field], str) or not pol[field]):
                    errors.append(f"policy '{pol.get('name', i)}' field '{field}' must be non-empty text")
            for field in ("auto_approve", "escalate"):
                if field in pol and not isinstance(pol[field], bool):
                    errors.append(f"policy '{pol.get('name', i)}' field '{field}' must be true or false, without quotes")
            tw = pol.get("time_window")
            if tw is not None:
                if not isinstance(tw, dict) or "start" not in tw or "end" not in tw:
                    errors.append(f"policy '{pol.get('name', i)}' has malformed time_window")
                else:
                    try:
                        _parse_hhmm(tw["start"])
                        _parse_hhmm(tw["end"])
                    except (ValueError, AttributeError, TypeError):
                        errors.append(f"policy '{pol.get('name', i)}' time_window must use HH:MM")
        return errors

    @staticmethod
    def unknown_settings(policies: list[dict]) -> list[str]:
        """Settings that have no effect. A misspelled time_window leaves its rule open all day."""
        warnings = []
        for index, pol in enumerate(policies):
            window = pol.get("time_window")
            ignored = [str(key) for key in pol if key not in _KNOWN_FIELDS]
            if isinstance(window, dict):
                ignored += [f"time_window.{key}" for key in window if key not in ("start", "end")]
            for key in ignored:
                meant = difflib.get_close_matches(key, _KNOWN_FIELDS, 1)
                warnings.append(f"policy {ascii(pol.get('name', index))} has an unknown setting {ascii(key[:64])}, which is ignored"
                                + (f"; did you mean '{meant[0]}'?" if meant else ""))
        return warnings

    def warnings(self) -> list[str]:
        return self.unknown_settings(self._policies)

    def list_policies(self) -> list[dict]:
        return list(self._policies)

    def evaluate(
        self, agent: str, credential: str, now: datetime.time | None = None
    ) -> Decision:
        if now is None:
            now = datetime.datetime.now().time()

        for pol in self._policies:
            if not self._matches(pol, agent, credential, now):
                continue
            return Decision(
                policy_name=pol["name"],
                auto_approve=bool(pol.get("auto_approve", False)),
                escalate=bool(pol.get("escalate", not pol.get("auto_approve", False))),
            )

        # No policy matched: deny + escalate (defensive default).
        return Decision(policy_name="implicit-deny", auto_approve=False, escalate=True)

    @staticmethod
    def _matches(pol: dict, agent: str, credential: str, now: datetime.time) -> bool:
        if pol["agent"] not in ("*", agent):
            return False
        if pol["credential"] not in ("*", credential):
            return False
        tw = pol.get("time_window")
        if tw is not None:
            if not _in_window(now, _parse_hhmm(tw["start"]), _parse_hhmm(tw["end"])):
                return False
        return True
