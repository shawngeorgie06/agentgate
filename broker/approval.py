from __future__ import annotations

import asyncio
import datetime
import secrets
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
    future: "asyncio.Future[bool] | None" = field(default=None)  # set in submit


class ApprovalQueue:
    def __init__(self) -> None:
        self._queue: deque[PendingRequest] = deque()
        self.arrived = asyncio.Event()  # set by each new request; whoever announces them clears it

    async def submit(
        self, agent: str, credential: str, timeout: float | None = None,
        details: str | None = None, connected: bool = False
    ) -> bool:
        if agent != 'operator' and sum(
                1 for r in self._queue if r.agent == agent and not r.future.done()) >= MAX_PENDING_PER_AGENT:
            raise ApprovalQueueFull()
        loop = asyncio.get_running_loop()
        expires_at = None
        if timeout is not None:
            expires_at = (datetime.datetime.now(datetime.timezone.utc)
                          + datetime.timedelta(seconds=timeout)).isoformat(timespec='seconds')
        req = PendingRequest(agent=agent, credential=credential, details=details, expires_at=expires_at,
                             connected=connected, future=loop.create_future())
        # Any waiting request can be answered by its code, so no two may share one.
        while any(req.approval_code == other.approval_code for other in self._queue):
            req.approval_code = secrets.token_hex(3)
        self._queue.append(req)
        self.arrived.set()
        try:
            if timeout is None:
                return await req.future
            async with asyncio.timeout(timeout):
                return await req.future
        finally:
            self._remove(req)

    def waiting(self) -> list[PendingRequest]:
        """Every undecided request, oldest first."""
        return [req for req in self._queue if not req.future.done()]

    def get_pending(self) -> PendingRequest | None:
        return next(iter(self.waiting()), None)

    def find(self, request_id: object) -> PendingRequest | None:
        return next((req for req in self.waiting() if req.request_id == request_id), None)

    def _remove(self, request: PendingRequest) -> None:
        try:
            self._queue.remove(request)
        except ValueError:
            pass

    def resolve(self, request: PendingRequest, approved: bool) -> None:
        if not request.future.done():
            request.future.set_result(approved)
        self._remove(request)

    def reject_agent_requests(self, agent: str | None = None) -> None:
        """Deny waiting agent requests: all of them, or only those of one agent."""
        for request in list(self._queue):
            if request.agent != 'operator' and agent in (None, request.agent):
                self.resolve(request, False)

    def pending_count(self) -> int:
        return len(self.waiting())
