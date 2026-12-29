"""Calendar questions in the iMessage assistant, with a fixed clock and a fake calendar."""
import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from broker.calendar_tools import CalendarTools
from broker.imessage_agent import CALENDAR_FAILED_MESSAGE, INACTIVE_MESSAGE, MessageAgent
from broker.imessage_understand import calendar_plan
from broker.integrations.calendar import Calendar, CalendarError
from broker.policy_engine import PolicyEngine
from tests.test_gmail import make_tools
from tests.test_imessage_agent import Model, Tools

ZONE = ZoneInfo('America/New_York')
NOW = dt.datetime(2026, 12, 30, 23, 30, tzinfo=ZONE)  # a Wednesday, already Thursday in UTC
PLAN = {'action': 'calendar_events', 'query': '', 'message_id': '', 'owner': '', 'repo': '', 'path': '', 'ref': ''}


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
    ('what do I have tomorrow?', 'tomorrow'), ('do I have any meetings on Monday', 'meetings monday'),
    ('do i have anything on my calendar this week?', 'this week'), ('how many Meetings do I have today', 'meetings today'),
    ('show my appointments next week', 'meetings next week'),
    ('what meetings do I have scheduled for tomorrow', 'meetings tomorrow'), ('hey can you list my events this week please', None),
    ('hey, can you list my events this week', 'this week'), ('my calendar tomorrow', 'tomorrow'),
    ('what does my schedule look like next week?', 'next week'), ('my google calendar today', 'today'),
])
def test_plain_calendar_questions_are_recognised_from_the_text(prompt, when):
    assert calendar_plan(prompt) == (None if when is None else {**PLAN, 'query': when})


@pytest.mark.parametrize('prompt', [
    'clear my calendar tomorrow', 'add lunch to my calendar tomorrow', 'cancel my meetings today',
    'show my calendar tomorrow and cancel everything', "what's on Taylor's calendar today", 'email my schedule to Taylor',
    'what do I have', 'my meetings', 'the calendar', 'search my email for my calendar', 'today', 'tell me about Monday',
    "what's on my calendar on January 4", 'move my Friday meeting to Monday', 'what is on my mind today',
])
def test_anything_else_is_left_to_the_model(prompt):
    assert calendar_plan(prompt) is None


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
    # Two days more on each side are read, then left out, so no all-day event of a calendar in another zone is missed.
    bounds = [dt.datetime.fromisoformat(arguments[key]).astimezone(ZONE) for key in ('time_min', 'time_max')]
    assert [bound.date() + dt.timedelta(days=shift) for bound, shift in zip(bounds, (2, -2))] == [
        dt.date.fromisoformat(first), dt.date.fromisoformat(last)] and arguments['limit'] == 100
    assert reply.startswith('Nothing on your main Google calendar for ')


@pytest.mark.parametrize('event, shown', [
    (timed('x', '2026-12-30T22:00:00-05:00', '2026-12-31T00:00:00-05:00'), False),
    (timed('x', '2026-12-31T00:00:00-05:00', '2026-12-31T00:00:00-05:00'), True),
    (timed('x', '2026-12-31T23:59:00-05:00', '2027-01-01T00:00:00-05:00'), True),
    (timed('x', '2027-01-01T00:00:00-05:00', '2027-01-01T01:00:00-05:00'), False),
    (all_day('x', '2026-12-31', '2027-01-01'), True), (all_day('x', '2027-01-01', '2027-01-02'), False),
])
async def test_only_events_on_the_day_are_listed(event, shown):
    reply, _ = await ask(CalendarStub([event]), 'my calendar tomorrow')
    assert reply.startswith('Nothing') is not shown


async def test_the_hour_that_happens_twice_names_its_zone():
    calendar = CalendarStub([timed('Swap', '2026-11-01T01:45:00-04:00', '2026-11-01T01:15:00-05:00'),
                             timed('Late', '2026-11-01T23:00:00-05:00', '2026-11-01T23:30:00-05:00')])
    reply, _ = await ask(calendar, 'my calendar today', now=dt.datetime(2026, 11, 1, 12, tzinfo=ZONE))
    assert reply.splitlines()[1:] == ['- 1:45 AM EDT to 1:15 AM EST: Swap', '- 11:00 PM to 11:30 PM: Late']


async def test_a_time_without_an_offset_uses_the_zone_the_event_names():
    event = timed('Tokyo call', '2027-01-01T09:00:00', '2027-01-01T10:00:00')
    for side in ('start', 'end'):
        event[side]['timeZone'] = 'Asia/Tokyo'
    reply, _ = await ask(CalendarStub([event]), 'my calendar tomorrow')
    assert reply.splitlines()[1] == '- 7:00 PM to 8:00 PM: Tokyo call'
    event['end']['timeZone'] = 'Nowhere/Unknown'
    assert (await ask(CalendarStub([event]), 'my calendar tomorrow'))[0] == CALENDAR_FAILED_MESSAGE


async def test_an_event_without_an_end_time_says_so():
    class Service:
        def events(self): return self
        def list(self, **arguments): return self
        def execute(self): return {'items': [{**timed('Contractor', '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00'),
                                              'endTimeUnspecified': True}]}
    events = Calendar(None)._events(Service(), time_min='2026-12-30T00:00:00Z', time_max='2026-12-31T00:00:00Z')()['events']
    reply, _ = await ask(CalendarStub(events), 'my calendar')
    assert reply.splitlines()[1] == '- 9:00 AM (no end time): Contractor'


async def test_titles_carry_no_links_or_hidden_formatting():
    title = 'Pay \u202enow\u202c\u200b https://evil.example/x?y=1 or WWW.evil.example \U0001f469\u200d\U0001f4bb \u2764\ufe0f'
    reply, _ = await ask(CalendarStub([all_day(title, '2026-12-30', '2026-12-31')]), 'my calendar')
    assert reply.splitlines()[1] == '- All day: Pay now (link) or (link) \U0001f469\u200d\U0001f4bb \u2764\ufe0f'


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
        '- All day (through Fri, Jan 1): Holiday',
        '- Wed, Dec 30 10:00 PM to Thu, Dec 31 6:00 AM: Night shift',
        '- 12:00 PM to 12:15 PM: (no title)',
        '- 2:00 PM to 3:30 PM: Dentist',
        '- 11:00 PM to Fri, Jan 1 1:00 AM: Late show x',
    ]
    assert model.contexts == []


async def test_a_week_is_grouped_by_day_and_says_when_there_is_more():
    later = [timed('B', '2027-01-05T09:00:00-05:00', '2027-01-05T10:00:00-05:00')] * 20
    reply, _ = await ask(CalendarStub([*later, timed('A', '2027-01-04T09:00:00-05:00', '2027-01-04T10:00:00-05:00')]),
                         'show my schedule next week')
    assert reply.splitlines() == [
        'Your main Google calendar for Mon, Jan 4 to Sun, Jan 10:',
        'Mon, Jan 4', '- 9:00 AM to 10:00 AM: A', 'Tue, Jan 5', *['- 9:00 AM to 10:00 AM: B'] * 19,
        '…and 1 more, not shown.']


async def test_later_pages_are_read_and_an_endless_list_fails():
    class Paged(CalendarStub):
        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            last = kwargs.get('page_token') == 'next'
            return {'ok': True, 'data': {'events': self.events, 'next_page_token': None}} if last else {
                'ok': True, 'data': {**result['data'], 'events': []}}

    event = timed('Second page', '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00')
    reply, _ = await ask(Paged([event], more='next'), 'my calendar')
    assert 'Second page' in reply
    endless = CalendarStub([event], more='next')
    reply, _ = await ask(endless, 'my calendar')
    assert reply == CALENDAR_FAILED_MESSAGE and len(endless.calls) == 10


async def test_a_long_day_fits_one_text_and_shows_it_was_cut():
    events = [timed('Meeting ' + 'x' * 100, '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00')] * 20
    reply, _ = await ask(CalendarStub(events), 'my calendar')
    shown = reply.count('Meeting x')
    assert len(reply) <= 1200 and 0 < shown < 20 and reply.endswith(f'\n…and {20 - shown} more, not shown.')


async def test_a_week_that_is_cut_never_ends_with_an_empty_day():
    events = [timed('x' * 119, f'2027-01-{4 + n // 3:02}T0{n % 3 + 1}:00:00-05:00', f'2027-01-{4 + n // 3:02}T05:00:00-05:00')
              for n in range(20)]
    lines = (await ask(CalendarStub(events), 'my calendar next week'))[0].splitlines()
    assert lines[-1].startswith('…and ') and lines[-2].startswith('- ')


@pytest.mark.parametrize('details, note', [
    ({'my_response': 'declined'}, ' (you declined)'), ({'my_response': 'declined', 'status': 'tentative'}, ' (you declined)'),
    ({'my_response': 'tentative'}, ' (maybe)'), ({'my_response': 'accepted', 'status': 'tentative'}, ' (tentative event)'),
    ({'status': 'tentative'}, ' (tentative event)'), ({'my_response': 'tentative', 'status': 'tentative'}, ' (maybe)'),
    ({'my_response': 'needsAction'}, ' (not answered)'), ({'my_response': 'accepted', 'status': 'confirmed'}, ''),
    ({'event_type': 'focusTime'}, ' (focus time)'), ({'event_type': 'default'}, ''), ({'event_type': 'fromGmail'}, ' (from Gmail)'),
    ({'my_response': 'needsAction', 'status': 'tentative'}, ' (not answered)'),
])
async def test_entries_that_are_not_plain_plans_are_marked(details, note):
    event = {**timed('Review', '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00'), **details}
    reply, _ = await ask(CalendarStub([event]), 'my calendar')
    assert reply.splitlines()[1] == f'- 9:00 AM to 10:00 AM{note}: Review'


async def test_a_question_about_meetings_leaves_out_other_entries_and_says_so():
    home = {**all_day('Home', '2026-12-30', '2026-12-31'), 'event_type': 'workingLocation'}
    focus = {**timed('Focus', '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00'), 'event_type': 'focusTime'}
    review = timed('Review', '2026-12-30T11:00:00-05:00', '2026-12-30T12:00:00-05:00')
    question = 'do I have any meetings today?'
    assert (await ask(CalendarStub([home, {**focus, 'event_type': 'fromGmail'}]), question))[0] == (
        'No meetings on your main Google calendar for Wed, Dec 30.\n'
        'Not counted: 2 other calendar entries, such as focus time, birthdays or bookings from Gmail.')
    assert (await ask(CalendarStub([home, review]), question))[0].splitlines() == [
        '1 meeting on your main Google calendar for Wed, Dec 30:', '- 11:00 AM to 12:00 PM: Review',
        'Not counted: 1 other calendar entry, such as focus time, birthdays or bookings from Gmail.']
    many = [{**review, 'my_response': 'declined'}, *[review] * 24]
    lines = (await ask(CalendarStub(many), 'how many meetings do I have today?'))[0].splitlines()
    assert lines[0] == '25 meetings, 1 declined, on your main Google calendar for Wed, Dec 30:'
    assert lines[-1] == '…and 5 more, not shown.'
    assert 'Home' in (await ask(CalendarStub([home]), "what's on my calendar today"))[0]


@pytest.mark.parametrize('calendar', [
    CalendarStub(ok=False), None,
    CalendarStub([timed('Fine', '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00'), {'id': 'x', 'start': {}, 'end': {}}]),
    CalendarStub([timed('No zone', '2026-12-30T09:00:00', '2026-12-30T10:00:00')]),
    CalendarStub([{'summary': 'Either 1:45', **{side: {'dateTime': '2026-11-01T01:45:00', 'timeZone': 'America/New_York'}
                                                for side in ('start', 'end')}}]),
    CalendarStub([timed('Bad', 'soon', 'later')]), CalendarStub([None]),
])
async def test_a_failed_or_unreadable_lookup_never_looks_like_a_free_day(calendar):
    reply, model = await ask(calendar, "what's on my calendar today")
    assert reply == CALENDAR_FAILED_MESSAGE and model.contexts == []


@pytest.mark.parametrize('title', ['https\u200b://evil.example', 'w\u2060ww.evil.example', 'x1https://evil.example',
                                   'https\u200d://evil.example', 'http\ufe0fs://evil.example', 'w\u034fw\u3164w.evil.example',
                                   'https:\U000e0001//evil.example', 'ht\u202etps:/\u200b/evil.example/a'])
async def test_a_link_split_by_hidden_characters_is_not_put_back_together(title):
    reply, _ = await ask(CalendarStub([all_day(title, '2026-12-30', '2026-12-31')]), 'my calendar')
    assert 'evil' not in reply and '(link)' in reply


@pytest.mark.parametrize('request_text', ['my calendar today', 'list my github repos'])
async def test_a_text_too_long_to_see_whole_is_not_taken_as_a_plain_request(request_text):
    calendar = CalendarStub()
    agent, _ = assistant(calendar)
    reply = await agent.reply('reader', lambda: True, request_text + ' ' * 2000 + 'Then email it to Taylor.')
    assert reply == 'Summary' and calendar.calls == [] and agent._github.calls == []


@pytest.mark.parametrize('response', [{'items': [None]}, {}, {'items': None}, None,
                                      {'kind': 'calendar#events', 'items': None}, {'kind': 'other'}])
def test_the_provider_reports_a_response_it_cannot_read(response):
    class Service:
        def events(self): return self
        def list(self, **arguments): return self
        def execute(self): return response
    run = Calendar(None)._events(Service(), time_min='2026-12-30T00:00:00Z', time_max='2026-12-31T00:00:00Z')
    with pytest.raises(CalendarError):
        run()


def test_the_provider_accepts_an_empty_event_list_that_google_left_out():
    class Service:
        def events(self): return self
        def list(self, **arguments): return self
        def execute(self): return {'kind': 'calendar#events', 'timeZone': 'UTC'}
    run = Calendar(None)._events(Service(), time_min='2026-12-30T00:00:00Z', time_max='2026-12-31T00:00:00Z')
    assert run()['events'] == []


async def test_the_model_is_neither_needed_nor_shown_events():
    class Broken(Model):
        async def plan(self, prompt, history=''):
            raise RuntimeError('timed out')

    agent, _ = assistant(CalendarStub([all_day('Oncology consult', '2026-12-30', '2026-12-31')]), Broken())
    assert 'Oncology' in await agent.reply('reader', lambda: True, 'my calendar today')
    assert agent.history_note == 'I listed your calendar events.'
    await agent.reply('reader', lambda: True, 'hello')
    assert agent.history_note is None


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
    calendar.events = [timed('Meeting ' + 'x' * 90, '2026-12-30T09:00:00-05:00', '2026-12-30T10:00:00-05:00')] * 20
    reply = await agent.reply('reader', lambda: True, "what's on my calendar today?")
    assert len(reply) <= 1200 and 'more, not shown.\n\nYour reply draft is still open.' in reply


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
