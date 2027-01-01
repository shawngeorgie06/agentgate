"""Shared rules for connecting agents to an outside service.

A connector supplies a provider with ``call(operation, before_dispatch=..., **arguments)``
and its own tools. This module owns the steps that must not differ between
connectors: who is asking, what the operator approved, whether access still
holds at the moment of dispatch, and that a write is never sent twice.
See docs/connectors.md.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Callable

from broker import state
from broker.access import ACCESS_CHANGED, AccessController, AccessError, Dispatch, to_the_end
from broker.approval import note_uncertain
from broker.attempts import AttemptLedger
from broker.integrations.gmail import INTERNAL_PREFIX
from broker.integrations.sign_in import saved_as
from broker.services import MAIN, SERVICES

MISSING_IDENTITY = 'Authenticated agent identity is missing, inactive, or does not match the request.'
REQUEST_ID_RULE = 'request_id must contain 16 to 128 URL-safe letters, numbers, underscores, or hyphens.'
_REQUEST_ID = re.compile(r'[A-Za-z0-9_-]{16,128}')


def valid_request_id(request_id: object) -> bool:
    return isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id) is not None


def missing_identity() -> dict:
    return {'ok': False, 'reason': MISSING_IDENTITY}


def agent_resolver(label: str, identity_resolver=None, trusted_agent: str | None = None):
    """Function mapping a claimed agent name to (agent, guard), or (None, None)."""
    if identity_resolver is not None:
        return identity_resolver
    if trusted_agent is None:
        raise ValueError(f'{label} tools require a trusted identity resolver.')

    def resolve(supplied: str | None):
        if supplied is not None and supplied != trusted_agent:
            return None, None
        return trusted_agent, lambda: True
    return resolve


def account_caller(broker, main, resolve_agent):
    """Function mapping (agent, account) to (tools, agent, guard, refusal) for a service's tools.

    Everything an account may do goes through its own tools, which hold its provider and permissions.
    """
    def caller(agent: str | None, account: str):
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return None, None, None, missing_identity()
        if account in ('', MAIN):
            return main, resolved, guard, None
        accounts = getattr(broker, 'accounts', None)
        tools = accounts.tools(main.service, account) if accounts is not None else None
        if tools is None:
            return None, None, None, {'ok': False, 'reason': f'There is no {SERVICES[main.service].label} account with that name. '
                                                             'accounts.list shows the names.'}
        return tools, resolved, guard, None
    return caller


class ConnectorTools:
    service: str  # names the saved attempt record
    label: str    # shown to agents, for example "check GitHub before retrying"
    error: type[Exception]  # provider error whose text is safe to show

    def __init__(self, broker, provider):
        self.broker = broker
        self.provider = provider
        self.account = getattr(provider, 'account', '')
        self.access = AccessController(broker, self.account)
        self._ledger_name = saved_as(f'{INTERNAL_PREFIX}{self.service}-attempts', self.account)
        self._attempts = AttemptLedger(broker.store, self._ledger_name)

    def _audit(self, agent: str, resource: str, operation: str, decision: str):
        self.broker.audit.log(
            agent=agent, credential_requested=self.access.named(resource), policy_matched=operation,
            decision=decision, mode=state.read_mode(self.broker.config.state_path), token_expiry=None,
        )

    async def execute(self, agent: str, resource: str, operation: str, *, identity_guard=None, **arguments) -> dict:
        """Run one operation that is safe to repeat."""
        return await self.access.execute(self.provider, agent, resource, operation,
                                         identity_guard=identity_guard, **arguments)

    def guard(self, agent: str, resource: str, identity_guard=None) -> Callable[[], bool]:
        """Capture current access; false once identity, policy, grant, mode or account changes."""
        return self.access.provider_guard(self.provider, self.access.access_guard(agent, resource, identity_guard))

    @staticmethod
    def attempt_key(*parts: str) -> str:
        # Only a hash is saved, so the record does not reveal request IDs.
        return hashlib.sha256('\0'.join(parts).encode('utf-8')).hexdigest()

    def already_attempted(self, noun: str) -> str:
        return f'This {noun} request already has an attempt. Check {self.label} before retrying.'

    async def write_once(self, agent: str, resource: str, operation: str, *, noun: str, attempt_key: str | None,
                         review: Any, arguments: dict, guard: Callable[[], bool],
                         denied: str, failed: str, require_approval: bool = True, looks_first: bool = False) -> dict:
        """Get approval for exactly ``review``, then send ``arguments`` at most once.

        ``attempt_key`` may be None only for a write its operator allows to repeat.
        ``looks_first`` is for a write that reads the item again before it is sent: the provider gets
        ``check_access`` to call before that read.
        """
        if attempt_key is not None and attempt_key in self._attempts:
            return {'ok': False, 'reason': self.already_attempted(noun)}
        details = json.dumps(review, ensure_ascii=True, indent=2, sort_keys=True)
        # Copy now, so what was reviewed is what is sent.
        arguments = json.loads(json.dumps(arguments))
        if not await self.access.authorize(agent, resource, details, guard, require_approval=require_approval):
            return {'ok': False, 'reason': denied}

        dispatch = Dispatch()

        def before_dispatch():
            if not guard():
                raise AccessError(ACCESS_CHANGED)
            if attempt_key is not None:
                # Persist immediately before the single request. If its outcome is
                # uncertain, the marker stays so caller retries cannot duplicate it.
                if not self._attempts.add(attempt_key):
                    raise self.error(self.already_attempted(noun))
                # The encrypted ledger write can block; access may change meanwhile.
                # The attempt stays recorded, so a retry is refused rather than duplicated.
                if not guard():
                    raise AccessError(ACCESS_CHANGED)
            if not dispatch.start():
                if attempt_key is not None:
                    self._attempts.discard(attempt_key)  # it is certain that nothing was sent
                raise AccessError(ACCESS_CHANGED)

        def check_access():
            if not guard():
                raise AccessError(ACCESS_CHANGED)

        def failure(reason: str, known: bool = False) -> dict:
            uncertain = dispatch.started and not known
            if uncertain:
                note_uncertain()
            self._audit(agent, resource, operation, 'uncertain' if uncertain else 'failed')
            check = f' The result may be uncertain; check {self.label} before retrying.' if uncertain else ''
            return {'ok': False, 'reason': reason + check}

        async def carry_out():
            try:
                data = await asyncio.to_thread(self.provider.call, operation, before_dispatch=before_dispatch,
                                               **({'check_access': check_access} if looks_first else {}), **arguments)
            except AccessError:
                self._audit(agent, resource, operation, 'denied')
                return {'ok': False, 'reason': ACCESS_CHANGED}
            except self.error as exc:
                return failure(str(exc), getattr(exc, 'nothing_happened', False))
            except Exception:
                # Unexpected exception text may contain credentials or private data.
                return failure(failed)
            self._audit(agent, resource, operation, 'completed')
            return {'ok': True, 'data': data}
        return await to_the_end(carry_out(), dispatch, record=lambda decision: self._audit(agent, resource, operation, decision))
