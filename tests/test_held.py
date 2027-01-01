"""Requests from a job that wait for the owner while the agent goes on."""
import asyncio
import datetime as dt
import sqlite3
import threading
import time
from contextlib import asynccontextmanager

import pytest
from fastmcp import Client

from broker import held as held_module
from broker.access import Dispatch
from broker.agent_registry import AgentRegistry
from broker.approval import ApprovalQueue, Hold, holding
from broker.held import MAX_HELD
from broker.jobs import JobError, Jobs, summary
from broker.notifier import describe
from tests.test_dashboard import dashboard, pending

SEND = {'tool': 'gmail.send_draft', 'arguments': {'draft_id': 'draft-1'}}


class World:
    """One agent with a job on a broker with sample mail."""

    def __init__(self, parts, agent, tmp_path):
        self.client, self.broker, self.service, self.tools, *_ = parts
        self.agent = agent
        self.broker.jobs = self.jobs = Jobs(AgentRegistry(tmp_path / 'agents.sqlite3'))

    async def call(self, name, /, **values):
        return (await self.agent.call_tool(name, values)).data

    async def start(self):
        return (await self.call('jobs.start', title='Night work'))['data']['job_id']

    async def answer(self, approved):
        request = self.broker.approvals.get_pending()
        return await self.client.post('/api/approval', json={'id': request.request_id, 'approved': approved})

    async def ended(self, job_id):
        for _ in range(300):
            request, = (await self.call('jobs.list', job_id=job_id))['data'][0]['requests']
            if request['status'] != 'waiting':
                return request
            await asyncio.sleep(0.01)
        raise AssertionError('the request did not end')


@asynccontextmanager
async def opened(tmp_path):
    async with dashboard(tmp_path) as parts:
        async with Client(parts[4]) as agent:
            yield World(parts, agent, tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize('approve', [True, False])
async def test_the_agent_goes_on_and_nothing_is_sent_before_the_owner_approves(tmp_path, approve):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        answer = await world.call('jobs.request', job_id=job_id, **SEND)
        assert answer['ok'] and answer['data']['status'] == 'waiting'
        await world.call('jobs.finish', job_id=job_id, outcome='done', results=[])  # the agent ends, the request stays
        status = (await world.client.get('/api/status')).json()['data']
        assert status['pending']['job'] == 'Night work' and status['pending']['preview']['to'] == ['recipient@example.test']
        left = dt.datetime.fromisoformat(status['pending']['expires_at']) - dt.datetime.now(dt.timezone.utc)
        assert dt.timedelta(hours=23) < left <= dt.timedelta(hours=24)
        sends = lambda: [call for call in world.service.calls if call[1] == 'send']
        assert sends() == []
        assert (await world.answer(approve)).status_code == 200
        request = await world.ended(job_id)
        assert request['status'] == ('done' if approve else 'refused') and request['result']['ok'] is approve
        assert len(sends()) == int(approve)
        job, = (await world.client.get('/api/jobs')).json()['data']['jobs']
        assert job['requests'][0]['status'] == request['status']


@pytest.mark.asyncio
async def test_only_changes_that_always_ask_can_wait_and_only_in_an_own_job(tmp_path):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        for values in ({'tool': 'gmail.read', 'arguments': {}}, {'tool': 'jobs.request', 'arguments': {}},
                       {'tool': 'credential.request', 'arguments': {'credential': 'x'}}, {'tool': 'policy.add', 'arguments': {}},
                       {**SEND, 'arguments': {'draft_id': 'draft-1', 'agent': 'other'}}, {**SEND, 'arguments': {'nonsense': 1}}):
            assert (await world.call('jobs.request', job_id=job_id, **values))['ok'] is False
        assert (await world.call('jobs.request', job_id='unknown', **SEND))['ok'] is False
        await world.call('jobs.finish', job_id=job_id, outcome='done', results=[])
        assert (await world.call('jobs.request', job_id=job_id, **SEND))['ok'] is False
        assert world.broker.approvals.pending_count() == 0


@pytest.mark.asyncio
async def test_a_changed_mode_or_a_removed_job_ends_what_waits(tmp_path):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        await world.call('jobs.request', job_id=job_id, **SEND)
        world.broker.toggle_mode()
        assert (await world.ended(job_id))['status'] == 'refused'
        second = await world.start()
        answer = await world.call('jobs.request', job_id=second, **SEND)
        for _ in range(2):  # in MANUAL mode opening the draft is asked first
            if world.broker.approvals.get_pending().credential == 'gmail:draft':
                await world.answer(True)
                await pending(world.broker)
        assert answer['ok'] and world.broker.approvals.pending_count() == 1
        assert (await world.client.post('/api/job-remove', json={'job_id': second})).status_code == 200
        assert world.broker.approvals.pending_count() == 0


@pytest.mark.asyncio
async def test_one_agent_cannot_leave_requests_without_end(tmp_path):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        world.broker.held._tasks.update({asyncio.create_task(asyncio.sleep(0.5)): Hold('local-agent', job_id, None) for _ in range(MAX_HELD)})
        answer = await world.call('jobs.request', job_id=job_id, **SEND)
        assert answer['ok'] is False and 'Too many' in answer['reason']


def test_what_waited_ends_when_agentgate_starts_again(tmp_path):
    registry = AgentRegistry(tmp_path / 'agents.sqlite3')
    jobs = Jobs(registry)
    job_id = jobs.start('helper', 'T', '')['job_id']
    jobs.hold('helper', job_id, 'gmail.send_draft')
    assert Jobs(registry).for_agent('helper')[0]['requests'][0]['status'] == 'stopped'


@pytest.mark.asyncio
async def test_a_held_request_runs_out_by_the_clock_and_comes_after_the_others(monkeypatch):
    queue = ApprovalQueue()
    hold = Hold('helper', 'job', dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=0.3), job='T')

    async def held():
        holding.set(hold)
        return await queue.submit('helper', 'gmail:send', timeout=0.01)
    waiting = asyncio.create_task(held())
    await hold.asked.wait()
    await asyncio.sleep(0.05)
    assert not waiting.done()  # the usual limit does not apply
    other = asyncio.create_task(queue.submit('helper', 'github:write', timeout=5))
    await asyncio.sleep(0)
    assert [request.credential for request in queue.waiting()] == ['github:write', 'gmail:send']
    assert 'Answer by' not in describe([queue.waiting()[1]])
    with pytest.raises(asyncio.TimeoutError):
        await waiting
    assert hold.answer == 'expired'
    queue.resolve(queue.get_pending(), False)
    assert await other is False


@pytest.mark.asyncio
async def test_a_request_past_its_time_cannot_be_approved_after_the_computer_slept(monkeypatch):
    queue = ApprovalQueue()
    hold = Hold('helper', 'job', dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1))

    async def held():
        holding.set(hold)
        return await queue.submit('helper', 'gmail:send')
    waiting = asyncio.create_task(held())
    await hold.asked.wait()
    request = queue.get_pending()
    hold.until = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)  # as if it had slept past it
    assert queue.find(request.request_id) is None and queue.get_pending() is None
    waiting.cancel()


def test_the_summary_says_what_waits_for_approval():
    job = {'title': 'T', 'agent': 'a', 'status': 'done', 'questions': [], 'checks': None, 'results': [],
           'requests': [{'status': 'waiting'}, {'status': 'done'}]}
    assert 'Waits for your approval: 1 request.' in summary([job])


def sends(world):
    return [call for call in world.service.calls if call[1] == 'send']


@pytest.mark.asyncio
async def test_a_mode_change_while_the_request_is_prepared_ends_it(tmp_path, monkeypatch):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        entered, go_on, hold = threading.Event(), threading.Event(), world.jobs.hold

        def slow(*arguments):
            entered.set()
            go_on.wait(5)
            return hold(*arguments)
        monkeypatch.setattr(world.jobs, 'hold', slow)
        asking = asyncio.create_task(world.call('jobs.request', job_id=job_id, **SEND))
        await asyncio.to_thread(entered.wait, 5)
        world.broker.toggle_mode()
        world.broker.toggle_mode()  # back as it was, and still a change
        go_on.set()
        assert (await asking)['ok'] is False
        assert world.broker.approvals.pending_count() == 0 and sends(world) == []


@pytest.mark.asyncio
async def test_removing_the_job_stops_an_approved_send_that_has_not_gone_out(tmp_path, monkeypatch):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        entered, go_on, call = threading.Event(), threading.Event(), world.tools.gmail.call

        def slow(operation, **arguments):
            if operation == 'send':
                entered.set()
                go_on.wait(5)
            return call(operation, **arguments)
        monkeypatch.setattr(world.tools.gmail, 'call', slow)
        await world.call('jobs.request', job_id=job_id, **SEND)
        await world.answer(True)
        await asyncio.to_thread(entered.wait, 5)
        assert (await world.client.post('/api/job-remove', json={'job_id': job_id})).status_code == 200
        go_on.set()
        async with asyncio.timeout(5):
            while world.broker.held._tasks:
                await asyncio.sleep(0.01)
        assert sends(world) == []


@pytest.mark.asyncio
async def test_a_lost_reply_is_uncertain_and_not_a_failure(tmp_path, monkeypatch):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        call = world.tools.gmail.call

        def lost(operation, **arguments):
            result = call(operation, **arguments)
            if operation == 'send':
                raise TimeoutError('lost')
            return result
        monkeypatch.setattr(world.tools.gmail, 'call', lost)
        await world.call('jobs.request', job_id=job_id, **SEND)
        await world.answer(True)
        request = await world.ended(job_id)
        assert request['status'] == 'uncertain' and 'check Gmail' in request['result']['reason']


@pytest.mark.asyncio
async def test_a_waiting_draft_can_still_be_sent_by_the_owner_and_goes_out_once(tmp_path):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        await world.call('jobs.request', job_id=job_id, **SEND)
        again = await world.call('jobs.request', job_id=job_id, **SEND)
        assert again['ok'] is False and 'in progress' in again['reason']
        own = asyncio.create_task(world.client.post('/api/send', json={'draft_id': 'draft-1'}))
        async with asyncio.timeout(5):
            while world.broker.approvals.pending_count() < 2:
                await asyncio.sleep(0.01)
        assert world.broker.approvals.get_pending().agent == 'operator'
        await world.answer(True)
        assert (await own).json()['ok'] and len(sends(world)) == 1
        await world.answer(True)
        async with asyncio.timeout(5):
            while world.broker.held._tasks:
                await asyncio.sleep(0.01)
        job, = (await world.call('jobs.list', job_id=job_id))['data']
        assert job['requests'][0]['status'] == 'failed' and len(sends(world)) == 1


@pytest.mark.asyncio
async def test_nothing_goes_out_once_the_removal_is_saved(tmp_path, monkeypatch):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        entered, go_on, call, remove = threading.Event(), threading.Event(), world.tools.gmail.call, world.jobs.remove

        def slow(operation, **arguments):
            if operation == 'send':
                entered.set()
                go_on.wait(5)
            return call(operation, **arguments)

        def removed(job):
            remove(job)
            go_on.set()  # the send goes on before the app hears that the job is gone
            deadline = time.monotonic() + 5
            while world.broker.audit_decisions('gmail:send') < 1 and sends(world) == [] and time.monotonic() < deadline:
                time.sleep(0.01)
        decided = []
        log = world.broker.audit.log
        monkeypatch.setattr(world.broker.audit, 'log', lambda **row: (decided.append(row), log(**row))[1])
        world.broker.audit_decisions = lambda name: sum(
            row['credential_requested'] == name and row['policy_matched'] == 'send' for row in decided)
        monkeypatch.setattr(world.tools.gmail, 'call', slow)
        monkeypatch.setattr(world.jobs, 'remove', removed)
        await world.call('jobs.request', job_id=job_id, **SEND)
        await world.answer(True)
        await asyncio.to_thread(entered.wait, 5)
        assert (await world.client.post('/api/job-remove', json={'job_id': job_id})).status_code == 200
        assert sends(world) == [] and [row['decision'] for row in decided if row['policy_matched'] == 'send'] == ['denied']


@pytest.mark.asyncio
@pytest.mark.parametrize('broken, status', [('snapshot', 'failed'), ('audit', 'uncertain')])
async def test_an_unexpected_error_is_uncertain_only_after_the_change_went_out(tmp_path, monkeypatch, broken, status):
    async with opened(tmp_path) as world:
        world.broker.set_mode('manual')
        job_id = await world.start()
        call, log = world.tools.gmail.call, world.broker.audit.log

        def provider(operation, **arguments):
            if operation == broken:
                raise RuntimeError('private')
            return call(operation, **arguments)

        def audit(**row):
            if broken == 'audit' and row['policy_matched'] == 'send':
                raise OSError('private')
            return log(**row)
        monkeypatch.setattr(world.tools.gmail, 'call', provider)
        monkeypatch.setattr(world.broker.audit, 'log', audit)
        await world.call('jobs.request', job_id=job_id, **SEND)
        await world.answer(True)  # to read the draft
        if broken == 'audit':
            await pending(world.broker)
            await world.answer(True)
        request = await world.ended(job_id)
        assert request['status'] == status and 'private' not in str(request)
        assert len(sends(world)) == (broken == 'audit')


@pytest.mark.asyncio
async def test_the_newest_request_is_the_one_that_came_last():
    queue = ApprovalQueue()

    async def held():
        holding.set(Hold('helper', 'job', dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)))
        return await queue.submit('helper', 'gmail:send', connected=True)
    first = asyncio.create_task(held())
    await asyncio.sleep(0)
    second = asyncio.create_task(queue.submit('helper', 'github:write', connected=True))
    await asyncio.sleep(0)
    both, alone = describe(queue.waiting()), describe(queue.waiting()[:1])
    assert queue.waiting()[0].credential == 'github:write' and both.endswith('Newest: ' + alone)
    first.cancel()
    second.cancel()


@pytest.mark.asyncio
async def test_a_removal_after_the_last_check_still_stops_the_send(tmp_path, monkeypatch):
    reached, go_on, start = threading.Event(), threading.Event(), Dispatch.start

    def paused(dispatch):
        reached.set()
        go_on.wait(5)
        return start(dispatch)
    monkeypatch.setattr(Dispatch, 'start', paused)
    async with opened(tmp_path) as world:
        job_id = await world.start()
        await world.call('jobs.request', job_id=job_id, **SEND)
        await world.answer(True)
        assert await asyncio.to_thread(reached.wait, 5)
        assert (await world.client.post('/api/job-remove', json={'job_id': job_id})).status_code == 200
        go_on.set()
        async with asyncio.timeout(5):
            while world.broker.held._tasks:
                await asyncio.sleep(0.01)
        assert sends(world) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('saved', [True, False])
async def test_a_job_that_is_being_removed_takes_no_new_request(tmp_path, monkeypatch, saved):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        entered, go_on, remove = threading.Event(), threading.Event(), world.jobs.remove

        def slow(job):
            entered.set()
            go_on.wait(5)
            if not saved:
                raise JobError('not now')
            remove(job)
        monkeypatch.setattr(world.jobs, 'remove', slow)
        removing = asyncio.create_task(world.client.post('/api/job-remove', json={'job_id': job_id}))
        assert await asyncio.to_thread(entered.wait, 5)
        assert (await world.call('jobs.request', job_id=job_id, **SEND))['ok'] is False
        assert world.broker.approvals.pending_count() == 0
        go_on.set()
        assert (await removing).status_code == (200 if saved else 404)
        # A job that stays takes requests again.
        assert (await world.call('jobs.request', job_id=job_id, **SEND))['ok'] is not saved


@pytest.mark.asyncio
async def test_a_result_is_saved_as_soon_as_the_file_can_be_written_again(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(held_module, 'SAVE_AGAIN', 0.001)
    monkeypatch.setattr(held_module, 'SAVE_AGAIN_MOST', 0.01)
    async with opened(tmp_path) as world:
        job_id = await world.start()
        end, tries = world.jobs.end_request, []

        def busy(*arguments):
            tries.append(arguments)
            if len(tries) < 12:
                raise sqlite3.OperationalError('locked')
            return end(*arguments)
        monkeypatch.setattr(world.jobs, 'end_request', busy)
        await world.call('jobs.request', job_id=job_id, **SEND)
        await world.answer(True)
        assert (await world.ended(job_id))['status'] == 'done'
        assert len(sends(world)) == 1 and capsys.readouterr().err.count('could not be saved yet') == 1


@pytest.mark.asyncio
async def test_an_answer_after_the_time_ran_out_is_not_a_yes(tmp_path):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        await world.call('jobs.request', job_id=job_id, **SEND)
        shown = world.broker.approvals.get_pending()  # as a terminal that was waiting for its line holds it
        now = dt.datetime.now(dt.timezone.utc)
        shown.hold.until = now - dt.timedelta(seconds=1)
        world.broker.approvals.resolve(shown, True)
        assert not shown.future.done()
        world.broker.approvals.resolve(shown, False)
        assert (await world.ended(job_id))['status'] == 'refused' and sends(world) == []


def test_a_result_that_is_not_saved_yet_is_already_shown(tmp_path, monkeypatch):
    jobs = Jobs(AgentRegistry(tmp_path / 'agents.sqlite3'))
    job_id = jobs.start('helper', 'T', '')['job_id']
    request_id, _ = jobs.hold('helper', job_id, 'gmail.send_draft')
    opened_file = jobs._open

    def busy():
        raise sqlite3.OperationalError('locked')
    monkeypatch.setattr(jobs, '_open', busy)
    with pytest.raises(sqlite3.OperationalError):
        jobs.end_request(request_id, 'done', {'ok': True})
    monkeypatch.setattr(jobs, '_open', opened_file)
    assert jobs.all()[0]['requests'][0]['status'] == 'done' and 'Waits for' not in summary(jobs.all())
    jobs.end_request(request_id, 'done', {'ok': True})
    assert jobs._ended == {} and jobs.all()[0]['requests'][0]['result'] == {'ok': True}


@pytest.mark.asyncio
async def test_a_request_that_failed_is_never_called_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr(held_module, 'SAVE_AGAIN', 0.01)
    async with opened(tmp_path) as world:
        job_id = await world.start()
        end = world.jobs.end_request
        busy = [True]

        def save(*arguments):
            if busy[0]:
                raise sqlite3.OperationalError('locked')
            return end(*arguments)
        monkeypatch.setattr(world.jobs, 'end_request', save)
        answer = await world.call('jobs.request', job_id=job_id, tool='gmail.send_draft', arguments={'nonsense': 1})
        assert answer['ok'] is False and 'do not fit' in answer['reason']
        busy[0] = False
        assert (await world.ended(job_id))['status'] == 'failed'


@pytest.mark.asyncio
async def test_the_app_is_told_when_its_answer_came_too_late(tmp_path, monkeypatch):
    async with opened(tmp_path) as world:
        job_id = await world.start()
        await world.call('jobs.request', job_id=job_id, **SEND)
        request = world.broker.approvals.get_pending()

        def find(_request_id):
            request.hold.until = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
            return request
        monkeypatch.setattr(world.broker.approvals, 'find', find)
        late = await world.client.post('/api/approval', json={'id': request.request_id, 'approved': True})
        assert late.status_code == 409 and sends(world) == []
