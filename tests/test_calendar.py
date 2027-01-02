"""Google Calendar provider, tool boundary, connection, and permission tests. All Google calls are faked."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging

import pytest
import requests
from fastmcp import Client, FastMCP
from googleapiclient.errors import HttpError
from httplib2 import Response as HttpResponse

from broker.calendar_tools import CalendarTools, register_calendar_tools
from broker.connections import CalendarConnection
from broker.grants import GrantError
from broker.integrations import calendar as calendar_module
from broker.integrations.calendar import (
    ACCOUNT_NAME, API_BASE, TOKEN_NAME, Calendar, CalendarError, event_body, event_id_for,
)
from broker.main import build_broker
from broker.policy_engine import PolicyEngine
from tests.test_github import MemoryStore, pending
from tests.test_github_permissions import github_selections
from tests.test_grants import setup as grant_setup
from tests.test_main import _cfg
from tests.test_permissions import selections, setup as permission_setup


class Request:
    def __init__(self, service, name, kwargs, result):
        self.service, self.name, self.kwargs, self.result = service, name, kwargs, result

    def execute(self):
        self.service.calls.append((self.name, self.kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Resource:
    def __init__(self, service, prefix):
        self.service, self.prefix = service, prefix

    def __getattr__(self, method):
        name = f'{self.prefix}.{method}'
        return lambda **kwargs: Request(self.service, name, kwargs, self.service.results.get(name, {}))


class FakeService:
    def __init__(self, **results):
        self.results = {key.replace('_', '.'): value for key, value in results.items()}
        self.calls = []

    def calendarList(self):
        return Resource(self, 'calendarList')

    def events(self):
        return Resource(self, 'events')

    def freebusy(self):
        return Resource(self, 'freebusy')


class Credentials:
    token = 'access-private'
    valid = True

    def __init__(self):
        self.refreshes = 0

    def refresh(self, request):
        self.refreshes += 1

    def to_json(self):
        return json.dumps({'refresh_token': 'refresh-private'})


class Response:
    def __init__(self, status=200, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


class Session:
    def __init__(self, responses=()):
        self.responses = list(responses)
        self.calls = []

    def patch(self, url, **kwargs):
        return self.post(url, method='patch', **kwargs)

    def delete(self, url, **kwargs):
        return self.post(url, method='delete', **kwargs)

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def provider(service=None, responses=(), store=None):
    service = service or FakeService()
    calendar = Calendar(store or MemoryStore(None), service_factory=lambda: service, session=Session(responses))
    calendar._credentials = Credentials()
    return calendar, service


EVENT = {'summary': 'Dentist', 'start': '2026-11-20T09:00:00-05:00', 'end': '2026-11-20T10:00:00-05:00'}


# Provider validation and reads.

def test_event_body_builds_exact_timed_and_all_day_bodies():
    assert event_body(**EVENT, time_zone='America/New_York', location='Main St', description='Line 1\nLine 2') == {
        'summary': 'Dentist', 'location': 'Main St', 'description': 'Line 1\nLine 2',
        'start': {'dateTime': '2026-11-20T09:00:00-05:00', 'timeZone': 'America/New_York'},
        'end': {'dateTime': '2026-11-20T10:00:00-05:00', 'timeZone': 'America/New_York'},
        'reminders': {'useDefault': False},
    }
    assert event_body(summary='Trip', start='2026-12-01', end='2026-12-04') == {
        'summary': 'Trip', 'start': {'date': '2026-12-01'}, 'end': {'date': '2026-12-04'},
        'reminders': {'useDefault': False},
    }


@pytest.mark.parametrize('changes', [
    {'summary': ''}, {'summary': 'Two\nlines'}, {'summary': 'x' * 1025},
    {'start': '2026-11-20T09:00:00'},  # no offset
    {'start': '2026-11-20T09:00:00-05:00:15'},  # RFC 3339 has no seconds in an offset
    {'end': '2026-11-20T08:00:00-05:00'},  # before start
    {'end': '2026-12-25T10:00:00-05:00'},  # longer than 31 days
    {'start': '2026-11-20', 'end': '2026-11-20'},  # exclusive end date
    {'start': '2026-11-20'},  # mixed date and time
    {'time_zone': 'Mars/Olympus'}, {'location': 'bad\x00'},
])
def test_event_body_rejects_invalid_requests(changes):
    with pytest.raises(CalendarError):
        event_body(**{**EVENT, **changes})


def test_event_id_is_stable_google_safe_and_scoped_to_agent():
    first = event_id_for('agent-a', 'request-1234567890')
    assert first == event_id_for('agent-a', 'request-1234567890')
    assert first != event_id_for('agent-b', 'request-1234567890')
    assert set(first) <= set('0123456789abcdefghijklmnopqrstuv') and 5 <= len(first) <= 1024


def test_reads_send_bounded_requests_and_return_safe_fields():
    service = FakeService(
        calendarList_list={'items': [{'id': 'me@example.test', 'summary': 'Me', 'primary': True,
                                      'accessRole': 'owner', 'timeZone': 'America/New_York', 'etag': 'x'}]},
        events_list={'timeZone': 'America/New_York', 'items': [
            {'id': 'e1', 'status': 'confirmed', 'summary': 'Standup', 'description': 'd' * 3000,
             'start': {'dateTime': '2026-11-20T09:00:00-05:00'}, 'end': {'dateTime': '2026-11-20T09:15:00-05:00'},
             'attendees': [{'email': 'a@example.test', 'responseStatus': 'accepted', 'comment': 'private'},
                           {'email': 'me@example.test', 'self': True, 'responseStatus': 'declined'}],
             'eventType': 'default',
             'conferenceData': {'secret': 'meeting-pin'}},
            {'id': 'gone', 'status': 'cancelled'},
        ]},
        freebusy_query={'calendars': {'primary': {'busy': [{'start': '2026-11-20T14:00:00Z', 'end': '2026-11-20T15:00:00Z'}]}}},
    )
    calendar, _ = provider(service)
    calendars = calendar.call('calendars', limit=10)
    assert calendars['calendars'] == [{'id': 'me@example.test', 'summary': 'Me', 'primary': True,
                                       'access_role': 'owner', 'time_zone': 'America/New_York'}]
    events = calendar.call('events', time_min='2026-11-20T00:00:00-05:00', time_max='2026-11-21T00:00:00-05:00', query='stand')
    assert [event['id'] for event in events['events']] == ['e1']
    assert len(events['events'][0]['description']) == 2000
    assert events['events'][0]['attendees'] == [{'email': 'a@example.test', 'responseStatus': 'accepted'},
                                                 {'email': 'me@example.test', 'responseStatus': 'declined'}]
    assert (events['events'][0]['my_response'], events['events'][0]['event_type']) == ('declined', 'default')
    assert 'meeting-pin' not in json.dumps(events)
    assert service.calls[1] == ('events.list', {
        'calendarId': 'primary', 'timeMin': '2026-11-20T05:00:00Z', 'timeMax': '2026-11-21T05:00:00Z',
        'singleEvents': True, 'orderBy': 'startTime', 'maxResults': 25, 'q': 'stand',
    })
    busy = calendar.call('freebusy', time_min='2026-11-20T00:00:00Z', time_max='2026-11-21T00:00:00Z')
    assert busy['calendars'] == {'primary': {'busy': [{'start': '2026-11-20T14:00:00Z', 'end': '2026-11-20T15:00:00Z'}]}}


@pytest.mark.parametrize('operation,arguments', [
    ('events', {'time_min': '2026-01-01T00:00:00Z', 'time_max': '2027-06-01T00:00:00Z'}),
    ('events', {'time_min': '2026-01-02T00:00:00Z', 'time_max': '2026-01-01T00:00:00Z'}),
    ('events', {'time_min': '2026-01-01', 'time_max': '2026-01-02'}),
    ('events', {'time_min': '2026-01-01T00:00:00Z', 'time_max': '2026-01-02T00:00:00Z', 'limit': 101}),
    ('events', {'time_min': '2026-01-01T00:00:00Z', 'time_max': '2026-01-02T00:00:00Z', 'calendar_id': 'a b'}),
    *(('events', {'time_min': '2026-01-01T00:00:00Z', 'time_max': '2026-01-02T00:00:00Z', 'calendar_id': name})
      for name in ('team1\ufe0f@example.test', 'te\u0430m@example.test', 'team\x7f@example.test')),
    ('freebusy', {'time_min': '2026-01-01T00:00:00Z', 'time_max': '2026-03-15T00:00:00Z'}),
    ('freebusy', {'time_min': '2026-01-01T00:00:00Z', 'time_max': '2026-01-02T00:00:00Z', 'calendar_ids': []}),
    ('calendars', {'limit': 0}),
    ('calendars', {'page_token': 'has space'}),
    ('delete_event', {}),
])
def test_invalid_reads_never_reach_google(operation, arguments):
    calendar, service = provider()
    with pytest.raises(CalendarError):
        calendar.call(operation, **arguments)
    assert service.calls == []


def test_read_guard_runs_after_validation_and_before_request():
    calendar, service = provider()

    class Revoked(Exception):
        pass

    def guard():
        raise Revoked
    with pytest.raises(Revoked):
        calendar.call('calendars', before_dispatch=guard)
    assert service.calls == []


def test_unconnected_calendar_is_actionable_and_suspended_provider_never_calls():
    with pytest.raises(CalendarError, match='not connected'):
        Calendar(MemoryStore(None)).call('calendars')
    calendar, service = provider()
    calendar._suspended = True
    with pytest.raises(CalendarError, match='not connected'):
        calendar.call('calendars')
    assert service.calls == []


def test_create_event_posts_once_with_fixed_id_and_no_invitations():
    calendar, _ = provider(responses=[Response(data={'id': 'abc', 'status': 'confirmed', 'summary': 'Dentist',
                                                     'htmlLink': 'https://calendar.google.com/event?eid=abc'})])
    body = event_body(**EVENT)
    result = calendar.call('create_event', calendar_id='me@example.test', event_id='abcdefv012', body=body)
    assert result['id'] == 'abc'
    (url, options), = calendar._session.calls
    assert url == f'{API_BASE}/calendars/me%40example.test/events'
    assert options['params'] == {'sendUpdates': 'none'}
    assert options['json'] == {**body, 'id': 'abcdefv012'}
    assert options['allow_redirects'] is False and options['timeout'] == 30
    assert calendar._credentials.refreshes == 1


@pytest.mark.parametrize('organizer, shown', [({'email': 'me@example.test', 'self': True}, None), ({'email': 'team@example.test'}, 'team@example.test'), ('odd', None)])
def test_a_created_event_does_not_tell_the_address_of_the_account(organizer, shown):
    calendar, _ = provider(responses=[Response(data={'id': 'abc', 'organizer': organizer})])
    assert calendar.call('create_event', calendar_id='primary', event_id='abcdefv012', body=event_body(**EVENT)).get('organizer') == shown


@pytest.mark.parametrize('response,message', [
    (Response(409), 'already exists'),
    (Response(401, {'error': 'access-private'}), 'Reconnect Google Calendar'),
    (Response(404), 'not found'),
    (Response(500, {'error': 'provider-detail'}), 'HTTP 500'),
    (requests.ConnectionError('socket detail'), 'could not be reached'),
])
def test_create_event_errors_are_safe_and_never_retried(response, message):
    calendar, _ = provider(responses=[response])
    with pytest.raises(CalendarError, match=message) as caught:
        calendar.call('create_event', calendar_id='primary', event_id='abcdefv012', body=event_body(**EVENT))
    assert 'detail' not in str(caught.value) and 'private' not in str(caught.value)
    assert len(calendar._session.calls) == 1


# Approval boundary.

def broker_tools(tmp_path, responses=(), service=None):
    broker = build_broker(_cfg(tmp_path), 'pw')
    broker.engine = PolicyEngine([{
        'name': 'calendar-all', 'agent': 'agent-a', 'credential': '*',
        'auto_approve': True, 'escalate': False,
    }])
    calendar, service = provider(service, responses, store=broker.store)
    broker.store.store(ACCOUNT_NAME, json.dumps({'email': 'owner@example.test'}))
    return broker, calendar, service, CalendarTools(broker, calendar)


REQUEST = {**EVENT, 'request_id': 'request-1234567890'}


@pytest.mark.asyncio
@pytest.mark.parametrize('approve', [True, False])
async def test_event_creation_always_requires_approval_and_freezes_exact_payload(tmp_path, approve):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created', 'summary': 'Dentist'})])
    event = dict(REQUEST, description='Bring forms')
    task = asyncio.create_task(tools.create_event('agent-a', **event))
    request = await pending(broker)
    assert request.credential == 'calendar:write'
    frozen = json.loads(request.details)
    assert frozen == {'account': 'owner@example.test', 'calendar_id': 'primary', 'event': {
        'summary': 'Dentist', 'description': 'Bring forms',
        'start': {'dateTime': '2026-11-20T09:00:00-05:00'}, 'end': {'dateTime': '2026-11-20T10:00:00-05:00'},
        'reminders': {'useDefault': False},
    }}
    assert calendar._session.calls == []
    event.update(summary='Changed while pending')
    broker.approvals.resolve(request, approve)
    result = await task
    assert result['ok'] is approve
    assert len(calendar._session.calls) == int(approve)
    if approve:
        sent = calendar._session.calls[0][1]['json']
        assert sent == {**frozen['event'], 'id': event_id_for('agent-a', 'request-1234567890')}
    assert 'Bring forms' not in open(broker.config.logs_path).read()


@pytest.mark.asyncio
async def test_expired_event_approval_never_dispatches(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    broker.config = dataclasses.replace(broker.config, escalation_timeout_seconds=0.01)
    result = await tools.create_event('agent-a', **REQUEST)
    assert result['ok'] is False and 'timed out' in result['reason']
    assert calendar._session.calls == []


@pytest.mark.asyncio
async def test_revoked_access_after_approval_never_dispatches(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    active = {'value': True}
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST, identity_guard=lambda: active['value']))
    request = await pending(broker)
    active['value'] = False
    broker.approvals.resolve(request, True)
    result = await task
    assert result['ok'] is False
    assert calendar._session.calls == []


@pytest.mark.asyncio
async def test_event_attempt_is_persisted_before_dispatch_and_duplicate_is_blocked(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [requests.Timeout('response lost')])
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result['ok'] is False and 'uncertain' in result['reason'].lower()
    again = await CalendarTools(broker, calendar).create_event('agent-a', **REQUEST)
    assert again['ok'] is False and 'already has an attempt' in again['reason']
    assert len(calendar._session.calls) == 1
    assert 'request-1234567890' not in json.dumps(broker.store.retrieve('__agentgate:calendar-attempts'))


@pytest.mark.asyncio
@pytest.mark.parametrize('changes', [{'request_id': 'short'}, {'request_id': 'bad id with spaces!!'},
                                     {'end': '2026-11-20T08:00:00-05:00'}, {'calendar_id': ''}])
async def test_invalid_event_requests_fail_before_approval(tmp_path, changes):
    broker, calendar, _, tools = broker_tools(tmp_path)
    result = await tools.create_event('agent-a', **{**REQUEST, **changes})
    assert result['ok'] is False
    assert broker.approvals.get_pending() is None


# Inviting guests.

GUESTS = ['sam@example.test', 'Kim.O+work@mail.example.test']


@pytest.mark.asyncio
@pytest.mark.parametrize('approve', [True, False])
async def test_guests_are_all_shown_and_exactly_those_are_emailed(tmp_path, approve):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created', 'summary': 'Dentist'})])
    guests = list(GUESTS)
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST, guests=guests))
    request = await pending(broker)
    frozen = json.loads(request.details)
    assert frozen['event']['attendees'] == [{'email': address} for address in GUESTS]
    assert calendar._session.calls == []
    guests.append('late@example.test')
    broker.approvals.resolve(request, approve)
    assert (await task)['ok'] is approve
    assert len(calendar._session.calls) == int(approve)
    if approve:
        (_, options), = calendar._session.calls
        assert options['params'] == {'sendUpdates': 'all'}
        assert options['json'] == {**frozen['event'], 'id': event_id_for('agent-a', 'request-1234567890')}
    assert 'sam@example.test' not in open(broker.config.logs_path).read()


@pytest.mark.asyncio
async def test_an_invitation_whose_reply_is_lost_is_not_sent_again(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [requests.Timeout('response lost')])
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST, guests=GUESTS))
    broker.approvals.resolve(await pending(broker), True)
    assert 'uncertain' in (await task)['reason']
    again = await tools.create_event('agent-a', **REQUEST, guests=['other@example.test'])
    assert not again['ok'] and len(calendar._session.calls) == 1 and broker.approvals.get_pending() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('values,words', [
    ({'guests': ['Sam <sam@example.test>']}, 'plain email'), ({'guests': ['sam@example.test, kim@example.test']}, 'plain email'),
    ({'guests': ['sam@example.test\n']}, 'plain email'), ({'guests': ['s\u0430m@example.test']}, 'plain email'),
    ({'guests': ['sam@localhost']}, 'plain email'), ({'guests': ['sam..b@example.test']}, 'plain email'), ({'guests': ['']}, 'plain email'),
    ({'guests': [None]}, 'plain email'), ({'guests': ['a' * 65 + '@example.test']}, 'plain email'),
    ({'guests': 'sam@example.test'}, 'at most 20'), ({'guests': [f'g{n}@example.test' for n in range(21)]}, 'at most 20'),
    ({'guests': ['sam@example.test', 'SAM@example.test']}, 'twice'),
    ({'guests': GUESTS, 'calendar_id': 'team@example.test'}, 'main calendar'),
])
async def test_guests_that_could_mislead_never_reach_google_or_the_owner(tmp_path, values, words):
    broker, calendar, _, tools = broker_tools(tmp_path)
    result = await tools.create_event('agent-a', **{**REQUEST, **values})
    assert not result['ok'] and words in result['reason']
    assert broker.approvals.get_pending() is None and calendar._session.calls == []


@pytest.mark.asyncio
async def test_no_guests_means_nobody_is_emailed(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST, guests=[], calendar_id='team@example.test'))
    request = await pending(broker)
    assert 'attendees' not in json.loads(request.details)['event']
    broker.approvals.resolve(request, True)
    assert (await task)['ok'] and calendar._session.calls[0][1]['params'] == {'sendUpdates': 'none'}


# Changing and cancelling.

STORED = {'id': 'event12345', 'etag': '"3181161784712000"', 'status': 'confirmed', 'summary': 'Dentist',
          'location': 'Main St', 'description': 'x' * 3000, 'organizer': {'email': 'owner@example.test', 'self': True},
          'start': {'dateTime': '2026-11-20T09:00:00-05:00'}, 'end': {'dateTime': '2026-11-20T10:00:00-05:00'},
          'hangoutLink': 'https://meet.example.test/private'}
CHANGE = {'event_id': 'event12345', 'request_id': 'request-1234567890'}
NOW = {**{key: STORED[key] for key in ('summary', 'start', 'end', 'location', 'description')}, 'video_call': True}


@pytest.mark.asyncio
@pytest.mark.parametrize('approve', [True, False])
async def test_a_change_shows_the_whole_event_and_sends_exactly_what_was_approved(tmp_path, approve):
    broker, calendar, service, tools = broker_tools(tmp_path, [Response(data=STORED)], FakeService(events_get=STORED))
    task = asyncio.create_task(tools.change_event('agent-a', **CHANGE, summary='Dentist, moved', start='2026-11-21',
                                                  end='2026-11-22', location=''))
    request = await pending(broker)
    change = {'summary': 'Dentist, moved', 'location': '',
              'start': {'date': '2026-11-21', 'dateTime': None, 'timeZone': None},
              'end': {'date': '2026-11-22', 'dateTime': None, 'timeZone': None}}
    assert request.credential == 'calendar:write'
    assert json.loads(request.details) == {'account': 'owner@example.test', 'calendar_id': 'primary', 'event_id': 'event12345',
                                           'change_event': {'now': NOW, 'change': change}}
    assert service.calls == [('events.get', {'calendarId': 'primary', 'eventId': 'event12345'})]
    assert calendar._session.calls == []
    broker.approvals.resolve(request, approve)
    result = await task
    assert result['ok'] is approve
    # An agent without permission to read the calendar must not learn what is in it.
    assert 'Main St' not in json.dumps(result) and 'xxx' not in json.dumps(result)
    assert 'Dentist' not in open(broker.config.logs_path).read()
    if not approve:
        assert calendar._session.calls == []
        return
    (url, options), = calendar._session.calls
    assert url == f'{API_BASE}/calendars/primary/events/event12345' and options['method'] == 'patch'
    assert options['json'] == change and options['params'] == {'sendUpdates': 'none'}
    assert options['headers']['If-Match'] == STORED['etag'] and options['allow_redirects'] is False
    again = await tools.cancel_event('agent-a', **CHANGE)
    assert again['ok'] is False and 'already has an attempt' in again['reason']


@pytest.mark.asyncio
async def test_a_cancellation_shows_the_event_and_is_sent_once(tmp_path):
    stored = {**STORED, 'recurringEventId': 'series12345', 'endTimeUnspecified': True,
              'attachments': [{'title': 'notes.pdf'}, {}], 'reminders': {'overrides': [{'method': 'popup', 'minutes': 10}]}}
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(204)], FakeService(events_get=stored))
    task = asyncio.create_task(tools.cancel_event('agent-a', **CHANGE))
    request = await pending(broker)
    assert json.loads(request.details)['cancel_event'] == {
        **NOW, 'one_of_a_series': True, 'end_time_unspecified': True, 'own_reminders': True, 'attachments': ['notes.pdf', 'Untitled']}
    broker.approvals.resolve(request, True)
    assert await task == {'ok': True, 'data': {'id': 'event12345', 'cancelled': True}}
    (_, options), = calendar._session.calls
    assert options['method'] == 'delete' and options['headers']['If-Match'] == STORED['etag'] and 'json' not in options


@pytest.mark.asyncio
@pytest.mark.parametrize('response,words,uncertain', [
    (Response(412), 'nothing was changed', False), (Response(410), 'nothing was changed', False),
    (Response(404), 'nothing was changed', False), (Response(500), 'HTTP 500', True),
    (Response(401), 'needs renewal', False), (Response(403), 'HTTP 403', False),
    (requests.Timeout('socket detail'), 'could not be reached', True)])
async def test_a_failed_change_says_whether_it_may_have_happened(tmp_path, response, words, uncertain):
    broker, calendar, _, tools = broker_tools(tmp_path, [response], FakeService(events_get=STORED))
    task = asyncio.create_task(tools.cancel_event('agent-a', **CHANGE))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result['ok'] is False and words in result['reason'] and 'detail' not in result['reason']
    assert ('uncertain' in result['reason']) is uncertain
    assert len(calendar._session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('stored,words', [
    ({'attendees': [{'email': 'guest@example.test'}]}, 'other people'),
    ({'attendees': [{'email': 'owner@example.test', 'self': True}, {'email': 'guest@example.test'}]}, 'other people'),
    ({'attendeesOmitted': True}, 'other people'), ({'attendees': 'odd'}, 'other people'),
    ({'organizer': {'email': 'boss@example.test'}}, 'other people'),
    ({'recurrence': ['RRULE:FREQ=DAILY']}, 'repeating series'),
    ({'eventType': 'birthday'}, 'ordinary events'), ({'status': 'cancelled'}, 'already cancelled'),
    ({'etag': None}, 'unexpected')])
async def test_events_that_reach_further_than_one_date_of_ones_own_are_refused(tmp_path, stored, words):
    broker, calendar, _, tools = broker_tools(tmp_path, service=FakeService(events_get={**STORED, **stored}))
    for ask in (tools.cancel_event('agent-a', **CHANGE), tools.change_event('agent-a', **CHANGE, summary='New')):
        result = await ask
        assert result['ok'] is False and words in result['reason'] and 'guest' not in result['reason']
    assert broker.approvals.get_pending() is None and calendar._session.calls == []


# Answering invitations.

ME = {'email': 'alias@example.test', 'self': True, 'responseStatus': 'needsAction', 'comment': 'Late', 'optional': True}
INVITED = {**STORED, 'organizer': {'email': 'boss@example.test', 'displayName': 'The Boss'},
           'attendees': [{'email': 'guest@example.test', 'responseStatus': 'accepted'}, ME]}
ANSWER = {'event_id': 'event12345', 'answer': 'accepted', 'request_id': 'request-1234567890'}
ANSWERED = {**INVITED, 'attendees': [{**ME, 'responseStatus': 'accepted'}]}


@pytest.mark.asyncio
@pytest.mark.parametrize('approve', [True, False])
async def test_an_answer_shows_the_invitation_and_sends_only_the_owners_own_entry(tmp_path, approve):
    broker, calendar, service, tools = broker_tools(tmp_path, [Response(data=ANSWERED)], FakeService(events_get=INVITED))
    task = asyncio.create_task(tools.answer_event('agent-a', **ANSWER))
    request = await pending(broker)
    mine = {key: ME[key] for key in ('email', 'comment', 'optional')}
    assert request.credential == 'calendar:write'
    assert json.loads(request.details) == {
        'account': 'owner@example.test', 'calendar_id': 'primary', 'event_id': 'event12345',
        'answer_event': {'now': {**NOW, 'organizer': 'boss@example.test', 'organizer_name': 'The Boss', 'guests': 2},
                         'attendee': mine, 'answered': 'needsAction', 'answer': 'accepted'}}
    assert calendar._session.calls == []
    broker.approvals.resolve(request, approve)
    result = await task
    assert 'boss' not in json.dumps(result) and 'Dentist' not in json.dumps(result)
    if not approve:
        assert result['ok'] is False and calendar._session.calls == []
        return
    assert result == {'ok': True, 'data': {'id': 'event12345', 'answer': 'accepted'}}
    (url, options), = calendar._session.calls
    assert url == f'{API_BASE}/calendars/primary/events/event12345' and options['method'] == 'patch'
    assert options['json'] == {'attendeesOmitted': True, 'attendees': [{**mine, 'responseStatus': 'accepted'}]}
    assert options['params'] == {'sendUpdates': 'externalOnly'} and options['headers']['If-Match'] == STORED['etag']
    again = await tools.answer_event('agent-a', **ANSWER)
    assert again['ok'] is False and 'already has an attempt' in again['reason']


@pytest.mark.asyncio
@pytest.mark.parametrize('stored,words', [
    ({'attendees': [{'email': 'group@example.test'}]}, 'not on the guest list'), ({'attendees': 'odd'}, 'not on the guest list'),
    ({'attendees': [ME, ME]}, 'not on the guest list'), ({'attendees': [{'self': True}]}, 'not on the guest list'),
    ({'organizer': {'email': 'owner@example.test', 'self': True}}, 'not an invitation'),
    ({'privateCopy': True}, 'private copy'), ({'organizer': None}, 'not an invitation'), ({'organizer': {'displayName': 'Boss'}}, 'does not say who'),
    ({'recurrence': ['RRULE:FREQ=DAILY']}, 'repeating series'), ({'status': 'cancelled'}, 'already cancelled'),
    ({'eventType': 'focusTime'}, 'ordinary events'), ({'etag': None}, 'unexpected')])
async def test_what_is_not_an_open_invitation_to_the_owner_is_refused(tmp_path, stored, words):
    broker, calendar, _, tools = broker_tools(tmp_path, service=FakeService(events_get={**INVITED, **stored}))
    result = await asyncio.wait_for(tools.answer_event('agent-a', **ANSWER), 5)
    assert result['ok'] is False and words in result['reason'] and 'example.test' not in result['reason']
    assert broker.approvals.get_pending() is None and calendar._session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('answer', ['accepted', 'declined', 'tentative'])
async def test_an_agent_that_may_not_read_cannot_find_out_the_answer_already_given(tmp_path, answer):
    stored = {**INVITED, 'attendees': [{**ME, 'responseStatus': 'accepted'}]}
    broker, calendar, _, tools = broker_tools(tmp_path, service=FakeService(events_get=stored))
    broker.engine = PolicyEngine([{'name': 'deny', 'agent': 'agent-a', 'credential': 'calendar:read',
                                   'auto_approve': False, 'escalate': False}])
    task = asyncio.create_task(tools.answer_event('agent-a', **{**ANSWER, 'answer': answer}))
    request = await pending(broker)
    assert json.loads(request.details)['answer_event']['answered'] == 'accepted'  # only the owner is told
    broker.approvals.resolve(request, False)
    assert await task == {'ok': False, 'reason': 'Answer denied or approval timed out.'}
    assert calendar._session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('values', [{'answer': 'needsAction'}, {'answer': ''}, {'event_id': '../x'}, {'request_id': 'short'}])
async def test_an_invalid_answer_never_reaches_google_or_the_owner(tmp_path, values):
    broker, _, service, tools = broker_tools(tmp_path, service=FakeService(events_get=INVITED))
    assert (await tools.answer_event('agent-a', **{**ANSWER, **values}))['ok'] is False
    assert service.calls == [] and broker.approvals.get_pending() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('response,words,uncertain', [
    (Response(data=INVITED), 'did not confirm', True), (Response(500), 'HTTP 500', True),
    (Response(412), 'nothing was changed', False)])
async def test_an_answer_google_does_not_confirm_is_not_reported_as_given(tmp_path, response, words, uncertain):
    broker, calendar, _, tools = broker_tools(tmp_path, [response], FakeService(events_get=INVITED))
    task = asyncio.create_task(tools.answer_event('agent-a', **ANSWER))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result['ok'] is False and words in result['reason'] and ('uncertain' in result['reason']) is uncertain
    assert len(calendar._session.calls) == 1
    assert json.loads(open(broker.config.logs_path).read().splitlines()[-1])['decision'] == ('uncertain' if uncertain else 'failed')


@pytest.mark.asyncio
@pytest.mark.parametrize('hidden', [{'guestsCanSeeOtherGuests': False}, {'attendeesOmitted': True}])
async def test_a_guest_list_that_may_be_incomplete_is_not_counted(tmp_path, hidden):
    broker, _, _, tools = broker_tools(tmp_path, service=FakeService(events_get={**INVITED, 'attendees': [ME], **hidden}))
    task = asyncio.create_task(tools.answer_event('agent-a', **ANSWER))
    request = await pending(broker)
    assert 'guests' not in json.loads(request.details)['answer_event']['now']
    broker.approvals.resolve(request, False)
    await task


@pytest.mark.asyncio
async def test_an_invitation_that_changes_while_the_owner_decides_is_not_answered(tmp_path):
    broker, calendar, service, tools = broker_tools(tmp_path, service=FakeService(events_get=INVITED))
    task = asyncio.create_task(tools.answer_event('agent-a', **ANSWER))
    request = await pending(broker)
    service.results['events.get'] = {**INVITED, 'etag': '"another"'}
    broker.approvals.resolve(request, True)
    result = await task
    assert result['ok'] is False and 'nothing was changed' in result['reason'] and calendar._session.calls == []


@pytest.mark.asyncio
async def test_an_agent_that_may_not_write_cannot_look_an_event_up(tmp_path):
    broker, _, service, tools = broker_tools(tmp_path, service=FakeService(events_get=STORED))
    broker.engine = PolicyEngine([{'name': 'deny', 'agent': 'agent-a', 'credential': 'calendar:write',
                                   'auto_approve': False, 'escalate': False}])
    assert (await tools.cancel_event('agent-a', **CHANGE))['ok'] is False
    assert (await tools.change_event('agent-a', **CHANGE, summary='New', identity_guard=lambda: False))['ok'] is False
    assert (await tools.answer_event('agent-a', **ANSWER))['ok'] is False
    assert service.calls == [] and broker.approvals.get_pending() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('later,words', [({**STORED, 'etag': '"another"'}, 'nothing was changed'), ({}, 'nothing was changed'),
                                         (HttpError(HttpResponse({'status': 404}), b'{}'), 'event was not found')])
async def test_an_event_edited_while_the_owner_decides_is_left_alone(tmp_path, later, words):
    broker, calendar, service, tools = broker_tools(tmp_path, service=FakeService(events_get=STORED))
    for ask in (tools.cancel_event, lambda *a, **k: tools.change_event(*a, **k, summary='New')):
        service.results['events.get'] = STORED
        task = asyncio.create_task(ask('agent-a', **CHANGE))
        request = await pending(broker)
        service.results['events.get'] = later
        broker.approvals.resolve(request, True)
        result = await task
        assert result['ok'] is False and words in result['reason'] and 'uncertain' not in result['reason']
    assert calendar._session.calls == []


@pytest.mark.asyncio
async def test_an_event_without_an_end_time_cannot_be_moved(tmp_path):
    stored = {**STORED, 'endTimeUnspecified': True}
    broker, calendar, _, tools = broker_tools(tmp_path, service=FakeService(events_get=stored))
    result = await tools.change_event('agent-a', **CHANGE, start='2027-01-06T14:00:00-05:00', end='2027-01-06T15:00:00-05:00')
    assert result['ok'] is False and 'no end time' in result['reason']
    assert broker.approvals.get_pending() is None and calendar._session.calls == []
    task = asyncio.create_task(tools.change_event('agent-a', **CHANGE, summary='New'))  # its other details can change
    broker.approvals.resolve(await pending(broker), False)
    assert (await task)['ok'] is False


@pytest.mark.asyncio
async def test_access_that_ends_after_approval_stops_the_second_look_too(tmp_path):
    broker, calendar, service, tools = broker_tools(tmp_path, [Response(204)], FakeService(events_get=STORED))
    active = {'value': True}
    calendar._credentials.refresh = lambda request: active.update(value=False)  # access ends while the sign-in is renewed
    task = asyncio.create_task(tools.cancel_event('agent-a', **CHANGE, identity_guard=lambda: active['value']))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result['ok'] is False and 'no longer active' in result['reason']
    assert len(service.calls) == 1 and calendar._session.calls == []


@pytest.mark.asyncio
async def test_a_reconnect_while_a_change_waits_stops_it(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(204)], FakeService(events_get=STORED))
    task = asyncio.create_task(tools.cancel_event('agent-a', **CHANGE))
    request = await pending(broker)
    calendar._connection_generation += 1
    broker.approvals.resolve(request, True)
    assert (await task)['ok'] is False and calendar._session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('values', [{}, {'summary': ' '}, {'start': '2026-11-20'}, {'time_zone': 'America/New_York'},
                                    {'start': '2026-11-20', 'end': '2026-11-20'}, {'event_id': '../x', 'summary': 'New'},
                                    {'request_id': 'short', 'summary': 'New'}, {'calendar_id': '', 'summary': 'New'}])
async def test_invalid_changes_never_reach_google_or_the_owner(tmp_path, values):
    broker, _, service, tools = broker_tools(tmp_path, service=FakeService(events_get=STORED))
    assert (await tools.change_event('agent-a', **{**CHANGE, **values}))['ok'] is False
    assert service.calls == [] and broker.approvals.get_pending() is None


@pytest.mark.asyncio
async def test_denied_read_never_reaches_google(tmp_path):
    broker, _, service, tools = broker_tools(tmp_path)
    broker.engine = PolicyEngine([{'name': 'deny', 'agent': 'agent-a', 'credential': 'calendar:read',
                                   'auto_approve': False, 'escalate': False}])
    result = await tools.execute('agent-a', 'calendar:read', 'calendars')
    assert result['ok'] is False
    assert service.calls == []


@pytest.mark.asyncio
async def test_registration_requires_identity_and_uses_server_resolved_agent(tmp_path):
    broker, _, service, tools = broker_tools(tmp_path, service=FakeService(calendarList_list={'items': []}))
    with pytest.raises(ValueError):
        register_calendar_tools(FastMCP('no identity'), broker, tools=tools)
    mcp = FastMCP('Calendar tool test')
    register_calendar_tools(mcp, broker, tools=tools, identity_resolver=lambda _supplied: ('agent-a', lambda: True))
    async with Client(mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
        result = (await client.call_tool('calendar.calendars', {'agent': 'attacker', 'limit': 5})).data
    assert {'calendar.calendars', 'calendar.events', 'calendar.freebusy', 'calendar.create_event',
            'calendar.change_event', 'calendar.cancel_event', 'calendar.answer_invitation'} <= names
    assert result['ok'] is True
    assert service.calls == [('calendarList.list', {'maxResults': 5})]


# Connection, permissions, and grants.

class AccountService(FakeService):
    def __init__(self):
        super().__init__(calendarList_get={'id': 'owner@example.test'})


def test_connection_info_caches_account_and_disconnect_removes_credentials(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    service = AccountService()
    calendar = Calendar(broker.store, service_factory=lambda: service)
    broker.store.store(TOKEN_NAME, '{"refresh_token":"refresh-private"}')
    connection = CalendarConnection(broker, calendar, 'oauth-client.json')
    info = connection.info()
    assert info == {'service': 'calendar', 'status': 'connected',
                    'account': {'email': 'owner@example.test'}, 'reconnecting': False}
    assert 'refresh-private' not in json.dumps(info)
    connection.disconnect()
    assert TOKEN_NAME not in broker.store.list_names()
    assert ACCOUNT_NAME not in broker.store.list_names()
    with pytest.raises(CalendarError, match='not connected'):
        calendar.call('calendars')


@pytest.mark.asyncio
async def test_calendar_reconnect_uses_calendar_oauth_and_keeps_gmail_token(tmp_path, monkeypatch):
    from broker.integrations.gmail import TOKEN_NAME as GMAIL_TOKEN
    broker = build_broker(_cfg(tmp_path), 'pw')
    broker.store.store(GMAIL_TOKEN, '{"refresh_token":"gmail-private"}')
    calendar = Calendar(broker.store, service_factory=AccountService)
    connection = CalendarConnection(broker, calendar, 'oauth-client.json')

    def fake_connect(client_file, capture_store):
        capture_store.store(TOKEN_NAME, '{"refresh_token":"calendar-new"}')
        return 'owner@example.test'
    monkeypatch.setattr(calendar_module, 'connect', fake_connect)
    connection.begin_reconnect()
    async with asyncio.timeout(2):
        while connection.reconnect_status()['active']:
            await asyncio.sleep(0.01)
    assert connection.reconnect_status()['state'] == 'completed'
    assert json.loads(broker.store.retrieve(TOKEN_NAME)) == {'refresh_token': 'calendar-new'}
    assert json.loads(broker.store.retrieve(GMAIL_TOKEN)) == {'refresh_token': 'gmail-private'}
    assert json.loads(broker.store.retrieve(ACCOUNT_NAME)) == {'email': 'owner@example.test'}


def test_calendar_permissions_are_scoped_and_writes_cannot_be_auto_allowed(tmp_path):
    broker, _, _, _, permissions = permission_setup(tmp_path)
    permissions.save('local-agent', selections(), permissions.view('local-agent')['revision'])
    permissions.save('local-agent', github_selections(), permissions.view('local-agent', 'github')['revision'], service='github')
    view = permissions.view('local-agent', service='calendar')
    assert view['permissions'] == {'calendar:read': 'ask', 'calendar:write': 'ask'}
    with pytest.raises(ValueError):
        permissions.save('local-agent', {'calendar:read': 'allow', 'calendar:write': 'allow'},
                         view['revision'], service='calendar')
    saved = permissions.save('local-agent', {'calendar:read': 'allow', 'calendar:write': 'ask'},
                             view['revision'], service='calendar')
    assert saved['permissions'] == {'calendar:read': 'allow', 'calendar:write': 'ask'}
    assert broker.engine.evaluate('local-agent', 'calendar:read').auto_approve is True
    assert broker.engine.evaluate('local-agent', 'gmail:read').auto_approve is True
    assert broker.engine.evaluate('local-agent', 'github:read').auto_approve is True


def test_calendar_grants_allow_reads_and_only_ask_for_writes(tmp_path):
    _, _, grants = grant_setup(tmp_path)
    assert grants.create('worker', 'calendar:read', 'allow', 5)['resource'] == 'calendar:read'
    assert grants.create('worker', 'calendar:write', 'ask', 5)['permission'] == 'ask'
    with pytest.raises(GrantError):
        grants.create('worker', 'calendar:write', 'allow', 5)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['revoke', 'disconnect'])
async def test_access_change_during_ledger_write_stops_dispatch(tmp_path, change):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    active = {'value': True}
    store = broker.store.store

    def slow_store(name, value):
        store(name, value)
        if name == '__agentgate:calendar-attempts':
            if change == 'revoke':
                active['value'] = False
            else:
                calendar._suspended = True
    broker.store.store = slow_store
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST, identity_guard=lambda: active['value']))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result['ok'] is False
    assert calendar._session.calls == []
    again = await tools.create_event('agent-a', **REQUEST)
    assert again['ok'] is False and 'already has an attempt' in again['reason']


# Review regressions: account binding, late reads, free/busy gaps, OAuth logging.

@pytest.mark.asyncio
async def test_event_creation_requires_a_known_connected_account(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    broker.store.update({}, delete=(ACCOUNT_NAME,))
    result = await tools.create_event('agent-a', **REQUEST)
    assert result['ok'] is False and 'not connected' in result['reason']
    assert broker.approvals.get_pending() is None and calendar._session.calls == []


@pytest.mark.asyncio
async def test_approval_never_crosses_an_account_switch(tmp_path, monkeypatch):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    connection = CalendarConnection(broker, calendar, 'oauth-client.json')

    def fake_connect(client_file, capture_store):
        capture_store.store(TOKEN_NAME, '{"refresh_token":"other-account"}')
        return 'other@example.test'
    monkeypatch.setattr(calendar_module, 'connect', fake_connect)
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST))
    request = await pending(broker)
    assert json.loads(request.details)['account'] == 'owner@example.test'
    # The account switches after the approval card was shown but before the
    # operator answers; the old approval must not reach the new account.
    async with asyncio.timeout(2):
        await connection._reconnect(connection._generation, connection._job_generation)
    broker.approvals.resolve(request, True)
    result = await task
    assert result['ok'] is False
    assert calendar._session.calls == []


@pytest.mark.asyncio
async def test_generation_change_after_approval_stops_dispatch(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST))
    request = await pending(broker)
    # Simulate a commit that lands between approval and dispatch without a
    # broker revision change.
    calendar._connection_generation += 1
    broker.approvals.resolve(request, True)
    result = await task
    assert result['ok'] is False
    assert calendar._session.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['revoke', 'disconnect'])
async def test_read_completed_after_access_change_returns_no_data(tmp_path, change):
    active = {'value': True}
    broker = None

    class LateService(FakeService):
        def calendarList(self):
            outer = self

            class Calls:
                def list(self, **kwargs):
                    class Request:
                        def execute(self_inner):
                            # Access changes while the provider request is in flight.
                            if change == 'revoke':
                                active['value'] = False
                            else:
                                CalendarConnection(broker, calendar, 'oauth-client.json').disconnect()
                            return {'items': [{'id': 'secret-calendar@example.test'}]}
                    outer.calls.append(('calendarList.list', kwargs))
                    return Request()
            return Calls()
    broker, calendar, service, tools = broker_tools(tmp_path, service=LateService())
    result = await tools.execute('agent-a', 'calendar:read', 'calendars', identity_guard=lambda: active['value'])
    assert result['ok'] is False
    assert 'secret-calendar' not in json.dumps(result)
    assert service.calls


def test_freebusy_missing_or_malformed_entries_are_unknown_not_free():
    service = FakeService(freebusy_query={
        'calendars': {'ok@example.test': {'busy': []}, 'bad@example.test': {'busy': 'nope'}},
        'groups': {'team@example.test': {'calendars': ['a@example.test']}},
    })
    service.results['freebusy.query']['calendars'].update({
        'empty@example.test': {}, 'null@example.test': {'busy': [None]},
        'partial@example.test': {'busy': [{'start': '2026-11-20T10:00:00Z', 'end': '2026-11-20T11:00:00Z'},
                                          {'start': '2026-11-20T12:00:00Z'}]},
    })
    service.results['freebusy.query']['calendars'].update({
        'blank@example.test': {'busy': [{'start': '', 'end': ''}]},
        'garbage@example.test': {'busy': [{'start': 'soon', 'end': 'later'}]},
        'naive@example.test': {'busy': [{'start': '2026-11-20T10:00:00', 'end': '2026-11-20T11:00:00'}]},
        'reversed@example.test': {'busy': [{'start': '2026-11-20T11:00:00Z', 'end': '2026-11-20T10:00:00Z'}]},
        'week@example.test': {'busy': [{'start': '2026-W47-5T10:00:00Z', 'end': '2026-W47-5T11:00:00Z'}]},
    })
    calendar, _ = provider(service)
    ids = ['ok@example.test', 'bad@example.test', 'team@example.test', 'gone@example.test',
           'empty@example.test', 'null@example.test', 'partial@example.test', 'blank@example.test',
           'garbage@example.test', 'naive@example.test', 'reversed@example.test', 'week@example.test']
    result = calendar.call('freebusy', time_min='2026-11-20T09:00:00Z', time_max='2026-11-20T18:00:00Z',
                           calendar_ids=ids)
    assert result['calendars']['ok@example.test'] == {'busy': []}
    for value in ids[1:]:
        assert result['calendars'][value]['busy'] == []
        assert 'not available' in result['calendars'][value]['error']


@pytest.mark.parametrize('module', ['calendar', 'gmail'])
@pytest.mark.parametrize('level', [logging.DEBUG, logging.INFO])
def test_oauth_sign_in_never_logs_codes_or_tokens(monkeypatch, caplog, module, level):
    import importlib
    target = importlib.import_module(f'broker.integrations.{module}')
    secret = 'code=SYNTHETIC-OAUTH-CODE&state=SYNTHETIC-STATE access_token=SYNTHETIC-TOKEN'

    class Flow:
        def run_local_server(self, **kwargs):
            for name in ('google_auth_oauthlib.flow', 'requests_oauthlib.oauth2_session', 'oauthlib.oauth2',
                         'urllib3.connectionpool', 'google.auth.transport'):
                logging.getLogger(name).debug('GET /?%s', secret)
                logging.getLogger(name).info('GET /?%s', secret)
            raise RuntimeError('stop after sign-in')
    monkeypatch.setattr(target.InstalledAppFlow, 'from_client_secrets_file', lambda *a, **k: Flow())
    caplog.set_level(level)
    with pytest.raises(RuntimeError):
        target.connect('oauth-client.json', None)
    assert 'SYNTHETIC' not in caplog.text
    # Levels are restored after sign-in.
    logging.getLogger('google_auth_oauthlib').info('after %s', 'visible')
    assert 'after visible' in caplog.text


@pytest.mark.asyncio
async def test_generation_change_after_authorization_stops_dispatch(tmp_path):
    broker, calendar, _, tools = broker_tools(tmp_path, [Response(data={'id': 'created'})])
    revision = broker.policy_revision
    refresh = calendar._credentials.refresh

    def refresh_then_switch(request):
        # Authorization has finished; the account switches inside the provider
        # call, just before dispatch, without any policy revision change.
        refresh(request)
        calendar._connection_generation += 1
    calendar._credentials.refresh = refresh_then_switch
    task = asyncio.create_task(tools.create_event('agent-a', **REQUEST))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result['ok'] is False and broker.policy_revision == revision
    assert calendar._session.calls == []


def test_real_oauth_callback_handler_is_quiet_even_with_explicit_levels(caplog):
    from google_auth_oauthlib import flow as flow_module
    from broker.integrations.oauth_logging import quiet_oauth_logs
    line = '"GET /?code=SYNTHETIC-CODE&state=SYNTHETIC-STATE HTTP/1.1" 200 -'
    child = logging.getLogger('google_auth_oauthlib.flow')
    previous = child.level
    child.setLevel(logging.INFO)
    try:
        caplog.set_level(logging.DEBUG)
        handler = flow_module._WSGIRequestHandler.__new__(flow_module._WSGIRequestHandler)
        with quiet_oauth_logs():
            with quiet_oauth_logs():  # overlapping sign-ins
                handler.log_message('%s', line)
            handler.log_message('%s', line)
        assert 'SYNTHETIC' not in caplog.text
        assert child.level == logging.INFO
        handler.log_message('%s', 'after sign-in')
        assert 'after sign-in' in caplog.text
    finally:
        child.setLevel(previous)


def test_oauth_logger_lowered_during_sign_in_still_cannot_emit(caplog):
    from broker.integrations.oauth_logging import quiet_oauth_logs
    caplog.set_level(logging.DEBUG)
    with quiet_oauth_logs():
        # Something reconfigures a library logger while sign-in is running.
        child = logging.getLogger('oauthlib.oauth2.rfc6749.late')
        child.setLevel(logging.DEBUG)
        child.debug('GET /?code=%s', 'SYNTHETIC-LATE-CODE')
        child.warning('still visible %s', 'warning')
    assert 'SYNTHETIC-LATE-CODE' not in caplog.text
    assert 'still visible warning' in caplog.text
    child.debug('after %s', 'restored')
    assert 'after restored' in caplog.text


def test_freebusy_keeps_valid_sub_microsecond_interval_busy():
    interval = {'start': '2026-11-20T10:00:00.0000001Z', 'end': '2026-11-20T10:00:00.0000002Z'}
    service = FakeService(freebusy_query={'calendars': {'primary': {'busy': [interval]}}})
    calendar, _ = provider(service)
    result = calendar.call('freebusy', time_min='2026-11-20T09:00:00Z', time_max='2026-11-20T18:00:00Z')
    assert result['calendars']['primary'] == {'busy': [interval]}
