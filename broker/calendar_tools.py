"""Trusted identity, policy, and approval boundary for Google Calendar MCP tools."""
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from fastmcp import FastMCP

from broker.access import ACCESS_CHANGED, AccessError
from broker.connector import REQUEST_ID_RULE, ConnectorTools, account_caller, agent_resolver, valid_request_id
from broker.integrations.calendar import (
    ACCOUNT_NAME, ANSWERS, Calendar, CalendarError, event_body, event_changes, event_id_for,
    validate_calendar_id, validate_event_id,
)
from broker.integrations.sign_in import saved_as

if TYPE_CHECKING:
    from broker.mcp_server import Broker


class CalendarTools(ConnectorTools):
    service = 'calendar'
    label = 'Google Calendar'
    error = CalendarError

    def __init__(self, broker: Broker, calendar: Calendar):
        super().__init__(broker, calendar)
        self.calendar = calendar

    def _connected_account(self) -> str | None:
        try:
            saved = json.loads(self.broker.store.retrieve(saved_as(ACCOUNT_NAME, self.account)))
        except (KeyError, ValueError, TypeError):
            return None
        email = saved.get('email') if isinstance(saved, dict) else None
        return email if isinstance(email, str) and email else None

    async def create_event(self, agent: str, *, summary: str, start: str, end: str,
                           time_zone: str = '', location: str = '', description: str = '',
                           guests: list[str] | None = None, calendar_id: str = 'primary', request_id: str,
                           identity_guard=None) -> dict:
        if not valid_request_id(request_id):
            return {'ok': False, 'reason': REQUEST_ID_RULE}
        try:
            calendar_id = validate_calendar_id(calendar_id)
            body = event_body(summary=summary, start=start, end=end, time_zone=time_zone,
                              location=location, description=description, guests=guests)
            if body.get('attendees') and calendar_id != 'primary':
                # On a shared calendar, the invitation would go out in the name of that calendar or its owner.
                raise CalendarError('Guests can only be invited from the main calendar. Leave out calendar_id.')
        except CalendarError as exc:
            return {'ok': False, 'reason': str(exc)}
        # Capture the connection before reading the account: a reconnect that lands
        # in between changes the generation, so the approval below can never be
        # used against a different Google account than the one it names.
        guard = self.guard(agent, 'calendar:write', identity_guard)
        account = self._connected_account()
        if account is None:
            return {'ok': False, 'reason': 'Google Calendar is not connected. Connect it in the AgentGate app.'}
        # The operator approves exactly this account, calendar, and body; nothing is refetched later.
        return await self.write_once(
            agent, 'calendar:write', 'create_event', noun='event', attempt_key=self.attempt_key(agent, request_id),
            review={'account': account, 'calendar_id': calendar_id, 'event': body},
            arguments={'calendar_id': calendar_id, 'event_id': event_id_for(agent, request_id), 'body': body},
            guard=guard, denied='Event creation denied or approval timed out.',
            failed='Google Calendar event creation failed.')

    async def change_event(self, agent: str, *, event_id: str, calendar_id: str = 'primary', request_id: str,
                           identity_guard=None, **changes) -> dict:
        try:
            changes = event_changes(**changes)
        except CalendarError as exc:
            return {'ok': False, 'reason': str(exc)}
        return await self._alter(agent, 'change_event', event_id, calendar_id, request_id, identity_guard, changes)

    async def cancel_event(self, agent: str, *, event_id: str, calendar_id: str = 'primary', request_id: str,
                           identity_guard=None) -> dict:
        return await self._alter(agent, 'cancel_event', event_id, calendar_id, request_id, identity_guard)

    async def answer_event(self, agent: str, *, event_id: str, answer: str, request_id: str, identity_guard=None) -> dict:
        """Answer an invitation. Only on the account's own calendar: on a shared one, it would answer for someone else."""
        if answer not in ANSWERS:
            return {'ok': False, 'reason': 'answer must be accepted, declined or tentative.'}
        return await self._alter(agent, 'answer_event', event_id, 'primary', request_id, identity_guard, answer=answer)

    async def _alter(self, agent: str, operation: str, event_id: str, calendar_id: str, request_id: str,
                     identity_guard, changes: dict | None = None, answer: str | None = None) -> dict:
        if not valid_request_id(request_id):
            return {'ok': False, 'reason': REQUEST_ID_RULE}
        try:
            calendar_id, event_id = validate_calendar_id(calendar_id), validate_event_id(event_id)
        except CalendarError as exc:
            return {'ok': False, 'reason': str(exc)}
        denied = ('Event change' if changes else 'Answer' if answer else 'Event cancellation') + ' denied or approval timed out.'
        guard = self.guard(agent, 'calendar:write', identity_guard)
        # Looking the event up comes before the question, so an agent that may not write must not get that far.
        if not guard() or self.access.hard_denied(agent, 'calendar:write'):
            self._audit(agent, 'calendar:write', operation, 'denied')
            return {'ok': False, 'reason': denied}
        attempt_key = self.attempt_key(agent, request_id)
        if attempt_key in self._attempts:
            return {'ok': False, 'reason': self.already_attempted('event')}
        account = self._connected_account()
        if account is None:
            return {'ok': False, 'reason': 'Google Calendar is not connected. Connect it in the AgentGate app.'}

        def still_allowed():
            if not guard():
                raise AccessError(ACCESS_CHANGED)
        try:
            found = await asyncio.to_thread(self.calendar.call, 'invitation_details' if answer else 'event_details', before_dispatch=still_allowed,
                                            calendar_id=calendar_id, event_id=event_id)
            if changes and 'start' in changes and found['event'].get('end_time_unspecified'):
                # Google may go on treating the end as a placeholder, so the card would promise an end that is not kept.
                raise CalendarError('That event has no end time set. Change its time in Google Calendar.')
        except (AccessError, CalendarError) as exc:
            self._audit(agent, 'calendar:write', operation, 'failed')
            return {'ok': False, 'reason': str(exc)}
        except Exception:
            self._audit(agent, 'calendar:write', operation, 'failed')
            return {'ok': False, 'reason': 'Google Calendar could not look up that event.'}
        # Sent with the version that was looked up: if the event is edited meanwhile, Google refuses.
        arguments = {'calendar_id': calendar_id, 'event_id': event_id, 'etag': found['etag']}
        review = {'account': account, 'calendar_id': calendar_id, 'event_id': event_id}
        if changes:
            arguments['changes'] = changes
            review['change_event'] = {'now': found['event'], 'change': changes}
        elif answer:
            # Asked even if this is the answer already: refusing here would tell an agent that may not read what it is.
            arguments.update(attendee=found['attendee'], answer=answer)
            review['answer_event'] = {'now': found['event'], 'attendee': found['attendee'],
                                      'answered': found['answer'], 'answer': answer}
        else:
            review['cancel_event'] = found['event']
        return await self.write_once(
            agent, 'calendar:write', operation, noun='event', attempt_key=attempt_key, review=review,
            arguments=arguments, guard=guard, denied=denied, looks_first=True,
            failed='Google Calendar could not ' + ('change' if changes else 'answer' if answer else 'cancel') + ' the event.')


def register_calendar_tools(mcp: FastMCP, broker: Broker, calendar: Calendar | None = None, *,
                            tools: CalendarTools | None = None, identity_resolver=None,
                            trusted_agent: str | None = None) -> CalendarTools:
    tools = tools or CalendarTools(broker, calendar or Calendar(broker.store))
    caller = account_caller(broker, tools, agent_resolver('Calendar', identity_resolver, trusted_agent))

    @mcp.tool(name='calendar.calendars')
    async def calendars(limit: int = 50, page_token: str | None = None, account: str = '', agent: str | None = None) -> dict:
        """List the calendars the connected Google account can see."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, 'calendar:read', 'calendars', identity_guard=guard,
                                   limit=limit, page_token=page_token)

    @mcp.tool(name='calendar.events')
    async def events(time_min: str, time_max: str, calendar_id: str = 'primary', query: str = '',
                     limit: int = 25, page_token: str | None = None, account: str = '', agent: str | None = None) -> dict:
        """List events between two RFC 3339 times with offsets, expanded and ordered by start (range up to 366 days)."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, 'calendar:read', 'events', identity_guard=guard,
                                   time_min=time_min, time_max=time_max, calendar_id=calendar_id,
                                   query=query, limit=limit, page_token=page_token)

    @mcp.tool(name='calendar.freebusy')
    async def freebusy(time_min: str, time_max: str, calendar_ids: list[str] | None = None,
                       account: str = '', agent: str | None = None) -> dict:
        """Return busy intervals between two RFC 3339 times (range up to 62 days); defaults to the primary calendar."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.execute(resolved, 'calendar:read', 'freebusy', identity_guard=guard,
                                   time_min=time_min, time_max=time_max, calendar_ids=calendar_ids)

    @mcp.tool(name='calendar.create_event')
    async def create_event(summary: str, start: str, end: str, request_id: str = '', time_zone: str = '',
                           location: str = '', description: str = '', guests: list[str] | None = None,
                           calendar_id: str = 'primary', account: str = '', agent: str | None = None) -> dict:
        """Create one event after explicit operator approval. Use RFC 3339 times with offsets, or YYYY-MM-DD dates
        for an all-day event (end date exclusive). guests takes up to 20 plain email addresses; Google emails each an
        invitation, which shows them the whole event. Only from the main calendar, and an event with guests cannot be
        changed or cancelled here afterwards. Reuse request_id for retries."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.create_event(resolved, summary=summary, start=start, end=end, time_zone=time_zone,
                                        location=location, description=description, guests=guests,
                                        calendar_id=calendar_id, request_id=request_id, identity_guard=guard)

    @mcp.tool(name='calendar.change_event')
    async def change_event(event_id: str, request_id: str = '', summary: str | None = None, start: str | None = None,
                           end: str | None = None, time_zone: str = '', location: str | None = None,
                           description: str | None = None, calendar_id: str = 'primary',
                           account: str = '', agent: str | None = None) -> dict:
        """Change one event after explicit operator approval. Leave out what should stay the same; an empty location or
        description removes it. To move an event give both start and end, as in calendar.create_event. Events with
        other people and whole repeating series are refused. Use a new request_id for each change."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.change_event(resolved, event_id=event_id, calendar_id=calendar_id, request_id=request_id,
                                        identity_guard=guard, summary=summary, start=start, end=end,
                                        time_zone=time_zone, location=location, description=description)

    @mcp.tool(name='calendar.cancel_event')
    async def cancel_event(event_id: str, request_id: str = '', calendar_id: str = 'primary',
                           account: str = '', agent: str | None = None) -> dict:
        """Cancel (delete) one event after explicit operator approval. Events with other people and whole repeating
        series are refused. Use a new request_id for each cancellation."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.cancel_event(resolved, event_id=event_id, calendar_id=calendar_id, request_id=request_id,
                                        identity_guard=guard)

    @mcp.tool(name='calendar.answer_invitation')
    async def answer_invitation(event_id: str, answer: str, request_id: str = '', account: str = '',
                                agent: str | None = None) -> dict:
        """Answer one invitation on the account's own calendar after explicit operator approval. answer is accepted,
        declined or tentative. It goes to the organizer, and other guests may see it. For a repeating event it answers one date.
        Use a new request_id for each answer."""
        tools, resolved, guard, refusal = caller(agent, account)
        if refusal:
            return refusal
        return await tools.answer_event(resolved, event_id=event_id, answer=answer, request_id=request_id,
                                        identity_guard=guard)

    return tools
