"""Policy and approval boundaries for Gmail MCP tools."""
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from fastmcp import FastMCP

from broker import state
from broker.access import AccessController, AccessError, Dispatch, to_the_end
from broker.approval import holding, note_uncertain
from broker.attempts import AttemptLedger
from broker.connector import account_caller, agent_resolver
from broker.integrations.gmail import Gmail, GmailError, INTERNAL_PREFIX
from broker.integrations.sign_in import saved_as

if TYPE_CHECKING:
    from broker.mcp_server import Broker


class GmailTools:
    service = 'gmail'

    def __init__(self, broker: Broker, gmail: Gmail):
        self.broker = broker
        self.gmail = self.provider = gmail
        self.account = getattr(gmail, 'account', '')
        self.access = AccessController(broker, self.account)
        self._sending: set[tuple[str, bool]] = set()  # draft id, and whether its request may wait for hours
        self._ledger_name = saved_as(INTERNAL_PREFIX + 'gmail-send-attempts', self.account)
        self._sent_drafts = AttemptLedger(broker.store, self._ledger_name)

    def audit(self, agent: str, resource: str, policy: str, mode: str, decision: str):
        self.broker.audit.log(
            agent=agent, credential_requested=self.access.named(resource), policy_matched=policy,
            decision=decision, mode=mode, token_expiry=None,
        )

    def access_guard(self, agent: str, resource: str, identity_guard=None, *, trusted_operator=False):
        # Every Gmail guard also fails once the connected account may have changed.
        return self.access.provider_guard(
            self.gmail, self.access.access_guard(agent, resource, identity_guard, trusted_operator=trusted_operator))

    async def authorize(self, agent: str, resource: str, details: str | None = None,
                        identity_guard=None, *, trusted_operator: bool = False,
                        require_approval: bool = False) -> bool:
        return await self.access.authorize(agent, resource, details, identity_guard,
                                           trusted_operator=trusted_operator,
                                           require_approval=require_approval)

    async def execute(self, agent: str, resource: str, operation: str, *, identity_guard=None, **arguments) -> dict:
        identity_guard = self.access_guard(agent, resource, identity_guard)
        if not await self.authorize(agent, resource, identity_guard=identity_guard):
            result = {'ok': False, 'reason': 'Access denied or approval timed out.'}
            if operation == 'reply_draft':
                result['code'] = 'draft_not_created'
            return result
        def check_active():
            if identity_guard is not None and not identity_guard():
                raise IdentityError()
        dispatch = Dispatch()

        def on_dispatch():
            if not dispatch.start():
                raise IdentityError()

        async def carry_out():
            try:
                data = await asyncio.to_thread(self.gmail.call, operation, before_dispatch=check_active,
                                               **({'on_dispatch': on_dispatch} if operation in _CREATES else {}), **arguments)
                # A revoke, disconnect, or reconnect can land while a call is in flight.
                # Never release data read under access that is no longer current. A
                # created draft already exists, so report only its ID: hiding it would
                # invite a retry that creates a duplicate.
                if identity_guard is not None and not identity_guard():
                    if operation not in _CREATES:
                        raise IdentityError()
                    draft_id = data.get('id') if isinstance(data, dict) else None
                    self.audit(agent, resource, operation, state.read_mode(self.broker.config.state_path), 'completed')
                    return {'ok': True, 'data': {'id': draft_id}, 'access_changed': True,
                            'note': 'The draft was created, but access changed before the result could be returned.'}
            except AccessError:
                self.audit(agent, resource, operation, state.read_mode(self.broker.config.state_path), 'denied')
                result = {'ok': False, 'reason': 'Agent access is no longer active, or permissions changed.'}
                if operation == 'reply_draft':
                    result['code'] = 'draft_not_created'
                return result
            except GmailError as exc:
                return self._failure(agent, resource, operation, str(exc), dispatch.started and not exc.nothing_happened)
            except Exception:
                # Unexpected provider data must still be audited, without exposing exception text.
                return self._failure(agent, resource, operation, 'Gmail operation failed.', dispatch.started)
            self.audit(agent, resource, operation, state.read_mode(self.broker.config.state_path), 'completed')
            return {'ok': True, 'data': data}
        if operation not in _CREATES:
            return await carry_out()
        return await to_the_end(carry_out(), dispatch, record=lambda decision: self.audit(
            agent, resource, operation, state.read_mode(self.broker.config.state_path), decision))

    def _failure(self, agent: str, resource: str, operation: str, reason: str, uncertain: bool) -> dict:
        self.audit(agent, resource, operation, state.read_mode(self.broker.config.state_path), 'uncertain' if uncertain else 'failed')
        if uncertain:
            return {'ok': False, 'reason': reason + ' Check Gmail Drafts before retrying; a draft may exist.'}
        return {'ok': False, 'reason': reason, **({'code': 'draft_not_created'} if operation == 'reply_draft' else {})}

    async def save_own_draft(self, **arguments) -> dict:
        """Create a draft the owner wrote in the app. It needs no permission, but its outcome is told the same way."""
        dispatch = Dispatch()

        def on_dispatch():
            if not dispatch.start():
                raise IdentityError()
        async def carry_out():
            try:
                data = await asyncio.to_thread(self.gmail.call, 'draft', on_dispatch=on_dispatch, **arguments)
            except GmailError as exc:
                return self._failure('operator', 'gmail:draft', 'draft', str(exc), dispatch.started and not exc.nothing_happened)
            except Exception:
                if not dispatch.started:
                    self._failure('operator', 'gmail:draft', 'draft', '', False)
                    raise  # the app has words of its own for these, such as credentials that cannot be unlocked
                return self._failure('operator', 'gmail:draft', 'draft', 'Gmail operation failed.', True)
            self.audit('operator', 'gmail:draft', 'draft', state.read_mode(self.broker.config.state_path), 'completed')
            return {'ok': True, 'data': data}
        return await to_the_end(carry_out(), dispatch, record=lambda decision: self.audit(
            'operator', 'gmail:draft', 'draft', state.read_mode(self.broker.config.state_path), decision))

    async def create_reply_draft(self, agent: str, message_id: str, body: str, *, identity_guard=None) -> dict:
        read_guard = self.access_guard(agent, 'gmail:read', identity_guard)
        if not await self.authorize(agent, 'gmail:read', identity_guard=read_guard):
            return {'ok': False, 'reason': 'Read access denied or approval timed out.', 'code': 'draft_not_created'}
        return await self.execute(agent, 'gmail:draft', 'reply_draft', identity_guard=read_guard,
                                  message_id=message_id, body=body)

    async def send_draft(self, agent: str, draft_id: str, *, identity_guard=None,
                         trusted_operator: bool = False) -> dict:
        if trusted_operator:
            agent, identity_guard = 'operator', None
        # The same draft is never reviewed twice at once, but one agent's unanswered
        # request must not hold up another send, including the operator's own.
        # One that waits with a job holds up only another like it. The record of sends still allows one send per draft.
        reserved = (draft_id, holding.get() is not None)
        if reserved in self._sending:
            return {'ok': False, 'reason': 'This draft already has a send request in progress.'}
        self._sending.add(reserved)
        try:
            return await self._send_draft(agent, draft_id, identity_guard, trusted_operator)
        finally:
            self._sending.discard(reserved)

    async def _send_draft(self, agent: str, draft_id: str, identity_guard, trusted_operator: bool) -> dict:
        draft_guard = self.access_guard(agent, 'gmail:draft', identity_guard, trusted_operator=trusted_operator)
        send_guard = self.access_guard(agent, 'gmail:send', identity_guard, trusted_operator=trusted_operator)

        def audit_send(decision):
            self.audit(agent, 'gmail:send', 'send', state.read_mode(self.broker.config.state_path), decision)

        if not send_guard():
            self.audit(agent, 'gmail:send', 'identity-check', state.read_mode(self.broker.config.state_path), 'denied')
            return {'ok': False, 'reason': _ACCESS_LOST}
        if draft_id in self._sent_drafts:
            return {'ok': False, 'reason': _ALREADY_ATTEMPTED}
        # Access to draft contents must itself be authorized.
        if not await self.authorize(agent, 'gmail:draft', identity_guard=draft_guard,
                                    trusted_operator=trusted_operator):
            return {'ok': False, 'reason': 'Draft access denied or approval timed out.'}
        try:
            snapshot = await asyncio.to_thread(self.gmail.call, 'snapshot', before_dispatch=_identity_callback(draft_guard), draft_id=draft_id)
        except IdentityError:
            self.audit(agent, 'gmail:draft', 'snapshot', state.read_mode(self.broker.config.state_path), 'denied')
            return {'ok': False, 'reason': _ACCESS_LOST}
        except GmailError as exc:
            return {'ok': False, 'reason': str(exc)}
        details = json.dumps({'draft_id': draft_id, **snapshot['preview']}, ensure_ascii=True, indent=2)
        if not await self.authorize(agent, 'gmail:send', details=details, identity_guard=send_guard,
                                    trusted_operator=trusted_operator, require_approval=True):
            return {'ok': False, 'reason': 'Send denied or approval timed out.'}

        dispatch = Dispatch()
        check_access = _identity_callback(draft_guard, send_guard)

        def on_dispatch():
            # Record immediately before the single POST: a network failure can leave
            # delivery uncertain, and a non-idempotent send is never retried. A failure
            # before this point, such as a token refresh, leaves the draft sendable.
            if not self._sent_drafts.add(draft_id):
                raise GmailError(_ALREADY_ATTEMPTED)
            # The encrypted ledger write can block; access may change meanwhile.
            try:
                check_access()
            except IdentityError:
                self._sent_drafts.discard(draft_id)
                raise
            if not dispatch.start():
                self._sent_drafts.discard(draft_id)
                raise IdentityError()

        def failure(reason: str, known: bool = False) -> dict:
            uncertain = dispatch.started and not known
            if uncertain:
                note_uncertain()
            audit_send('uncertain' if uncertain else 'failed')
            return {'ok': False, 'reason': reason + (' Delivery may be uncertain; check Gmail before retrying.' if uncertain
                                                     else ' Nothing was sent.')}

        async def carry_out():
            try:
                data = await asyncio.to_thread(self.gmail.call, 'send', before_dispatch=check_access,
                                               on_dispatch=on_dispatch, snapshot=snapshot)
            except IdentityError:
                audit_send('denied')
                return {'ok': False, 'reason': _ACCESS_LOST}
            except GmailError as exc:
                return failure(str(exc), exc.nothing_happened)
            except Exception:
                return failure('Gmail send failed.')
            audit_send('completed')
            return {'ok': True, 'data': data, 'draft_retained': True}
        return await to_the_end(carry_out(), dispatch, record=audit_send)


_CREATES = frozenset({'draft', 'reply_draft'})
_ACCESS_LOST = 'Agent access is no longer active, or permissions changed.'
_ALREADY_ATTEMPTED = 'This draft already has a send attempt. Check Gmail before creating another draft.'


class IdentityError(AccessError):
    """Raised inside a provider worker when a captured identity is no longer active."""


def _identity_callback(*guards):
    def check():
        if any(guard is not None and not guard() for guard in guards):
            raise IdentityError()
    return check


def register_gmail_tools(mcp: FastMCP, broker: Broker, gmail: Gmail | None = None, *,
                         tools: GmailTools | None = None, identity_resolver=None,
                         trusted_agent: str | None = None) -> GmailTools:
    tools = tools or GmailTools(broker, gmail or Gmail(broker.store))

    if identity_resolver is None and trusted_agent is None:
        def identity_resolver(_supplied):
            return None, None  # without a trusted identity, every call is refused
    caller = account_caller(broker, tools, agent_resolver('Gmail', identity_resolver, trusted_agent))

    @mcp.tool(name='gmail.search')
    async def search(query: str, limit: int = 20, page_token: str | None = None, account: str = '', agent: str | None = None) -> dict:
        """Search Gmail using its query syntax. Returns message IDs and pagination."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, 'gmail:read', 'search', identity_guard=guard, query=query, limit=limit, page_token=page_token)

    @mcp.tool(name='gmail.read')
    async def read(message_id: str, account: str = '', agent: str | None = None) -> dict:
        """Read email headers and body; attachment contents are not returned."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, 'gmail:read', 'read', identity_guard=guard, message_id=message_id)

    @mcp.tool(name='gmail.draft')
    async def draft(to: str, subject: str, body: str, cc: str = '', bcc: str = '', account: str = '', agent: str | None = None) -> dict:
        """Create a plain-text Gmail draft. This does not send email."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, 'gmail:draft', 'draft', identity_guard=guard, to=to, subject=subject, body=body, cc=cc, bcc=bcc)

    @mcp.tool(name='gmail.send_draft')
    async def send_draft(draft_id: str, account: str = '', agent: str | None = None) -> dict:
        """Send an exact snapshot of a draft after operator approval. Original draft is retained."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.send_draft(resolved, draft_id, identity_guard=guard)

    return tools
