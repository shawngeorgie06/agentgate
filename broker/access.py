"""Shared policy, temporary lease, approval, and dispatch checks."""
from __future__ import annotations

import asyncio
import datetime
import threading
from typing import Any, Callable, Coroutine

from broker import state
from broker.approval import ApprovalQueueFull, holding
from broker.services import SERVICES, for_account, is_resource, is_write


ACCESS_CHANGED = "Agent access is no longer active, or permissions changed or expired."


class AccessError(Exception):
    """A captured authorization is no longer valid at the provider boundary."""


class Dispatch:
    """The one moment a change goes out. Whoever asked can still stop it before then, but not after."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stopped = False
        self._hold = holding.get()
        self.started = False

    def start(self) -> bool:
        """Called in the worker thread right before the request. False means that it must not be sent."""
        with self._lock:
            self.started = not self._stopped
            if self.started and self._hold is not None:
                self._hold.sent = True
            return self.started

    def stop(self) -> bool:
        """Returns whether it was too late."""
        with self._lock:
            self._stopped = True
            return self.started


_carrying_out: set[asyncio.Task] = set()


async def to_the_end(work: Coroutine, dispatch: Dispatch, *, record: Callable[[str], object]):
    """Carry out one change. If whoever asked stops waiting once it is on its way, its result is still recorded.

    ``record`` notes the result when the broker itself stops first: nobody knows it, or nothing was sent.
    """
    async def whole():
        try:
            return await work
        except asyncio.CancelledError:
            dispatch.stop()  # at once: the worker could still send it before done() runs
            raise

    def done(task):
        _carrying_out.discard(task)
        if task.cancelled():  # only the broker does that, perhaps before the work has begun
            work.close()
            record('uncertain' if dispatch.stop() else 'denied')
        else:
            task.exception()  # seen, so that asyncio does not log its text when nobody waits for it any more
    task = asyncio.create_task(whole())
    _carrying_out.add(task)  # the event loop keeps no reference of its own
    task.add_done_callback(done)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        dispatch.stop()
        raise


class AccessController:
    """Every method takes the plain permission name; ``account`` turns it into that account's own.

    Doing it here, and nowhere else, means a check cannot use another account's rule by mistake.
    """

    def __init__(self, broker, account: str = ""):
        self.broker = broker
        self.account = account

    def named(self, resource: str) -> str:
        return for_account(resource, self.account)

    def _grant(self, agent: str, resource: str):
        grants = getattr(self.broker, "temporary_grants", None)
        return grants.active_grant(agent, resource) if grants is not None else None

    def _identity_active(self, agent: str) -> bool:
        registry = getattr(self.broker, "agent_registry", None)
        if registry is None:
            registry = getattr(getattr(self.broker, "temporary_grants", None), "registry", None)
        if registry is None:
            return True
        return any(item["id"] == agent and item["status"] == "active" for item in registry.list_agents())

    def _audit(self, agent: str, resource: str, policy: str, mode: str, decision: str):
        try:
            self.broker.audit.log(agent=agent, credential_requested=resource,
                                  policy_matched=policy, decision=decision,
                                  mode=mode, token_expiry=None)
        except (AttributeError, TypeError):
            pass

    @staticmethod
    def provider_guard(provider, guard: Callable[[], bool]) -> Callable[[], bool]:
        """Also fail once the provider's connected account may have changed since capture."""
        generation = getattr(provider, "_connection_generation", None)

        def active() -> bool:
            return getattr(provider, "_connection_generation", None) == generation and guard()
        return active

    def access_guard(self, agent: str, resource: str, identity_guard=None, *, trusted_operator=False) -> Callable[[], bool]:
        resource = self.named(resource)
        hold = holding.get()
        # A held request counts from when the agent asked, not from when its tool got to run.
        revision = self.broker.policy_revision if hold is None else hold.revision
        captured_mode = state.read_mode(self.broker.config.state_path)
        initial = self._grant(agent, resource)
        signature = ((initial["id"], initial["permission"], initial["expires_at"]) if initial else None)

        def baseline_signature():
            decision = self.broker.engine.evaluate(agent, resource)
            return (decision.policy_name, decision.auto_approve, decision.escalate)
        baseline = baseline_signature() if not trusted_operator and initial is None else None

        def active() -> bool:
            if not trusted_operator and not self._identity_active(agent):
                return False
            if identity_guard is not None and not identity_guard():
                return False
            if not trusted_operator and state.read_mode(self.broker.config.state_path) != captured_mode:
                return False
            if self.broker.policy_revision != revision or (hold is not None and hold.dropped):
                return False
            current = self._grant(agent, resource)
            current_signature = ((current["id"], current["permission"], current["expires_at"]) if current else None)
            # Any grant mutation, expiry, or agent deactivation invalidates queued work.
            return (current_signature == signature and
                    (baseline is None or baseline_signature() == baseline))
        return active

    def hard_denied(self, agent: str, resource: str) -> bool:
        """True when the policy refuses this without asking, and no temporary grant overrides it."""
        resource = self.named(resource)
        decision = self.broker.engine.evaluate(agent, resource)
        return not decision.auto_approve and not decision.escalate and self._grant(agent, resource) is None

    def will_ask(self, agent: str, resource: str) -> bool:
        """True when current settings alone make an agent's request wait for the operator."""
        resource = self.named(resource)
        grant = self._grant(agent, resource)
        allowed = grant["permission"] == "allow" if grant else self.broker.engine.evaluate(agent, resource).auto_approve
        return state.read_mode(self.broker.config.state_path) != "auto" or not allowed or is_write(resource)

    async def authorize(self, agent: str, resource: str, details=None, identity_guard=None, *,
                        trusted_operator: bool = False, require_approval: bool = False) -> bool:
        resource = self.named(resource)
        mode = state.read_mode(self.broker.config.state_path)
        if not trusted_operator and not self._identity_active(agent):
            self._audit(agent, resource, "identity-check", mode, "denied")
            return False
        if identity_guard is not None and not identity_guard():
            self._audit(agent, resource, "identity-check", mode, "denied")
            return False
        self.broker.total_requests += 1
        decision = self.broker.engine.evaluate(agent, resource)
        policy = decision.policy_name
        if trusted_operator and not is_write(resource) and not require_approval:
            self._audit(agent, resource, "trusted-operator", mode, "approved")
            return True
        grant = self._grant(agent, resource)
        # A baseline hard deny remains in force unless the operator grants an
        # explicit, temporary lease for this exact resource.
        if not trusted_operator and grant is None and not decision.auto_approve and not decision.escalate:
            self._audit(agent, resource, policy, mode, "denied")
            return False
        if trusted_operator:
            decision_auto = True
        else:
            decision_auto = decision.auto_approve
        permission = grant["permission"] if grant else ("allow" if decision_auto else "ask")
        manual = (mode != "auto" or permission == "ask" or is_write(resource) or require_approval)
        if not manual:
            self._audit(agent, resource, policy, mode, "approved")
            self.broker.passed.append({"agent": agent, "resource": resource,
                                       # Precise, so that uses within one second stay apart.
                                       "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")})
            return True

        self.broker.escalated_requests += 1
        self._audit(agent, resource, policy, mode, "escalated")
        try:
            approved = await self.broker.approvals.submit(
                agent, resource,
                timeout=self.broker.config.escalation_timeout_seconds or None,
                details=details, connected=is_resource(resource),
            )
        except asyncio.TimeoutError:
            self._audit(agent, resource, policy, mode, "expired")
            return False
        except ApprovalQueueFull:
            self._audit(agent, resource, "pending-limit", mode, "denied")
            return False
        if approved and identity_guard is not None and not identity_guard():
            approved = False
        self._audit(agent, resource, policy, mode, "approved" if approved else "denied")
        return approved

    async def execute(self, provider, agent: str, resource: str, operation: str, *,
                      identity_guard=None, details=None, require_approval=False, **arguments) -> dict[str, Any]:
        resource = self.named(resource)
        guard = self.provider_guard(provider, self.access_guard(agent, resource, identity_guard))
        if not await self.authorize(agent, resource, details, guard, require_approval=require_approval):
            return {"ok": False, "reason": "Access denied, approval timed out, or captured access changed."}

        def before_dispatch():
            if not guard():
                raise AccessError(ACCESS_CHANGED)
        try:
            data = await asyncio.to_thread(provider.call, operation, before_dispatch=before_dispatch, **arguments)
            # Revocation, disconnect, or an account switch can land while the
            # provider request is in flight; never hand back data fetched under
            # access that is no longer current.
            if not guard():
                raise AccessError(ACCESS_CHANGED)
        except AccessError as exc:
            mode = state.read_mode(self.broker.config.state_path)
            self._audit(agent, resource, operation, mode, "denied")
            return {"ok": False, "reason": str(exc)}
        except Exception as exc:
            # Providers may expose an explicitly sanitized message; never return arbitrary exception text.
            safe = getattr(exc, "safe_message", None)
            reason = safe if isinstance(safe, str) and safe else "Provider operation failed."
            self._audit(agent, resource, operation, state.read_mode(self.broker.config.state_path), "failed")
            return {"ok": False, "reason": reason}
        self._audit(agent, resource, operation, state.read_mode(self.broker.config.state_path), "completed")
        return {"ok": True, "data": data}


def overview(broker) -> list[dict[str, Any]]:
    """What each active agent may do with each service right now, for the app's map. Asks no provider."""
    registry = getattr(broker, "agent_registry", None)
    grants = getattr(broker, "temporary_grants", None)
    accounts = getattr(broker, "accounts", None)
    leases = {(row["agent_id"], row["resource"]): row["permission"]
              for row in (grants.list_grants() if grants is not None else []) if row["status"] == "active"}
    auto = state.read_mode(broker.config.state_path) == "auto"

    def access(agent: str, resource: str) -> str:
        decision = broker.engine.evaluate(agent, resource)
        permission = leases.get((agent, resource)) or (
            "allow" if decision.auto_approve else "ask" if decision.escalate else "deny")
        return "ask" if permission == "allow" and (not auto or is_write(resource)) else permission

    def all_access(agent: str) -> dict[str, str]:
        found = {}
        for service, account in [(service, "") for service in SERVICES] + (accounts.added() if accounts is not None else []):
            for resource in SERVICES[service].resources:
                name = for_account(resource, account)
                found[name] = access(agent, name)
            if service == "gmail" and found[for_account("gmail:draft", account)] == "deny":
                found[for_account("gmail:send", account)] = "deny"  # sending starts by opening the draft
        return found
    return [{"id": agent["id"], "name": agent["name"], "access": all_access(agent["id"])}
            for agent in (registry.list_agents() if registry is not None else []) if agent["status"] == "active"]
