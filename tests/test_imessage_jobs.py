import asyncio
import datetime as dt
import itertools

import pytest

from broker.approval import ApprovalQueue
from broker.imessage_jobs import BETWEEN, CANCELLED, LATE_JOB, NOT_SEEN, OLD_STOP, TextedJobs
from broker.jobs import JobError
from tests.test_imessage_service import SELF_CHAT, Clock, FakeModel, FakeWorld, event, make_service, pair, wait_until
from tests.test_imessage_service import fast_timers, registry  # noqa: F401

ROOMS, PILL = 'owner/Room-Finder', 'owner/NotchPill'


IDS = itertools.count()


class FakeBuilder:
    def __init__(self, error=None):
        self.started, self.error, self.count, self.since = [], error, 0, Clock()()

    def named_in(self, text):
        return [repo for repo, name in ((ROOMS, 'room finder'), (PILL, 'notchpill')) if name in text.lower()]

    async def start(self, repo, task, said_go):
        if self.error:
            raise self.error
        self.started.append((repo, task))
        return len(self.started) - 1

    def going(self):
        return self.count > 0

    async def stop(self, sent):
        if sent < self.since:
            return 0
        going, self.count = self.count, 0
        return going


async def say(texted, text, sent, drafting=False, texts_on=True):
    texted.seen(text, sent, str(next(IDS)))
    return await texted.reply(text, sent, drafting=drafting, texts_on=texts_on)


async def reply(texted, clock, text, drafting=False, texts_on=True, arrives=True):
    """One text and its answer, which comes back through the chat like the owner's own texts."""
    clock.advance(2)
    answer = await say(texted, text, clock(), drafting=drafting, texts_on=texts_on)
    if answer is not None and arrives:
        clock.advance(1)
        texted.seen(answer, clock(), str(next(IDS)))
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
    assert await reply(texted, clock, 'go') == BETWEEN and texted._builder.started == []
    assert await reply(texted, clock, 'go') is None  # said once


async def test_a_go_that_arrives_after_a_later_text_still_counts(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()
    assert await reply(texted, clock, 'any unread email?') is None
    assert (await say(texted, 'go', go)).startswith('Started') and texted._builder.started == [(ROOMS, 'Fix Room Finder')]


@pytest.mark.parametrize('words', ['yes', 'cancel'])
async def test_with_a_draft_opened_since_the_words_are_for_the_draft(texted, clock, words):
    await reply(texted, clock, 'Fix Room Finder')
    await reply(texted, clock, 'Draft a reply to Sam')
    assert await reply(texted, clock, words, drafting=True) is None
    assert texted._builder.started == []
    assert await reply(texted, clock, 'go') == (CANCELLED if words == 'cancel' else BETWEEN)


async def test_a_go_that_arrives_after_a_yes_for_a_draft_still_counts(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()
    await reply(texted, clock, 'Draft a reply to Sam')
    assert await reply(texted, clock, 'yes', drafting=True) is None
    assert (await say(texted, 'go', go, drafting=True)).startswith('Started') and texted._builder.started == [(ROOMS, 'Fix Room Finder')]


async def test_the_15_minutes_begin_when_the_question_was_sent(texted, clock):
    question = await say(texted, 'Fix Room Finder', clock())
    clock.advance(20)  # Messages is slow
    texted.seen(question, clock(), str(next(IDS)))
    clock.advance(14 * 60 + 50)
    assert texted.asking(clock()) and (await say(texted, 'go', clock())).startswith('Started')


@pytest.mark.parametrize('words', ['/agent cancel\n/agent ', '/agent cancel \n /agent  ', '/agent stop\n/agent the job'])
async def test_a_cancel_is_known_in_every_form_that_is_read_as_one(texted, clock, words):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()
    clock.advance(1)
    texted.seen(words, clock(), str(next(IDS)))
    assert await say(texted, 'go', go) == CANCELLED and texted._builder.started == []


async def test_a_late_go_starts_nothing(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(16 * 60)
    assert await reply(texted, clock, 'go') is None and texted._builder.started == []


async def test_a_go_in_time_counts_also_when_it_had_to_wait(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(14 * 60)
    go = clock()
    clock.advance(5 * 60)
    assert texted.asking(go) and not texted.asking()
    assert (await say(texted, 'go', go)).startswith('Started') and texted._builder.started == [(ROOMS, 'Fix Room Finder')]


async def test_an_older_job_is_asked_about_once_the_newer_question_has_run_out(texted, clock):
    earlier = clock()
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(16 * 60)
    assert '“Fix NotchPill”' in await say(texted, 'Fix NotchPill', earlier)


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
    await reply(texted, clock, 'Fix Room Finder', arrives=False)
    assert await reply(texted, clock, 'go') == NOT_SEEN and texted._builder.started == []


async def test_a_go_sent_before_the_question_arrived_is_not_taken(texted, clock):
    question = await say(texted, 'Fix Room Finder', clock())
    clock.advance(1)
    early = clock()
    texted.seen('go', early, str(next(IDS)))  # written while the question was still on its way
    clock.advance(1)
    texted.seen(question, clock(), str(next(IDS)))
    assert await texted.reply('go', early, drafting=False, texts_on=True) is None and texted._builder.started == []
    clock.advance(1)
    assert (await say(texted, 'hm', clock())) is None and await reply(texted, clock, 'go') == BETWEEN


async def test_a_go_from_another_device_that_was_sent_before_the_question_is_not_taken(texted, clock):
    earlier = clock()
    await reply(texted, clock, 'Fix Room Finder')
    assert texted.about_something_older('go', earlier)  # it reaches this computer after the question
    assert await say(texted, 'go', earlier) is None and texted._builder.started == [] and texted.asking()


async def test_a_question_that_arrives_after_a_later_note_does_not_hide_it(texted, clock):
    question = await say(texted, 'Fix Room Finder', clock())
    clock.advance(1)
    asked = clock()
    clock.advance(1)
    texted.seen('hold off for now', clock(), str(next(IDS)))
    texted.seen(question, asked, str(next(IDS)))
    assert await reply(texted, clock, 'go') == BETWEEN and texted._builder.started == []


async def test_a_text_from_in_between_that_arrives_after_the_go_still_counts(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    between = clock()
    clock.advance(1)
    texted.seen('go', clock(), str(next(IDS)))  # it waits for its turn
    texted.seen('AgentGate approval: helper wants gmail:send.', between, str(next(IDS)))
    assert await texted.reply('go', clock(), drafting=False, texts_on=True) == BETWEEN and texted._builder.started == []


async def test_a_go_for_an_equal_question_from_before_is_not_taken(texted, clock):
    first, second = clock(), clock() + dt.timedelta(seconds=1)
    clock.advance(1)
    texted.seen('Fix Room Finder', second, str(next(IDS)))  # sent twice before the first question is there
    asked = await say(texted, 'Fix Room Finder', first)
    clock.advance(1)
    texted.seen(asked, clock(), str(next(IDS)))
    again = await texted.reply('Fix Room Finder', second, drafting=False, texts_on=True)  # this question never arrives
    clock.advance(1)
    assert again != asked and await say(texted, 'go', clock()) == NOT_SEEN and texted._builder.started == []


async def test_a_copy_of_the_question_is_not_the_question(texted, clock):
    question = await reply(texted, clock, 'Fix Room Finder')
    for text in ('hold off', question):
        clock.advance(1)
        texted.seen(text, clock(), str(next(IDS)))
    assert await reply(texted, clock, 'go') == BETWEEN and texted._builder.started == []


async def test_a_copy_of_the_question_from_the_same_moment_counts_as_one_more_text(texted, clock):
    question = await reply(texted, clock, 'Fix Room Finder')
    texted.seen(question, clock(), 'copy')
    assert await reply(texted, clock, 'go') == BETWEEN and texted._builder.started == []


async def test_stop_is_for_the_open_draft_only_when_nothing_is_going(texted, clock):
    assert await reply(texted, clock, 'stop the job', drafting=True) is None
    texted._builder.count = 1
    assert await reply(texted, clock, 'stop the job', drafting=True) == 'Stopped.'


async def test_a_stop_after_a_go_that_waits_counts_for_that_job_too(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()
    texted.seen('go', go, 'go')
    clock.advance(1)
    texted._builder.count = 1
    assert await say(texted, 'stop the job', clock()) == 'Stopped.'
    await texted.reply('go', go, drafting=False, texts_on=True)
    assert texted._builder.started == []


async def test_a_stop_from_before_the_job_that_is_going_says_so(texted, clock):
    earlier = clock()
    clock.advance(60)
    texted._builder.count, texted._builder.since = 1, clock()
    assert await say(texted, 'stop the job', earlier) == OLD_STOP and texted._builder.count == 1


async def test_a_late_go_for_the_first_of_two_equal_questions_is_not_taken(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    first = clock()
    await reply(texted, clock, 'Fix Room Finder', arrives=False)
    assert await say(texted, 'go', first) is None and texted._builder.started == [] and texted.asking()


@pytest.mark.parametrize('cancel', ['cancel', '/agent cancel'])
async def test_a_cancel_after_the_go_counts_while_both_wait(texted, clock, cancel):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()
    texted.seen('go', go, str(next(IDS)))
    clock.advance(1)
    texted.seen(cancel, clock(), str(next(IDS)))
    assert await texted.reply('go', go, drafting=False, texts_on=True) == CANCELLED and texted._builder.started == []


async def test_old_texts_that_arrive_late_do_not_push_out_a_cancel(texted, clock):
    earlier = clock()
    clock.advance(60)
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()
    texted.seen('go', go, str(next(IDS)))
    clock.advance(1)
    texted.seen('cancel', clock(), str(next(IDS)))
    for number in range(1500):
        texted.seen(f'old {number}', earlier, str(next(IDS)))
    assert len(texted._texts) == 1000
    assert await texted.reply('go', go, drafting=False, texts_on=True) == CANCELLED and texted._builder.started == []


async def test_a_cancel_with_agent_in_front_counts_while_the_job_waits(texted, clock):
    asked = clock()
    texted.seen('/agent Fix Room Finder', asked, str(next(IDS)))
    clock.advance(1)
    texted.seen('/agent cancel', clock(), str(next(IDS)))
    assert await texted.reply('Fix Room Finder', asked, drafting=False, texts_on=True) == CANCELLED


@pytest.mark.parametrize('late, going, answer', [('stop the job', 1, 'Stopped.'), ('stop the job', 0, 'No job was going.'), ('any unread email?', 0, None)])
async def test_an_older_text_that_arrives_late_leaves_the_question_open(texted, clock, late, going, answer):
    earlier = clock()
    texted._builder.count = going
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()  # sent before the older text is answered
    clock.advance(1)
    assert await say(texted, late, earlier) == answer and texted.asking()
    if answer:
        texted.seen(answer, clock(), str(next(IDS)))
    assert (await say(texted, 'go', go)).startswith('Started') and texted._builder.started == [(ROOMS, 'Fix Room Finder')]


async def test_an_older_job_that_arrives_late_does_not_replace_the_question(texted, clock):
    earlier = clock()
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    go = clock()
    clock.advance(1)
    assert await say(texted, 'Fix NotchPill', earlier) == LATE_JOB
    texted.seen(LATE_JOB, clock(), str(next(IDS)))
    assert (await say(texted, 'go', go)).startswith('Started') and texted._builder.started == [(ROOMS, 'Fix Room Finder')]
    assert '“Fix NotchPill”' in await reply(texted, clock, 'Fix NotchPill')


async def test_a_newer_job_replaces_the_question(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    await reply(texted, clock, 'Fix NotchPill')
    await reply(texted, clock, 'go')
    assert texted._builder.started == [(PILL, 'Fix NotchPill')]


async def test_a_go_after_the_answer_to_an_older_text_is_not_taken(texted, clock):
    earlier = clock()
    texted._builder.count = 1
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    texted.seen(await say(texted, 'stop the job', earlier), clock(), str(next(IDS)))
    assert await reply(texted, clock, 'go') == BETWEEN and texted._builder.started == []


async def test_a_stop_after_the_job_closes_its_question(texted, clock):
    await reply(texted, clock, 'Fix Room Finder')
    await reply(texted, clock, 'stop the job')
    assert not texted.asking()


async def test_a_cancel_after_the_job_counts_whenever_it_arrives(texted, clock):
    asked = clock()
    texted.seen('Fix Room Finder', asked, str(next(IDS)))  # it waits for its turn
    clock.advance(1)
    texted.seen('cancel', clock(), str(next(IDS)))
    assert await texted.reply('Fix Room Finder', asked, drafting=False, texts_on=True) == CANCELLED and not texted.asking()
    clock.advance(1)
    question = await say(texted, 'Fix Room Finder', clock())
    clock.advance(1)
    cancelled = clock()
    clock.advance(1)
    texted.seen(question, clock(), str(next(IDS)))
    assert not texted.about_something_older('cancel', cancelled)
    assert await say(texted, 'cancel', cancelled) == CANCELLED


async def test_an_old_text_that_arrives_late_does_not_hide_the_question(texted, clock):
    earlier = clock()
    await reply(texted, clock, 'Fix Room Finder')
    texted.seen('a note from this morning', earlier, str(next(IDS)))
    assert (await reply(texted, clock, 'go')).startswith('Started')


@pytest.mark.parametrize('between', ['hold off for now', 'AgentGate approval: helper wants gmail:send.', None])
async def test_a_go_after_another_text_is_not_taken(texted, clock, between):
    await reply(texted, clock, 'Fix Room Finder')
    clock.advance(1)
    texted.seen(between, clock(), str(next(IDS)))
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
    texted._builder.count = 2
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
        world.queue.put_nowait(event(clock, 601, 'Room Finder was slow today'))  # a note to self
        world.queue.put_nowait(event(clock, 602, '/agent Fix Room Finder'))
        await wait_until(lambda: len(world.sent) == 1)
        assert '“go”' in world.sent[0][1]
        clock.advance(5)
        world.queue.put_nowait(event(clock, 6025, world.sent[0][1]))  # its own text comes back
        clock.advance(5)
        world.queue.put_nowait(event(clock, 603, 'go', from_me=False))
        world.queue.put_nowait(event(clock, 604, 'go', chat_id=SELF_CHAT + 1))
        world.queue.put_nowait(event(clock, 605, 'Go'))
        world.queue.put_nowait(event(clock, 605, 'Go'))
        clock.advance(1)
        world.queue.put_nowait(event(clock, 606, 'yes'))
        await wait_until(lambda: len(world.sent) == 2)
        world.queue.put_nowait(event(clock, 607, '/agent hello'))
        await wait_until(lambda: len(world.sent) == 3)
        assert builder.started == [(ROOMS, 'Fix Room Finder')] and model.prompts == ['hello']
    finally:
        await service.stop()


@pytest.mark.parametrize('late', ['cancel', '/agent cancel', 'go', '/agent stop the job'])
async def test_a_late_word_from_before_the_question_leaves_it_open(tmp_path, registry, late):  # noqa: F811
    world, clock, builder = FakeWorld(), Clock(), FakeBuilder()
    service = make_service(tmp_path, world, clock, registry=registry, model=FakeModel(), builder=builder)
    await pair(service, world)
    await service.enable()
    world.sent.clear()
    try:
        clock.advance(60)
        world.queue.put_nowait(event(clock, 600, '/agent Fix Room Finder'))
        await wait_until(lambda: len(world.sent) == 1)
        clock.advance(5)
        world.queue.put_nowait(event(clock, 601, world.sent[0][1]))
        builder.count = 1  # another job
        world.queue.put_nowait({**event(clock, 602, late), 'date': clock.now - dt.timedelta(seconds=30)})
        stopped = 'stop' in late
        await wait_until(lambda: len(world.sent) == 1 + stopped)
        clock.advance(5)
        world.queue.put_nowait(event(clock, 603, 'go'))
        await wait_until(lambda: len(world.sent) == 2 + stopped)
        assert builder.count == (not stopped) and world.sent[-1][1].startswith('Started') and builder.started == [(ROOMS, 'Fix Room Finder')]
    finally:
        await service.stop()


@pytest.mark.parametrize('why', ['limit', 'busy'])
async def test_a_stop_waits_for_nothing(tmp_path, registry, why):  # noqa: F811
    free = asyncio.Event()

    class Model(FakeModel):
        async def answer(self, prompt, context, history='', style=''):
            if why == 'busy':
                await free.wait()
            return 'Hello.'
    world, clock, builder = FakeWorld(), Clock(), FakeBuilder()
    service = make_service(tmp_path, world, clock, registry=registry, model=Model(), builder=builder)
    await pair(service, world)
    await service.enable()
    world.sent.clear()
    try:
        if why == 'limit':
            while service._limiter.admit(clock()) == 'accept':
                pass
        builder.count = 1
        world.queue.put_nowait(event(clock, 600, '/agent hello'))
        clock.advance(1)
        world.queue.put_nowait(event(clock, 601, '/agent stop the job'))
        await wait_until(lambda: any(text == 'Stopped.' for _, text, *_ in world.sent))
        assert builder.count == 0
    finally:
        free.set()
        await service.stop()


@pytest.mark.parametrize('words', ['Go ahead.', 'Never  mind.', 'go\n ahead', 'Stop the job.', 'cancel  all my jobs'])
async def test_an_answer_never_reads_as_a_go(tmp_path, registry, words):  # noqa: F811
    class Model(FakeModel):
        async def answer(self, prompt, context, history='', style=''):
            return words
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry, model=Model(), builder=FakeBuilder())
    await pair(service, world)
    await service.enable()
    world.sent.clear()
    try:
        world.queue.put_nowait(event(clock, 600, '/agent may I?'))
        await wait_until(lambda: world.sent)
        assert world.sent[0][1] == f'AgentGate says: {words}'
    finally:
        await service.stop()
