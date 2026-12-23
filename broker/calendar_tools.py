"""Trusted identity, policy, and approval boundary for Google Calendar MCP tools."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastmcp import FastMCP

from broker.connector import REQUEST_ID_RULE, ConnectorTools, agent_resolver, missing_identity, valid_request_id
from broker.integrations.calendar import (
    ACCOUNT_NAME, Calendar, CalendarError, event_body, event_id_for, validate_calendar_id,
)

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
            saved = json.loads(self.broker.store.retrieve(ACCOUNT_NAME))
        except (KeyError, ValueError, TypeError):
            return None
        email = saved.get('email') if isinstance(saved, dict) else None
        return email if isinstance(email, str) and email else None

    async def create_event(self, agent: str, *, summary: str, start: str, end: str,
                           time_zone: str = '', location: str = '', description: str = '',
                           calendar_id: str = 'primary', request_id: str, identity_guard=None) -> dict:
        if not valid_request_id(request_id):
            return {'ok': False, 'reason': REQUEST_ID_RULE}
        try:
            calendar_id = validate_calendar_id(calendar_id)
            body = event_body(summary=summary, start=start, end=end, time_zone=time_zone,
                              location=location, description=description)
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


def register_calendar_tools(mcp: FastMCP, broker: Broker, calendar: Calendar | None = None, *,
                            tools: CalendarTools | None = None, identity_resolver=None,
                            trusted_agent: str | None = None) -> CalendarTools:
    tools = tools or CalendarTools(broker, calendar or Calendar(broker.store))
    resolve_agent = agent_resolver('Calendar', identity_resolver, trusted_agent)

    @mcp.tool(name='calendar.calendars')
    async def calendars(limit: int = 50, page_token: str | None = None, agent: str | None = None) -> dict:
        """List the calendars the connected Google account can see."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, 'calendar:read', 'calendars', identity_guard=guard,
                                   limit=limit, page_token=page_token)

    @mcp.tool(name='calendar.events')
    async def events(time_min: str, time_max: str, calendar_id: str = 'primary', query: str = '',
                     limit: int = 25, page_token: str | None = None, agent: str | None = None) -> dict:
        """List events between two RFC 3339 times with offsets, expanded and ordered by start (range up to 366 days)."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, 'calendar:read', 'events', identity_guard=guard,
                                   time_min=time_min, time_max=time_max, calendar_id=calendar_id,
                                   query=query, limit=limit, page_token=page_token)

    @mcp.tool(name='calendar.freebusy')
    async def freebusy(time_min: str, time_max: str, calendar_ids: list[str] | None = None,
                       agent: str | None = None) -> dict:
        """Return busy intervals between two RFC 3339 times (range up to 62 days); defaults to the primary calendar."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.execute(resolved, 'calendar:read', 'freebusy', identity_guard=guard,
                                   time_min=time_min, time_max=time_max, calendar_ids=calendar_ids)

    @mcp.tool(name='calendar.create_event')
    async def create_event(summary: str, start: str, end: str, request_id: str = '', time_zone: str = '',
                           location: str = '', description: str = '', calendar_id: str = 'primary',
                           agent: str | None = None) -> dict:
        """Create one event after explicit operator approval. Use RFC 3339 times with offsets, or YYYY-MM-DD dates
        for an all-day event (end date exclusive). No attendees are invited. Reuse request_id for retries."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.create_event(resolved, summary=summary, start=start, end=end, time_zone=time_zone,
                                        location=location, description=description, calendar_id=calendar_id,
                                        request_id=request_id, identity_guard=guard)

    return tools
