"""Texts without "/agent": clear requests are answered, notes to self and AgentGate's own texts are not."""
import contextlib
import datetime as dt

import pytest

from broker.agent_registry import AgentRegistry
from broker.imessage_state import MessageLedger
from tests.test_imessage_jobs import ROOMS, FakeBuilder
from tests.test_imessage_service import Clock, FakeModel, FakeWorld, event, make_service, pair, registry, wait_until  # noqa: F401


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
    'search my email for invoices', 'hello', 'fix the bike', 'approve 3fa9c1', 'answer 3fa9c1 yes', '   ', 'is NotchPill working?',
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
    ledger.note_sent('New job for owner/x: "fix it" -- ok?')
    again = MessageLedger(AgentRegistry(path), clock)
    assert again.may_be_own('New job for owner/x: “fix it” — ok?\n', clock())
    assert not again.may_be_own('fix it in x', clock())
    assert again.may_be_own('fix it in x', before)  # from before its own texts were kept
    assert b'New job' not in path.read_bytes() and b'newjob' not in path.read_bytes()
    clock.advance(31 * 24 * 60 * 60)
    again.note_sent('another')
    assert not again.may_be_own('New job for owner/x: "fix it" -- ok?', clock())
