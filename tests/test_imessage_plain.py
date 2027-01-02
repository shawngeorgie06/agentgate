"""Texts without "/agent": clear requests are answered, notes to self and AgentGate's own texts are not."""
import asyncio
import contextlib
import datetime as dt
import threading
import time
from types import SimpleNamespace

import pytest

from broker import imessage_service as module
from broker.agent_registry import AgentRegistry
from broker.approval import ApprovalQueue
from broker.imessage_agent import FALLBACK_MESSAGE, _clean_reply, asks_for_draft
from broker.imessage_bridge import _normalize_message
from broker.imessage_jobs import CANCEL, GO, NOT_SEEN, TextedJobs, is_cancel, is_go, is_stop
from broker.imessage_commands import parse_answer, parse_command
from broker.imessage_state import MessageLedger
from broker.imessage_understand import APPROVAL_REPLY, DRAFT_CANCEL, DRAFT_YES
from broker.jobs import TEXT_LIMIT, JobError, _text
from tests.test_imessage_jobs import ROOMS, FakeBuilder
from tests.test_imessage_service import Clock, FakeModel, FakeWorld, event, make_service, pair, registry, submit, wait_until  # noqa: F401


@contextlib.asynccontextmanager
async def chatting(tmp_path, registry, **more):  # noqa: F811
    world, clock, model, builder = FakeWorld(), Clock(), FakeModel(), FakeBuilder()
    service = make_service(tmp_path, world, clock, registry=registry, model=model, builder=builder, **more)
    await pair(service, world)
    await service.enable()
    world.sent.clear()
    rows = iter(range(1000, 9000))

    def text(words, **event_more):
        clock.advance(2)
        world.queue.put_nowait(event(clock, next(rows), words, **event_more))
    world.on_send = lambda: text(world.sent[-1][1])  # everything AgentGate sends comes back like a text of the owner
    try:
        yield text, world, clock, model, builder, service
    finally:
        await service.stop()


async def settled(text, world):
    """A last request with "/agent", so that everything before it has had its turn."""
    before = len(world.sent)
    text('/agent hello')
    await wait_until(lambda: len(world.sent) > before)


async def test_a_job_in_plain_words_starts_after_a_go_and_agentgate_never_answers_itself(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _, model, builder, _service):
        text('Fix the search in Room Finder')
        await wait_until(lambda: len(world.sent) == 1)
        assert world.sent[0][1].startswith(f'New job for {ROOMS}: “Fix the search in Room Finder”')
        text('go')
        await wait_until(lambda: len(world.sent) == 2)
        assert builder.started == [(ROOMS, 'Fix the search in Room Finder')]
        await settled(text, world)
        assert len(world.sent) == 3 and model.prompts == ['hello']


@pytest.mark.parametrize('note', [
    'milk and eggs', 'Room Finder was slow today', 'NotchPill idea: dark mode', 'https://example.com/room-finder', 'call mom', 'yes', 'go', 'cancel',
    'search my email for invoices', 'hello', 'fix the bike', 'approve 3fa9c1', 'answer 3fa9c1 yes', '   ', 'is NotchPill working?', 'Fix Room Finder?',
    'Reminder to myself: fix Room Finder', 'Notes on Room Finder: fix the search', 'Sam, fix NotchPill',
])
async def test_a_note_to_self_is_left_alone_without_a_trace(tmp_path, registry, note):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _, model, builder, service):
        before = len(service.status()['recent'])
        text(note)
        await settled(text, world)
        assert len(world.sent) == 1 and model.prompts == ['hello'] and builder.started == []
        assert len(service.status()['recent']) == before + 1


@pytest.mark.parametrize('words', [
    'fix the search in Room Finder', 'Please add a dark mode to NotchPill', 'can you update the readme in room finder?', 'In Room Finder, fix the search',
    'NotchPill: make the icon bigger', 'ok, clean up NotchPill',
])
async def test_what_is_clearly_a_job_is_asked_about(tmp_path, registry, words):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, *_):
        text(words)
        await settled(text, world)
        assert world.sent[0][1].startswith('New job for ')


@pytest.mark.parametrize('words', ['any unread email?', "what's on my calendar today", 'list my github repos'])
async def test_a_plain_question_is_answered(tmp_path, registry, words):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, *_):
        text(words)
        await wait_until(lambda: world.sent)
        await settled(text, world)
        assert len(world.sent) >= 2


async def test_an_open_draft_takes_the_next_texts_but_none_from_before_it(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, clock, _model, _builder, service):
        early = clock.now
        text('draft a reply')
        await wait_until(lambda: world.sent)
        assert service._agent.drafting()
        world.queue.put_nowait({**event(clock, 9001, 'milk'), 'date': early})
        text('never mind')
        await wait_until(lambda: len(world.sent) == 2)
        assert 'stopped that draft' in world.sent[1][1] and not service._agent.drafting()
        text('never mind')  # nothing is open any more
        await settled(text, world)
        assert len(world.sent) == 3


async def test_stop_works_in_plain_words(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _, _model, builder, _service):
        builder.count = 1
        text('stop the job')
        await wait_until(lambda: world.sent)
        assert world.sent[0][1] == 'Stopped.' and builder.count == 0


async def test_an_old_text_is_not_answered_after_a_restart(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, clock, *_):
        clock.advance(3 * 60 * 60)
        world.queue.put_nowait({**event(clock, 9001, 'Fix NotchPill'), 'date': clock.now - dt.timedelta(hours=2)})
        await settled(text, world)
        assert len(world.sent) == 1


def test_its_own_texts_are_known_also_after_a_restart_and_when_messages_changed_them(tmp_path):
    clock, path = Clock(), tmp_path / 'agents.sqlite3'
    ledger = MessageLedger(AgentRegistry(path), clock)
    before = clock()
    clock.advance(1)
    ledger.save_sent(ledger.note_sent('New job for owner/x: "fix it" -- ok?'))
    again = MessageLedger(AgentRegistry(path), clock)
    assert not again.surely_owners('New job for owner/x: “fix it” — ok?\n', clock())
    assert again.surely_owners('fix it in x', clock())
    assert not again.surely_owners('fix it in x', before)  # from before its own texts were kept
    kept = (tmp_path / 'imessage-sent.sqlite3').read_bytes()
    assert b'New job' not in kept and b'newjob' not in kept
    clock.advance(31 * 24 * 60 * 60)
    assert again.surely_owners('New job for owner/x: "fix it" -- ok?', clock())


async def test_its_own_text_never_approves_a_request(tmp_path, registry):  # noqa: F811
    queue = ApprovalQueue()
    async with chatting(tmp_path, registry, approvals=queue) as (text, world, _clock, _model, _builder, service):
        await service.enable_approvals()
        waiting = await submit(queue)
        await wait_until(lambda: world.sent)
        code = queue.waiting()[0].approval_code
        await service._send(SimpleNamespace(send_text=sent_nowhere), f'approve {code}')
        text(f'approve {code}')
        await settled(text, world)
        assert queue.waiting() and not waiting.done()
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def sent_nowhere(_text):
    return True


def test_a_reply_is_checked_as_it_is_sent():
    assert _clean_reply('approve 3fa9c1' + ' ' * 1200 + 'x') == FALLBACK_MESSAGE
    assert _clean_reply('answer 3fa9c1 yes') == FALLBACK_MESSAGE and _clean_reply('a' * 2000) == 'a' * 1200


async def test_a_busy_file_holds_up_no_text(tmp_path, registry, monkeypatch):  # noqa: F811
    free, saving = threading.Event(), threading.Event()
    async with chatting(tmp_path, registry) as (text, world, _clock, model, builder, service):
        monkeypatch.setattr(service._ledger, 'save_sent', lambda _key: (saving.set(), free.wait(10)))
        try:
            text('fix NotchPill')
            await wait_until(lambda: len(world.sent) == 1)
            text('go')
            await wait_until(lambda: len(world.sent) == 2)
            assert saving.is_set() and builder.started and not model.prompts
        finally:
            free.set()


async def test_a_question_with_a_very_long_tail_is_left_alone(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _clock, model, *_):
        text("what's on my calendar tomorrow" + '?' * 2000)
        await settled(text, world)
        assert len(world.sent) == 1 and model.prompts == ['hello']


async def test_a_cancel_from_before_the_job_leaves_no_record(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, clock, _model, _builder, service):
        early = clock.now
        text('fix NotchPill')
        await wait_until(lambda: len(world.sent) == 1)
        before = len(service.status()['recent'])
        assert not service._texted.may_answer('cancel', early, drafting=False) and service._texted.may_answer('cancel', clock.now, drafting=False)
        world.queue.put_nowait({**event(clock, 9001, 'cancel'), 'date': early})
        await settled(text, world)
        assert len(service.status()['recent']) == before + 1 and len(world.sent) == 2


async def test_a_note_that_had_no_turn_leaves_no_trace(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _clock, model, _builder, service):
        free, started = asyncio.Event(), asyncio.Event()

        async def slow(*_arguments, **_more):
            started.set()
            await free.wait()
        service._agent.reply = slow
        text('/agent hello')
        await started.wait()
        before = len(service.status()['recent'])
        text('milk and eggs')
        await asyncio.sleep(0.05)
        await service.disable()
        assert len(service.status()['recent']) == before


async def test_a_go_from_before_the_question_is_left_alone_and_a_later_one_counts(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _clock, _model, builder, service):
        free, started, answer = asyncio.Event(), asyncio.Event(), service._agent.reply

        async def slow(*arguments, **more):
            started.set()
            await free.wait()
            return await answer(*arguments, **more)
        service._agent.reply = slow
        text('/agent hello')
        await started.wait()
        text('fix NotchPill')
        text('go')
        await asyncio.sleep(0.05)
        free.set()
        await wait_until(lambda: len(world.sent) == 2)
        await settled(text, world)
        assert len(world.sent) == 3 and builder.started == []


def test_trouble_with_the_new_file_leaves_the_rest_working(tmp_path):
    (tmp_path / 'imessage-sent.sqlite3').mkdir()
    clock = Clock()
    ledger = MessageLedger(AgentRegistry(tmp_path / 'agents.sqlite3'), clock)
    ledger.baseline('chat', 'database', clock())
    clock.advance(1)
    ledger.save_sent(ledger.note_sent('hello'))
    assert ledger.claim('chat', 'message', clock(), 1) and ledger.is_own('hello') and not ledger.surely_owners('fix NotchPill', clock())


async def test_a_draft_command_counts_only_where_the_assistant_sees_it(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _clock, model, _builder, service):
        text('draft' + ' ' * 2000 + 'a reply')
        text(' ' * 2000 + 'draft a reply')
        await asyncio.sleep(0.2)
        assert not world.sent and not model.prompts and not service._agent.drafting()
        guide = 'replying guide'  # cut in the middle, it would say "draft a reply"
        text('draft a' + ' ' * (2000 - len('draft a') - len('reply')) + guide)
        await asyncio.sleep(0.2)
        assert not world.sent and not model.prompts and not service._agent.drafting()
        text('draft a reply to Sam ' + 'x' * 2000)
        await wait_until(lambda: world.sent)


async def test_what_arrives_late_while_a_draft_is_open_leaves_no_trace(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, clock, model, builder, service):
        text('a note')  # so that the clock moves on
        early = clock.now
        text('draft a reply')
        await wait_until(lambda: world.sent)
        claimed, accepted = [], []
        claim, admit = service._ledger.claim, service._limiter.admit
        service._ledger.claim = lambda *all, **more: claimed.append(all) or claim(*all, **more)
        service._limiter.admit = lambda now: accepted.append(now) or admit(now)
        for number, words in enumerate(['fix NotchPill', 'stop the job', 'go', 'cancel', 'draft a reply to Sam']):
            world.queue.put_nowait({**event(clock, 9100 + number, words), 'date': early})
        await asyncio.sleep(0.2)
        assert not claimed and not accepted and len(world.sent) == 1 and not model.prompts and service._agent.drafting()
        builder.count = 1
        clock.advance(1)
        world.queue.put_nowait({**event(clock, 9200, 'stop the job'), 'date': clock.now})
        await wait_until(lambda: len(world.sent) == 2)
        assert world.sent[1][1] == 'Stopped.' and builder.count == 0


@pytest.mark.parametrize('text, asked', [
    ('Open Search: fix the typo', True), ('in open search, please fix the typo', True), ('fix the typo in Open Search', True),
    ('Open Search: fix the typo?', False), ('Open Search: what is new', False), ('open search results for shoes', False),
    ('open the search: fix it', False), ('Open Search: search for typos', False)])
async def test_a_project_can_be_called_like_a_lookup(text, asked):
    builder, clock = FakeBuilder(), Clock()
    builder.named_in = lambda words: ['owner/open-search'] if 'open search' in words.lower() else []
    jobs = TextedJobs(builder, clock)
    assert jobs.plainly_asked(text) is asked
    if asked:
        assert (await jobs.reply(text, clock(), drafting=False, texts_on=True)).startswith('New job for owner/open-search')


def through_the_bridge(text):
    return _normalize_message({'id': 1, 'chat_id': 7, 'guid': 'a', 'chat_guid': 'b', 'is_from_me': True, 'is_group': False,
                               'created_at': '2027-01-01T00:00:00Z', 'text': text}, 7)


def test_an_answer_that_was_cut_is_too_long_to_save():
    for whole in 'Keep the old name⋯', 'x' * 999 + '⋯':  # the owner's own sign, also in a text that just fits
        for text in 'answer abc123 ' + whole, ('answer abc123 ' + whole).rjust(4000):
            assert parse_answer(through_the_bridge(text), 7)[-1] == whole
    for start in 'answer abc123 ', '/agent answer abc123: yes ', ' ' * 3986 + 'answer abc123 ':
        *_, code, words = parse_answer(through_the_bridge(start + 'word ' * 1000), 7)
        assert code == 'abc123' and len(words) == 4001
        with pytest.raises(JobError, match='long|characters'):
            _text(words, 'The answer', TEXT_LIMIT)


@pytest.mark.parametrize('before, between', [(0, 4000), (3986, 1), (5000, 5000)])
def test_spaces_push_nothing_out_of_a_text(before, between):
    answer = parse_answer(through_the_bridge(' ' * before + 'answer abc123 ' + ' ' * between + 'Use the old name'), 7)
    assert answer[-2:] == ('abc123', 'Use the old name')
    assert through_the_bridge(' ' * before + 'a' + ' ' * between + '\n' * between + ' \t b  c')['text'].split() == ['a', 'b', 'c']


async def test_a_late_draft_request_takes_no_older_note_for_the_draft(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, clock, model, _builder, service):
        text('a note')
        early = clock.now
        clock.advance(60)
        text('draft a reply')
        await wait_until(lambda: world.sent)
        for number, (words, sent) in enumerate([('draft a reply', early), ('/agent draft a reply', early), ('milk and eggs', early + dt.timedelta(seconds=20))]):
            world.queue.put_nowait({**event(clock, 9300 + number, words), 'date': sent})
        await wait_until(lambda: len(world.sent) == 2)  # only the one with "/agent" is answered
        await asyncio.sleep(0.2)
        assert len(world.sent) == 2 and service._agent.drafting() and service._draft_since > early and not model.prompts


@pytest.mark.parametrize('padding', ['', ' ' * 4000, '\n' * 4000, ' \t' * 2000])
@pytest.mark.parametrize('start', ['/agent draft a reply', ' /agent draft a reply', '    /agent draft a reply', '\t/agent go', '\n/agent go', '/agent\tgo',
                                   '/agent\ngo', '/agent  go', '/agentgo', '- /agent go', 'a\n  /agent go', 'draft a reply', '  draft a reply', 'answer  abc123 yes'])
def test_a_long_text_is_a_command_only_if_it_was_one(start, padding):
    for end in ('the end', 'word ' * 1000):
        text = start + padding + ' ' + end
        event, fitted = through_the_bridge('x'), through_the_bridge(text)
        assert (parse_command(fitted, 7) is None) is (parse_command({**event, 'text': text}, 7) is None)
        assert (parse_answer(fitted, 7) is None) is (parse_answer({**event, 'text': text}, 7) is None)
        assert asks_for_draft(fitted['text']) is asks_for_draft(text)


@pytest.mark.parametrize('ending', ['!' * 4001, ' ' * 4001, ' \n' * 3000, '.! ' * 2000, '!' * 4001 + '\xa0', '\u2003!\x85' * 2000, ' ' * 4000 + '!', '\n' * 4000 + '!!', ' \t \n \n' * 900 + '.', '! x' * 2000])
@pytest.mark.parametrize('start', ['go', 'cancel', 'yes', 'never mind', 'stop the job', 'approve abc123', 'deny abc123'])
def test_a_long_ending_changes_no_command(start, ending):
    fitted = through_the_bridge(start + ending)['text']
    for pattern in GO, CANCEL, DRAFT_CANCEL, DRAFT_YES, APPROVAL_REPLY:
        assert (pattern.fullmatch(fitted) is None) is (pattern.fullmatch(start + ending) is None)
    assert is_stop(fitted) is is_stop(start + ending)


@pytest.mark.parametrize('start', ['go', 'cancel', 'stop the job', 'approve abc123'])
def test_the_beginning_of_a_cut_text_is_no_command(start):
    for more in ' ' * 4000 + 'after I say so', '!' * 4000 + 'not', ' word' * 1000:
        cut = through_the_bridge(start + more)['text']
        assert len(cut) <= 4001 and not (is_go(cut) or is_cancel(cut) or is_stop(cut) or APPROVAL_REPLY.fullmatch(cut))


@pytest.mark.parametrize('filling', ['a', ' '])
def test_a_plain_job_has_at_most_2000_characters(filling):
    jobs, ends = TextedJobs(FakeBuilder(), Clock()), len('fix ' + ' NotchPill')
    assert jobs.plainly_asked('fix ' + filling * (2000 - ends) + ' NotchPill')
    assert not jobs.plainly_asked('fix ' + filling * (2001 - ends) + ' NotchPill')


@pytest.mark.parametrize('damaged', ['2027-01-01T00:00:00', 'yesterday', '', 7, b'x'])
@pytest.mark.parametrize('row', ['since', 'a text'])
def test_a_damaged_time_in_the_new_file_ends_nothing(tmp_path, damaged, row):
    clock, registry = Clock(), AgentRegistry(tmp_path / 'agents.sqlite3')  # noqa: F811
    ledger = MessageLedger(registry, clock)
    with contextlib.closing(ledger._sent_file._connect()) as conn:
        conn.execute('INSERT OR REPLACE INTO imessage_sent (text_key, sent_at) VALUES (?, ?)', (row, damaged))
    again = MessageLedger(registry, clock)
    clock.advance(1)
    assert not again.surely_owners('a note', clock())  # the damaged one could be for any text
    again.save_sent(again.note_sent('hello'))
    assert again.is_own('hello') and not again.is_own('a note')


async def test_go_and_stop_work_when_the_new_file_does_not(tmp_path, registry):  # noqa: F811
    (tmp_path / 'imessage-sent.sqlite3').mkdir()
    async with chatting(tmp_path, registry) as (text, world, _clock, model, builder, _service):
        text('fix NotchPill')  # a request that could be AgentGate's own from before this start
        await asyncio.sleep(0.1)
        assert not world.sent
        text('/agent fix NotchPill')
        await wait_until(lambda: world.sent)
        text('go')
        await wait_until(lambda: builder.started)
        builder.count = 1
        text('stop the job')
        await wait_until(lambda: world.sent[-1][1] == 'Stopped.')
        assert builder.count == 0 and not model.prompts
        text('/agent draft a reply')
        await wait_until(lambda: _service._agent.drafting())
        for words in 'cancel', 'go', 'stop the job':  # without the file these are for jobs only
            text(words)
        await asyncio.sleep(0.2)
        assert _service._agent.drafting() and not model.prompts


def test_saving_a_sent_text_never_holds_up_a_claim(tmp_path):
    clock = Clock()
    ledger = MessageLedger(AgentRegistry(tmp_path / 'agents.sqlite3'), clock)
    ledger.baseline('chat', 'database', clock())
    clock.advance(1)
    with contextlib.closing(ledger._sent_file._connect()) as conn:
        conn.execute('BEGIN EXCLUSIVE')  # as while one is being saved
        began = time.monotonic()
        assert ledger.claim('chat', 'message', clock(), 1) and not ledger.is_own('hello')
        assert time.monotonic() - began < 2


async def test_a_go_waits_for_the_question_to_appear(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, clock, _model, builder, _service):
        world.on_send = None  # the question takes a while to come back
        text('fix NotchPill')
        await wait_until(lambda: world.sent)
        question, shown = world.sent[0][1], clock.now + dt.timedelta(seconds=2)
        clock.advance(4)
        text('go')
        await asyncio.sleep(0.1)
        assert len(world.sent) == 1
        world.queue.put_nowait({**event(clock, 9001, question), 'date': shown})
        await wait_until(lambda: len(world.sent) == 2)
        assert world.sent[1][1].startswith('Started') and builder.started


async def test_the_question_is_known_after_messages_changed_its_signs(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _clock, _model, builder, _service):
        world.on_send = None
        text('fix the search in NotchPill')
        await wait_until(lambda: world.sent)
        changed = world.sent[0][1].translate(str.maketrans('“”’', '""\'')).replace('\n\n', '\n')
        assert changed != world.sent[0][1]
        text(changed)
        text('go')
        await wait_until(lambda: builder.started)


async def test_the_question_for_a_job_that_differs_only_in_signs_is_another_one(tmp_path, registry, monkeypatch):  # noqa: F811
    monkeypatch.setattr(module, 'QUESTION_SECONDS', 0.1)
    async with chatting(tmp_path, registry) as (text, world, _clock, _model, builder, _service):
        world.on_send = None
        text('fix the C part of NotchPill')
        await wait_until(lambda: world.sent)
        text(world.sent[0][1].replace('the C part', 'the C++ part'))  # one from an earlier time
        text('go')  # its own question never came back
        await wait_until(lambda: len(world.sent) == 2)
        assert world.sent[1][1] == NOT_SEEN and not builder.started


@pytest.mark.parametrize('note', [' ' * 20_000 + 'note', 'fix' + ' ' * 20_000 + 'note', 'hey' + ' ,' * 10_000 + 'x', 'so ' * 7_000, 'in the ' * 3_000,
                                  'NotchPill' + ' ' * 20_000 + 'x', '\n' * 20_000 + 'note', 'what ' + '\t' * 20_000, 'a' * 20_000, 'can ' * 5_000, '/agent\n' * 3_000, 'fix ' + 'a' * 20_000, 'hey,' + '\t' * 20_000 + 'note'])
def test_a_strange_note_holds_nothing_up(note):
    jobs = TextedJobs(FakeBuilder(), Clock())
    begun = time.monotonic()
    jobs.seen(note, Clock().now, 'id')
    assert not jobs.plainly_asked(note)
    assert time.monotonic() - begun < 1


async def test_a_go_from_before_the_question_appeared_leaves_it_open(tmp_path, registry):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _clock, _model, builder, _service):
        world.on_send = None
        text('fix NotchPill')
        await wait_until(lambda: world.sent)
        text('go')
        text(world.sent[0][1])  # only now
        await asyncio.sleep(0.2)
        assert len(world.sent) == 1 and not builder.started
        text('go')
        await wait_until(lambda: builder.started)


async def test_the_owner_hears_when_the_question_never_appears(tmp_path, registry, monkeypatch):  # noqa: F811
    monkeypatch.setattr(module, 'QUESTION_SECONDS', 0.1)
    async with chatting(tmp_path, registry) as (text, world, _clock, _model, builder, _service):
        world.on_send = None
        text('fix NotchPill')
        await wait_until(lambda: world.sent)
        text('go')
        await wait_until(lambda: len(world.sent) == 2)
        assert world.sent[1][1] == NOT_SEEN and not builder.started


def test_old_digests_are_deleted_at_the_start(tmp_path):
    clock, registry = Clock(), AgentRegistry(tmp_path / 'agents.sqlite3')  # noqa: F811
    ledger = MessageLedger(registry, clock)
    ledger.save_sent(ledger.note_sent('hello'))

    def kept():
        with contextlib.closing(ledger._sent_file._connect()) as conn:
            return conn.execute('SELECT COUNT(*) FROM imessage_sent').fetchone()[0]
    assert kept() == 2
    clock.advance(31 * 24 * 60 * 60)
    MessageLedger(registry, clock)
    assert kept() == 1  # since when it keeps track


async def test_a_note_cannot_turn_imessage_off(tmp_path, registry, monkeypatch):  # noqa: F811
    async with chatting(tmp_path, registry) as (text, world, _clock, _model, _builder, service):
        active, asked = service._agent_active, []
        monkeypatch.setattr(service, '_agent_active', lambda agent: (asked.append(agent), False)[1])
        text('milk and eggs')
        await asyncio.sleep(0.1)
        assert not asked
        monkeypatch.setattr(service, '_agent_active', active)
        await settled(text, world)
        text('fix NotchPill')
        await wait_until(lambda: len(world.sent) == 2)
        monkeypatch.setattr(service, '_agent_active', lambda _agent: False)
        text('go')  # a request of a removed agent still ends it
        await wait_until(lambda: not service.status()['enabled'])
        assert len(world.sent) == 2
