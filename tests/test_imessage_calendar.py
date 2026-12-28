"""Calendar questions in the iMessage assistant, with a fixed clock and a fake calendar."""
import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from broker.calendar_tools import CalendarTools
from broker.imessage_agent import INACTIVE_MESSAGE, MessageAgent, _calendar_plan
from broker.policy_engine import PolicyEngine
from tests.test_gmail import make_tools
from tests.test_imessage_agent import Model, Tools

ZONE = ZoneInfo('America/New_York')
NOW = dt.datetime(2026, 12, 30, 23, 30, tzinfo=ZONE)  # a Wednesday, already Thursday in UTC
REFUSED = {'action': 'unsupported', 'query': '', 'message_id': '', 'owner': '', 'repo': '', 'path': '', 'ref': ''}


def timed(title, start, end):
    return {'id': 'e', 'summary': title, 'start': {'dateTime': start}, 'end': {'dateTime': end}}


def all_day(title, start, end):
    return {'id': 'e', 'summary': title, 'start': {'date': start}, 'end': {'date': end}}


class CalendarStub:
    def __init__(self, events=(), more=None, ok=True):
        self.events, self.more, self.ok, self.calls = list(events), more, ok, []

    async def execute(self, agent, resource, operation, *, identity_guard, **arguments):
        self.calls.append((agent, resource, operation, arguments))
        if not self.ok:
            return {'ok': False, 'reason': 'denied'}
        return {'ok': True, 'data': {'events': self.events, 'next_page_token': self.more}}


def assistant(calendar, model=None, now=NOW):
    model = model or Model('unsupported')
    return MessageAgent(None, Tools(), Tools(), model, clock=lambda: now, zone=ZONE, calendar_tools=calendar), model


async def ask(calendar, text, **kwargs):
    agent, model = assistant(calendar, **kwargs)
    return await agent.reply('reader', lambda: True, text), model


@pytest.mark.parametrize('prompt, when', [
    ("what's on my calendar today", 'today'), ('What’s on my calendar tomorrow?', 'tomorrow'),
    ('whats on my calendar', 'today'), ('what is my schedule for Friday?', 'friday'),
    ('show me my calendar', 'today'), ('check my schedule for next  week', 'next week'),
    ('what do I have tomorrow?', 'tomorrow'), ('do I have any meetings on Monday', 'monday'),
    ('do i have anything on my calendar this week?', 'this week'), ('how many meetings do I have today', 'today'),
    ('what meetings do I have scheduled for tomorrow', 'tomorrow'), ('hey can you list my events this week please', None),
    ('hey, can you list my events this week', 'this week'), ('my calendar tomorrow', 'tomorrow'),
    ('what does my schedule look like next week?', 'next week'), ('my google calendar today', 'today'),
])
def test_plain_calendar_questions_are_recognised_from_the_text(prompt, when):
    plan = _calendar_plan(prompt, REFUSED)
    assert plan == (REFUSED if when is None else {**REFUSED, 'action': 'calendar_events', 'query': when})


@pytest.mark.parametrize('prompt', [
    'clear my calendar tomorrow', 'add lunch to my calendar tomorrow', 'cancel my meetings today',
    'show my calendar tomorrow and cancel everything', "what's on Taylor's calendar today", 'email my schedule to Taylor',
    'what do I have', 'my meetings', 'the calendar', 'search my email for my calendar', 'today', 'tell me about Monday',
    "what's on my calendar on January 4", 'move my Friday meeting to Monday', 'what is on my mind today',
])
def test_anything_else_keeps_the_model_plan(prompt):
    assert _calendar_plan(prompt, REFUSED) is REFUSED


@pytest.mark.parametrize('when, first, last', [
    ('today', '2026-12-30', '2026-12-31'), ('tomorrow', '2026-12-31', '2027-01-01'),
    ('on wednesday', '2026-12-30', '2026-12-31'), ('on tuesday', '2027-01-05', '2027-01-06'),
    ('this week', '2026-12-30', '2027-01-04'), ('next week', '2027-01-04', '2027-01-11'),
])
async def test_the_days_asked_for_are_local_days(when, first, last):
    calendar = CalendarStub()
    reply, _ = await ask(calendar, f"what's on my calendar {when}?")
    (agent, resource, operation, arguments), = calendar.calls
    assert (agent, resource, operation) == ('reader', 'calendar:read', 'events')
    bounds = [dt.datetime.fromisoformat(arguments[key]).astimezone(ZONE).isoformat() for key in ('time_min', 'time_max')]
    assert bounds == [f'{first}T00:00:00-05:00', f'{last}T00:00:00-05:00'] and arguments['limit'] == 20
    assert reply.startswith('Nothing on your main Google calendar for ')


async def test_a_day_that_is_not_24_hours_long():
    calendar = CalendarStub()
    await ask(calendar, 'my calendar today', now=dt.datetime(2026, 11, 1, 12, tzinfo=ZONE))
    start, end = (dt.datetime.fromisoformat(calendar.calls[0][3][key]) for key in ('time_min', 'time_max'))
    assert end - start == dt.timedelta(hours=25)


async def test_events_are_listed_in_local_time_without_the_model():
    calendar = CalendarStub([
        timed('Dentist', '2026-12-31T19:00:00Z', '2026-12-31T20:30:00Z'),
        timed('Late\nshow\u2028x', '2026-12-31T23:00:00-05:00', '2027-01-01T01:00:00-05:00'),
        timed('Night shift', '2026-12-30T22:00:00-05:00', '2026-12-31T06:00:00-05:00'),
        all_day('Holiday', '2026-12-31', '2027-01-02'), all_day('Yesterday only', '2026-12-30', '2026-12-31'),
        {'id': 'x', 'start': {'dateTime': '2026-12-31T12:00:00-05:00'}, 'end': {'dateTime': '2026-12-31T12:15:00-05:00'}},
    ])
    reply, model = await ask(calendar, 'What do I have tomorrow?')
    assert reply.splitlines() == [
        'Your main Google calendar for Thu, Dec 31:',
        '- All day: Holiday (through Fri, Jan 1)',
        '- Wed, Dec 30 10:00 PM to Thu, Dec 31 6:00 AM: Night shift',
        '- 12:00 PM to 12:15 PM: (no title)',
        '- 2:00 PM to 3:30 PM: Dentist',
        '- 11:00 PM to Fri, Jan 1 1:00 AM: Late show x',
    ]
    assert model.contexts == []


async def test_a_week_is_grouped_by_day_and_says_when_there_is_more():
    reply, _ = await ask(CalendarStub([timed('B', '2027-01-05T09:00:00-05:00', '2027-01-05T10:00:00-05:00'),
                                       timed('A', '2027-01-04T09:00:00-05:00', '2027-01-04T10:00:00-05:00')], more='next'),
                         'show my schedule next week')
    assert reply.splitlines() == [
        'Your main Google calendar for Mon, Jan 4 to Sun, Jan 10 (first 2 only, there are more):',
        'Mon, Jan 4', '- 9:00 AM to 10:00 AM: A', 'Tue, Jan 5', '- 9:00 AM to 10:00 AM: B']


async def test_a_long_day_fits_one_text_and_shows_it_was_cut():
    events = [timed('Meeting ' + 'x' * 100, '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00')] * 20
    reply, _ = await ask(CalendarStub(events), 'my calendar')
    assert len(reply) <= 1200 and reply.endswith('\n…')


@pytest.mark.parametrize('calendar', [
    CalendarStub(ok=False), None,
    CalendarStub([timed('Fine', '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00'), {'id': 'x', 'start': {}, 'end': {}}]),
    CalendarStub([timed('Bad', 'soon', 'later')]), CalendarStub([None]),
])
async def test_a_failed_or_unreadable_lookup_never_looks_like_a_free_day(calendar):
    reply, model = await ask(calendar, "what's on my calendar today")
    assert reply == 'Summary' and 'did not succeed' in model.contexts[0]


async def test_no_lookup_for_an_inactive_agent():
    calendar = CalendarStub()
    agent, _ = assistant(calendar)
    assert await agent.reply('reader', lambda: False, 'my calendar today') == INACTIVE_MESSAGE
    assert calendar.calls == []


async def test_a_calendar_question_steps_aside_from_an_open_draft():
    calendar = CalendarStub()
    agent, _ = assistant(calendar)
    await agent.reply('reader', lambda: True, 'Draft a reply')
    reply = await agent.reply('reader', lambda: True, "what's on my calendar today?")
    assert reply.startswith('Nothing on your main Google calendar') and 'draft is still open' in reply


@pytest.mark.parametrize('allowed', [True, False])
async def test_the_saved_calendar_permission_decides(tmp_path, allowed):
    class Provider:
        calls = []
        _connection_generation = 0

        def call(self, operation, before_dispatch=None, **arguments):
            if before_dispatch is not None:
                before_dispatch()
            self.calls.append(operation)
            return {'events': [], 'next_page_token': None}

    broker = make_tools(tmp_path)[0]
    broker.engine = PolicyEngine([{'name': 'calendar', 'agent': 'reader', 'credential': 'calendar:read',
                                   'auto_approve': allowed, 'escalate': False}])
    provider = Provider()
    provider.calls = []
    reply, _ = await ask(CalendarTools(broker, provider), 'my calendar today')
    assert reply.startswith('Nothing on') is allowed
    assert provider.calls == (['events'] if allowed else [])
