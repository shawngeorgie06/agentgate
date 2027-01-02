import datetime as dt

import pytest

from broker.approval import ApprovalQueue
from broker.imessage_jobs import BETWEEN, CANCELLED, TextedJobs
from broker.jobs import JobError
from tests.test_imessage_service import SELF_CHAT, Clock, FakeModel, FakeWorld, event, make_service, pair, wait_until
from tests.test_imessage_service import fast_timers, registry  # noqa: F401

ROOMS, PILL = 'owner/Room-Finder', 'owner/NotchPill'


class FakeBuilder:
    def __init__(self, error=None):
        self.started, self.error, self.going = [], error, 0

    def named_in(self, text):
        return [repo for repo, name in ((ROOMS, 'room finder'), (PILL, 'notchpill')) if name in text.lower()]

    async def start(self, repo, task):
        if self.error:
            raise self.error
        self.started.append((repo, task))
        return len(self.started) - 1

    async def stop(self):
        going, self.going = self.going, 0
        return going


async def reply(texted, clock, text, drafting=False, texts_on=True):
    clock.advance(2)
    answer = await texted.reply(text, clock.now - dt.timedelta(seconds=1), drafting=drafting, texts_on=texts_on)
    texted.sent(answer is not None)
    return answer


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def texted(clock):
    return TextedJobs(FakeBuilder(), clock)


async def test_a_job_is_repeated_back_and_starts_only_after_go(texted, clock):
    asked = await reply(texted, clock, 'Fix the search in Room Finder')
    assert '“Fix the search in Room Finder”' in asked and 'Room-Finder' in asked and '“go”' in asked
    assert texted._builder.started == []
    assert (await reply(texted, clock, 'Go!')).startswith('Started. I’ll text you')
    assert texted._builder.started == [(ROOMS, 'Fix the search in Room Finder')]
    assert await reply(texted, clock, 'go') is None and len(texted._builder.started) == 1  # one go, one job


@pytest.mark.parametrize('between', ['any unread email?', 'hello', 'Draft a reply to Sam'])
async def test_go_answers_only_the_text_just_before_it(texted, clock, between):
    await reply(texted, clock, 'Fix Room Finder')
    assert await reply(texted, clock, between) is None
    assert await reply(texted, clock, 'go') is None and texted._builder.started == []


async def test_a_go_that_is_late_or_was_sent_before_the_question_starts_nothing(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    assert await texted.reply('go', clock.now - dt.timedelta(seconds=5), drafting=False, texts_on=True) is None
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(16 * 60)
    assert await reply(texted, clock, 'go') is None and texted._builder.started == []


async def test_cancel_starts_nothing(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    assert await reply(texted, clock, 'cancel') == CANCELLED
    assert await reply(texted, clock, 'go') is None and texted._builder.started == []


@pytest.mark.parametrize('text', [
    'what is Room Finder?', 'list open issues in owner/room finder', 'find emails about NotchPill', 'is NotchPill working',
    'Can you explain what Room Finder does?', 'could you tell me about NotchPill', 'NotchPill is fast, right?', 'hey, how does room finder work',
    'show README.md from owner/notchpill', 'fix my bike', 'Draft a reply saying NotchPill is ready',
])
async def test_questions_and_other_requests_are_not_jobs(texted, clock, text):
    assert await reply(texted, clock, text) is None


async def test_words_for_an_open_draft_are_not_a_job(texted, clock):
    assert await reply(texted, clock, 'tell them NotchPill is ready', drafting=True) is None


async def test_one_job_for_one_project(texted, clock):
    assert 'more than one' in await reply(texted, clock, 'Fix Room Finder and NotchPill')
    assert await reply(texted, clock, 'go') is None


@pytest.mark.parametrize('text', ['Can you fix Room Finder?', 'please add a dark mode to NotchPill', 'could you please update Room Finder'])
async def test_asking_for_work_is_a_job(texted, clock, text):
    assert '“go”' in await reply(texted, clock, text)


async def test_a_question_that_did_not_arrive_cannot_be_answered(texted, clock):
    await texted.reply('Fix Room Finder', clock.now, drafting=False, texts_on=True)
    texted.sent(False)
    assert await reply(texted, clock, 'go') is None and texted._builder.started == []


async def test_a_go_after_another_text_is_not_taken(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    texted.other()
    assert await reply(texted, clock, 'go') == BETWEEN and texted._builder.started == []
    await reply(texted, clock, 'Fix Room Finder')
    assert (await reply(texted, clock, 'go')).startswith('Started')


async def test_all_of_a_job_is_shown_or_it_is_refused(texted, clock):
    task = 'Fix Room Finder\n' + 'x ' * 400 + 'and the\u200b end'
    asked = await reply(texted, clock, task)
    await reply(texted, clock, 'go')
    assert f'“{texted._builder.started[0][1]}”' in asked and asked.count('and the end') == 1
    assert 'too long' in await reply(texted, clock, 'Fix Room Finder ' + 'x' * 1000)


@pytest.mark.parametrize('error, words', [(JobError('Too many jobs.'), 'Too many jobs. Nothing was started.'), (RuntimeError('private'), 'could not be saved')])
async def test_a_job_that_cannot_start_says_so(texted, clock, error, words):
    texted._builder.error = error
    await reply(texted, clock, 'Fix Room Finder')
    answer = await reply(texted, clock, 'go')
    assert words in answer and 'private' not in answer


async def test_stop_and_what_comes_after(texted, clock):
    assert await reply(texted, clock, 'stop the job') == 'No job was going.'
    texted._builder.going = 2
    assert await reply(texted, clock, 'stop my jobs') == 'Stopped 2 jobs.'
    await reply(texted, clock, 'Fix Room Finder')
    assert 'AgentGate → Jobs' in await reply(texted, clock, 'go', texts_on=False)
    await reply(texted, clock, 'Fix NotchPill')
    assert '1 job goes first' in await reply(texted, clock, 'go')


async def test_over_messages_a_bare_go_counts_only_when_it_was_asked_for(tmp_path, registry):  # noqa: F811
    world, clock, model, builder = FakeWorld(), Clock(), FakeModel(), FakeBuilder()
    service = make_service(tmp_path, world, clock, registry=registry, model=model, approvals=ApprovalQueue(), builder=builder)
    await pair(service, world)
    await service.enable()
    world.sent.clear()
    try:
        world.queue.put_nowait(event(clock, 600, 'go'))
        world.queue.put_nowait(event(clock, 601, 'Fix Room Finder'))  # a note to self
        world.queue.put_nowait(event(clock, 602, '/agent Fix Room Finder'))
        await wait_until(lambda: len(world.sent) == 1)
        assert '“go”' in world.sent[0][1]
        clock.advance(5)
        world.queue.put_nowait(event(clock, 603, 'go', from_me=False))
        world.queue.put_nowait(event(clock, 604, 'go', chat_id=SELF_CHAT + 1))
        world.queue.put_nowait(event(clock, 605, 'Go'))
        world.queue.put_nowait(event(clock, 605, 'Go'))
        world.queue.put_nowait(event(clock, 606, 'yes'))
        await wait_until(lambda: len(world.sent) == 2)
        world.queue.put_nowait(event(clock, 607, '/agent hello'))
        await wait_until(lambda: len(world.sent) == 3)
        assert builder.started == [(ROOMS, 'Fix Room Finder')] and model.prompts == ['hello']
    finally:
        await service.stop()
