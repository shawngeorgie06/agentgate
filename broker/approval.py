from __future__ import annotations

import asyncio
import contextvars
import datetime
import itertools
import secrets
import threading
from collections import deque
from dataclasses import dataclass, field


def issue_token(ttl_minutes: int, now: datetime.datetime | None = None) -> tuple[str, str]:
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    token = secrets.token_urlsafe(32)
    expiry = (now + datetime.timedelta(minutes=ttl_minutes)).isoformat(timespec="seconds").replace("+00:00", "Z")
    return token, expiry


# One agent may not bury the operator, or other agents, under unanswered requests.
MAX_PENDING_PER_AGENT = 20


@dataclass(eq=False)
class Hold:
    """A request from a job that may wait for the owner without its agent."""
    agent: str
    job_id: str
    until: datetime.datetime
    job: str = ''  # its title, in the agent's words
    request_id: str = ''
    asked: asyncio.Event = field(default_factory=asyncio.Event)
    answer: str | None = None  # approved, refused or expired, once the owner was asked
    dropped: bool = False  # the owner removed the job; set by drop()
    revision: int = 0  # the broker's policy_revision when the agent asked
    sent: bool = False  # the change is on its way out, or was
    uncertain: bool = False  # the change went out, and nobody knows whether it was made
    outcome: dict | None = None  # how it ended, if that could not be saved at once
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def over(self) -> bool:
        return datetime.datetime.now(datetime.timezone.utc) >= self.until

    def drop(self) -> None:
        with self._lock:
            self.dropped = True

    def send(self) -> bool:
        """The last step before the change goes out. False once it was dropped, so the two can never both happen."""
        with self._lock:
            self.sent = self.sent or not self.dropped
            return not self.dropped


# Set only in the task that carries out a held request, so every approval inside it waits as long.
holding: contextvars.ContextVar[Hold | None] = contextvars.ContextVar('holding', default=None)
CLOCK_CHECK_SECONDS = 30


def note_uncertain() -> None:
    hold = holding.get()
    if hold is not None:
        hold.uncertain = True


class ApprovalQueueFull(Exception):
    """This agent already has too many requests waiting for the operator."""


@dataclass
class PendingRequest:
    agent: str
    credential: str
    details: str | None = None
    request_id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    approval_code: str = field(default_factory=lambda: secrets.token_hex(3))
    expires_at: str | None = None  # UTC; None waits indefinitely
    connected: bool = False  # an action on a connected account, not a stored key that an agent names freely
    hold: Hold | None = None
    number: int = field(default_factory=itertools.count().__next__)  # in order of arrival
    future: "asyncio.Future[bool] | None" = field(default=None)  # set in submit


class ApprovalQueue:
    def __init__(self) -> None:
        self._queue: deque[PendingRequest] = deque()
        self.arrived = asyncio.Event()  # set by each new request; whoever announces them clears it

    async def submit(
        self, agent: str, credential: str, timeout: float | None = None,
        details: str | None = None, connected: bool = False
    ) -> bool:
        hold = holding.get()
        # Counted apart, so that what waits for the morning does not use up the places for now.
        if agent != 'operator' and sum(1 for r in self._queue if r.agent == agent and (r.hold is None) == (hold is None)
                                       and not r.future.done()) >= MAX_PENDING_PER_AGENT:
            raise ApprovalQueueFull()
        loop = asyncio.get_running_loop()
        expires_at = None
        if hold is not None:
            expires_at = hold.until.isoformat(timespec='seconds')
        elif timeout is not None:
            expires_at = (datetime.datetime.now(datetime.timezone.utc)
                          + datetime.timedelta(seconds=timeout)).isoformat(timespec='seconds')
        req = PendingRequest(agent=agent, credential=credential, details=details, expires_at=expires_at,
                             connected=connected, hold=hold, future=loop.create_future())
        # Any waiting request can be answered by its code, so no two may share one.
        while any(req.approval_code == other.approval_code for other in self._queue):
            req.approval_code = secrets.token_hex(3)
        self._queue.append(req)
        self.arrived.set()
        try:
            if hold is not None:
                return await self._wait_held(req)
            if timeout is None:
                return await req.future
            async with asyncio.timeout(timeout):
                return await req.future
        finally:
            self._remove(req)

    @staticmethod
    async def _wait_held(req: PendingRequest) -> bool:
        """By the clock on the wall: a timer stands still while the computer sleeps, and would run out too late."""
        hold = req.hold
        if hold.dropped:
            hold.answer = 'refused'
            return False
        hold.asked.set()
        while (left := (hold.until - datetime.datetime.now(datetime.timezone.utc)).total_seconds()) > 0:
            await asyncio.wait({req.future}, timeout=min(left, CLOCK_CHECK_SECONDS))
            if req.future.done():
                hold.answer = 'approved' if req.future.result() else 'refused'
                return req.future.result()
        hold.answer = 'expired'
        raise asyncio.TimeoutError()

    def waiting(self) -> list[PendingRequest]:
        """Every undecided request, oldest first. Those that can wait for the morning come after the others."""
        undecided = [req for req in self._queue if not req.future.done() and (req.hold is None or not req.hold.over())]
        return sorted(undecided, key=lambda req: req.hold is not None)

    def get_pending(self) -> PendingRequest | None:
        return next(iter(self.waiting()), None)

    def find(self, request_id: object) -> PendingRequest | None:
        return next((req for req in self.waiting() if req.request_id == request_id), None)

    def _remove(self, request: PendingRequest) -> None:
        try:
            self._queue.remove(request)
        except ValueError:
            pass

    def resolve(self, request: PendingRequest, approved: bool) -> bool:
        """Returns whether this answer counts."""
        if approved and request.hold is not None and request.hold.over():
            return False  # too late, perhaps on a screen from before; its own wait ends it as expired
        counts = not request.future.done()
        if counts:
            request.future.set_result(approved)
        self._remove(request)
        return counts

    def reject_agent_requests(self, agent: str | None = None) -> None:
        """Deny waiting agent requests: all of them, or only those of one agent."""
        for request in list(self._queue):
            if request.agent != 'operator' and agent in (None, request.agent):
                self.resolve(request, False)

    def pending_count(self) -> int:
        return len(self.waiting())
