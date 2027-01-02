import asyncio
import datetime as dt
import json
import re
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from fastmcp import Client

from broker.agent_registry import AgentRegistry
from broker.integrations.github import GitHubError
from broker.integrations.http_headers import answered
from broker.jobs import MAX_QUESTIONS, MAX_WORKING, JobChecker, JobError, Jobs, answer_code, check_pull, summary
from tests.test_dashboard import dashboard

UTC = dt.timezone.utc
NOON = dt.datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
LINK = 'https://github.com/owner/repo/pull/7'


class Clock:
    def __init__(self, now=NOON):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **time):
        self.now += dt.timedelta(**time)


class FakeGitHub:
    def __init__(self, pull=None, runs=(), error=None, runs_error=None):
        self.pull = {'state': 'open', 'merged': False, 'draft': False, 'mergeable': True, 'head': {'sha': 'a' * 40, 'ref': 'fix'}, **(pull or {})}
        self.runs, self.error, self.runs_error, self.calls = list(runs), error, runs_error, []

    def call(self, operation, before_dispatch=None, **arguments):
        if before_dispatch is not None:
            before_dispatch()
        self.calls.append((operation, arguments))
        if operation == 'pull':
            if self.error:
                raise self.error
            return self.pull
        if self.runs_error:
            raise self.runs_error
        start = (arguments['page'] - 1) * arguments['limit']
        return self.runs[start:start + arguments['limit']]


def run(status='completed', conclusion='success', name='Tests', at='2027-01-01T10:00:00Z', event='pull_request', workflow=1, number=1, pulls=(7,), branch='fix'):
    return {'pull_requests': list(pulls), 'head_branch': branch, 'id': number, 'workflow_id': workflow, 'name': name, 'event': event, 'status': status, 'conclusion': conclusion, 'created_at': at}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def jobs(tmp_path, clock):
    return Jobs(AgentRegistry(tmp_path / 'agents.sqlite3'), clock)


def finished(jobs, title='Fix it', agent='helper', outcome='done', link=LINK):
    job_id = jobs.start(agent, title, '')['job_id']
    jobs.finish(agent, job_id, outcome, [{'text': 'It works', **({'pull_request': link} if link else {})}], '')
    return job_id


def test_a_job_from_start_to_answer(jobs, clock):
    job_id = jobs.start('helper', ' Fix it ', 'Make it work')['job_id']
    jobs.ask('helper', job_id, 'Blue or red?', 'Blue')
    assert jobs.open_questions == 1
    question = jobs.all()[0]['questions'][0]
    jobs.answer(question['id'], 'Red')
    assert jobs.open_questions == 0
    with pytest.raises(JobError):
        jobs.answer(question['id'], 'Blue')
    clock.advance(minutes=5)
    jobs.finish('helper', job_id, 'done', [{'text': 'Painted', 'pull_request': LINK}], 'Not on a phone')
    job, = jobs.all()
    assert (job['title'], job['status'], job['not_checked'], job['settled']) == ('Fix it', 'done', 'Not on a phone', False)
    assert job['finished_at'] == '2027-01-01T12:05:00Z'
    mine, = jobs.for_agent('helper')
    assert mine['results'] == [{'text': 'Painted', 'pull_request': LINK}] and mine['not_checked'] == 'Not on a phone'
    assert mine['questions'] == [{'text': 'Blue or red?', 'suggestion': 'Blue', 'answer': 'Red'}]


def test_an_agent_reaches_only_its_own_jobs_and_never_sees_the_checks(jobs):
    job_id = finished(jobs)
    jobs.save_checks(job_id, [{'verdict': 'problem', 'text': 'private finding'}], pending=False, settled=True)
    assert jobs.for_agent('other') == []
    assert 'private finding' not in json.dumps(jobs.for_agent('helper'))
    working = jobs.start('helper', 'Second', '')['job_id']
    for call in (lambda: jobs.ask('other', working, 'Q', ''), lambda: jobs.finish('other', working, 'done', [], '')):
        with pytest.raises(JobError, match='no job'):
            call()


def test_a_finished_job_cannot_be_rewritten(jobs):
    job_id = finished(jobs)
    with pytest.raises(JobError, match='already finished'):
        jobs.finish('helper', job_id, 'done', [{'text': 'Something else'}], '')
    with pytest.raises(JobError, match='already finished'):
        jobs.ask('helper', job_id, 'Q', '')


@pytest.mark.parametrize('results', [
    'text', [{}], [{'text': ''}], [{'text': 'x' * 1001}], [{'text': 'x', 'extra': 1}], [{'text': 'x'}] * 11,
    [{'text': 'x', 'pull_request': 'https://github.com.evil.example/owner/repo/pull/7'}],
    [{'text': 'x', 'pull_request': 'http://github.com/owner/repo/pull/7'}],
    [{'text': 'x', 'pull_request': 'https://github.com/owner/repo/issues/7'}],
    [{'text': 'x', 'pull_request': LINK + '?a=b'}], [{'text': 'x', 'pull_request': LINK + '\n'}],
    [{'text': 'x', 'pull_request': ['a']}],
])
def test_reports_that_cannot_be_right_are_refused(jobs, results):
    job_id = jobs.start('helper', 'Fix it', '')['job_id']
    with pytest.raises(JobError):
        jobs.finish('helper', job_id, 'done', results, '')
    assert jobs.all()[0]['status'] == 'working'


def test_one_agent_cannot_fill_the_list(jobs):
    job_id = jobs.start('helper', 'First', '')['job_id']
    for _ in range(MAX_QUESTIONS):
        jobs.ask('helper', job_id, 'Q', '')
    with pytest.raises(JobError):
        jobs.ask('helper', job_id, 'Q', '')
    for _ in range(MAX_WORKING - 1):
        jobs.start('helper', 'More', '')
    with pytest.raises(JobError):
        jobs.start('helper', 'Too many', '')
    jobs.start('other', 'Still possible', '')


def test_old_finished_jobs_go_away_but_not_with_an_open_question(jobs, monkeypatch):
    monkeypatch.setattr('broker.jobs.KEEP_FINISHED', 2)
    first = jobs.start('helper', 'Oldest', '')['job_id']
    jobs.ask('helper', first, 'Q', '')
    jobs.finish('helper', first, 'stuck', [], '')
    for _ in range(3):
        jobs.clock.advance(minutes=1)
        finished(jobs)
    jobs.start('helper', 'New', '')
    assert [job['title'] for job in jobs.all()] == ['New', 'Fix it', 'Fix it', 'Oldest'] and jobs.open_questions == 1
    jobs.answer(jobs.all()[-1]['questions'][0]['id'], 'Yes')
    jobs.start('helper', 'Newer', '')
    assert jobs.for_agent('helper', first)[0]['questions'][0]['answer'] == 'Yes'  # a new answer is still to be read
    for _ in range(3):
        jobs.clock.advance(minutes=1)
        finished(jobs)
    jobs.start('helper', 'Newest', '')
    assert 'Oldest' not in [job['title'] for job in jobs.all()] and len(jobs.all()) == 5


def test_an_agent_still_sees_an_old_job_it_has_not_finished(jobs):
    first = jobs.start('helper', 'Long one', '')['job_id']
    answered_late = jobs.start('helper', 'Stuck', '')['job_id']
    jobs.ask('helper', answered_late, 'Q', '')
    jobs.finish('helper', answered_late, 'stuck', [], '')
    for _ in range(50):
        jobs.clock.advance(minutes=1)
        finished(jobs)
    assert jobs.for_agent('helper')[0]['job_id'] == first
    jobs.clock.advance(minutes=1)
    jobs.answer(next(job for job in jobs.all() if job['id'] == answered_late)['questions'][0]['id'], 'Go on')
    assert jobs.for_agent('helper')[1]['job_id'] == answered_late
    for _ in range(50):
        jobs.clock.advance(minutes=1)
        finished(jobs)
    asked, = jobs.for_agent('helper', answered_late)
    assert asked['questions'][0]['answer'] == 'Go on'
    with pytest.raises(JobError, match='no job'):
        jobs.for_agent('other', answered_late)


@pytest.mark.asyncio
async def test_a_stopped_lookup_asks_github_nothing_more(jobs):
    asked, go_on = threading.Event(), threading.Event()

    class SlowGitHub(FakeGitHub):
        def call(self, operation, **arguments):
            asked.set()
            go_on.wait(3)
            return super().call(operation, **arguments)
    github = SlowGitHub()
    finished(jobs)
    task = asyncio.create_task(JobChecker(jobs, github).check())
    await asyncio.to_thread(asked.wait, 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go_on.set()
    await asyncio.sleep(0.1)
    assert github.calls == []  # not even the one that was waiting for its turn


def test_a_change_that_was_not_saved_does_not_count(jobs, monkeypatch):
    jobs.ask('helper', jobs.start('helper', 'T', '')['job_id'], 'Q', '')
    connect = jobs._file._connect

    def impatient():
        conn = connect()
        conn.execute('PRAGMA busy_timeout=50')
        return conn
    monkeypatch.setattr(jobs._file, '_connect', impatient)
    reader = connect()
    reader.execute('BEGIN')
    reader.execute('SELECT * FROM jobs').fetchone()
    with pytest.raises(sqlite3.OperationalError):
        jobs.answer(jobs.all()[0]['questions'][0]['id'], 'Yes')
    assert jobs.open_questions == 1
    reader.close()
    jobs.answer(jobs.all()[0]['questions'][0]['id'], 'Yes')
    assert jobs.open_questions == 0


@pytest.mark.asyncio
async def test_a_cancelled_change_is_still_logged_and_a_revoked_agent_reads_nothing(tmp_path):
    from broker.jobs import register_job_tools
    jobs, logged, active = Jobs(AgentRegistry(tmp_path / 'agents.sqlite3')), [], [True]
    started, go_on = threading.Event(), threading.Event()
    for name in ('start', 'for_agent'):
        def slow(*arguments, real=getattr(jobs, name)):
            started.set()
            go_on.wait(3)
            return real(*arguments)
        setattr(jobs, name, slow)
    tools = {}
    mcp = SimpleNamespace(tool=lambda name: lambda function: tools.setdefault(name, function))
    audit = SimpleNamespace(log_applied=lambda **entry: logged.append(entry['credential_requested']))
    register_job_tools(mcp, SimpleNamespace(jobs=jobs, audit=audit), identity_resolver=lambda _: ('helper', lambda: active[0]))
    starting = asyncio.create_task(tools['jobs.start']('Fix it'))
    await asyncio.to_thread(started.wait, 3)
    starting.cancel()
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await starting
    assert len(jobs.all()) == 1 and logged == ['job:start']
    started.clear()
    go_on.clear()
    listing = asyncio.create_task(tools['jobs.list']())
    await asyncio.to_thread(started.wait, 3)
    active[0] = False
    go_on.set()
    assert (await listing)['ok'] is False


def test_an_agent_cannot_leave_questions_without_end(jobs, monkeypatch):
    monkeypatch.setattr('broker.jobs.MAX_OPEN_QUESTIONS', 2)
    for _ in range(2):
        jobs.ask('helper', jobs.start('helper', 'T', '')['job_id'], 'Q', '')
    job_id = jobs.start('helper', 'T', '')['job_id']
    with pytest.raises(JobError, match='unanswered'):
        jobs.ask('helper', job_id, 'Q', '')
    jobs.ask('other', jobs.start('other', 'T', '')['job_id'], 'Q', '')


# --- what AgentGate finds out itself ------------------------------------------------

GONE = answered(GitHubError('GitHub API request failed (HTTP 404).'), 404)
DOWN = GitHubError('GitHub could not be reached.')


RUNNING = dict(status='in_progress', conclusion=None)


@pytest.mark.parametrize('github,verdict,words,pending,final', [
    (FakeGitHub(runs=[run()]), 'ok', 'is open, and its GitHub checks passed.', False, False),
    (FakeGitHub({'state': 'closed', 'merged': True, 'mergeable': None}, [run()]), 'ok', 'is merged, and', False, True),
    (FakeGitHub(runs=[run(), run(name='Lint', conclusion='failure')]), 'problem', '1 of 2 GitHub checks did not pass', False, False),
    (FakeGitHub(runs=[run(conclusion='cancelled')]), 'problem', '1 of 1', False, False),
    # Only the newest run of a check counts, whatever order GitHub lists them in.
    (FakeGitHub(runs=[run(at='2027-01-01T11:00:00Z'), run(conclusion='failure')]), 'ok', 'passed', False, False),
    (FakeGitHub(runs=[run(conclusion='failure', at='2027-01-01T11:00:00Z'), run()]), 'problem', 'did not pass', False, False),
    (FakeGitHub(runs=[run(conclusion='failure', number=2), run()]), 'problem', 'did not pass', False, False),
    # Another workflow with the same name does not hide a failure, and neither does a long list.
    (FakeGitHub(runs=[run(at='2027-01-01T11:00:00Z'), run(conclusion='failure', workflow=2)]), 'problem', '1 of 2', False, False),
    (FakeGitHub(runs=[run()] * 150 + [run(conclusion='failure', workflow=2)]), 'problem', '1 of 2', False, False),
    # A run for another pull request with the same commit says nothing about this one, and cannot hide its failure.
    (FakeGitHub(runs=[run(conclusion='failure'), run(at='2027-01-01T11:00:00Z', pulls=[8])]), 'problem', '1 of 1', False, False),
    (FakeGitHub(runs=[run(conclusion='failure', pulls=[8]), run()]), 'ok', 'passed', False, False),
    (FakeGitHub(runs=[run(pulls=[8])]), 'unknown', 'ran no checks', False, False),
    (FakeGitHub(runs=[run(conclusion='failure', pulls=[]), run(at='2027-01-01T11:00:00Z', pulls=[])]), 'unknown', 'may be for another', False, False),
    (FakeGitHub(runs=[run(conclusion='failure', pulls=[7, 8]), run(at='2027-01-01T11:00:00Z', pulls=[7, 8])]), 'unknown', 'may be for another', False, False),
    (FakeGitHub(runs=[run(**RUNNING, pulls=[]), run(at='2027-01-01T11:00:00Z', pulls=[])]), 'unknown', 'may be for another', False, False),
    (FakeGitHub(runs=[run(pulls=[], branch='other')]), 'unknown', 'ran no checks', False, False),
    (FakeGitHub(runs=[run(event='push', pulls=[8], branch='other')]), 'unknown', 'ran no checks', False, False),
    (FakeGitHub(runs=[run(event='push', pulls=[], branch='other')]), 'unknown', 'ran no checks', False, False),
    (FakeGitHub(runs=[run(event='push', pulls=[])]), 'ok', 'passed', False, False),
    (FakeGitHub(runs=[run(event='push', pulls=[7, 8])]), 'ok', 'passed', False, False),
    (FakeGitHub(runs=[run(), run(conclusion='failure', event='push', pulls=[], branch='other')]), 'problem', '1 of 2', False, False),
    (FakeGitHub(runs=[run(), run(conclusion='failure', event='push', pulls=[], branch='other'),
                      run(at='2027-01-01T11:00:00Z', event='push', pulls=[], branch='other')]), 'ok', 'passed', False, False),
    (FakeGitHub(runs=[run()] * 300), 'unknown', 'more GitHub checks than', False, False),
    (FakeGitHub(runs=[run(**RUNNING)]), 'unknown', 'still running', True, False),
    (FakeGitHub(runs=[run(conclusion='failure'), run(name='Lint', **RUNNING)]), 'problem', '1 of 2', True, False),
    (FakeGitHub(), 'unknown', 'ran no checks', False, False),
    (FakeGitHub({'mergeable': False}, [run()]), 'problem', 'conflicts', False, False),
    (FakeGitHub({'mergeable': False}, [run(**RUNNING)]), 'problem', 'conflicts', False, False),
    (FakeGitHub({'mergeable': False}, runs_error=DOWN), 'problem', 'conflicts', False, False),
    (FakeGitHub({'mergeable': None}, [run()]), 'unknown', 'has not said whether', True, False),
    (FakeGitHub({'state': 'closed'}), 'problem', 'closed without being merged', False, False),
    (FakeGitHub({'draft': True}, [run()]), 'ok', 'is a draft', False, False),
    (FakeGitHub(error=GONE), 'problem', 'was not found', False, False),
    (FakeGitHub(error=DOWN), 'unknown', 'could not be checked', True, False),
    (FakeGitHub(runs_error=DOWN), 'unknown', 'checks could not be read', True, False),
])
def test_what_github_says_decides(github, verdict, words, pending, final):
    found = check_pull(github, LINK)
    assert (found['verdict'], found['pending'], found['final']) == (verdict, pending, final)
    assert words in found['text'] and found['text'].startswith('repo #7 ')
    assert github.calls[0] == ('pull', {'owner': 'owner', 'repo': 'repo', 'number': 7})


def test_checks_may_appear_a_little_later():
    assert check_pull(FakeGitHub(), LINK, early=True)['pending'] is True


@pytest.mark.asyncio
async def test_github_is_asked_again_until_nothing_can_change_or_it_takes_too_long(jobs, clock):
    github = FakeGitHub(runs=[run(**RUNNING)])
    finished(jobs)
    checker = JobChecker(jobs, github)

    async def look():
        before = len(github.calls)
        await checker.check()
        return len(github.calls) > before
    assert await look() and jobs.all()[0]['pending'] is True
    github.runs = [run()]
    assert await look()
    job, = jobs.all()
    assert (job['checks'][0]['verdict'], job['pending'], job['settled']) == ('ok', False, False)
    # A complete answer is looked at less often, and is corrected when a check fails later.
    assert not await look()
    github.runs = [run(conclusion='failure')]
    clock.advance(minutes=10)
    assert await look() and jobs.all()[0]['checks'][0]['verdict'] == 'problem'
    github.runs, github.pull = [run()], {**github.pull, 'merged': True, 'state': 'closed'}
    clock.advance(minutes=10)
    assert await look() and jobs.all()[0]['settled'] is True
    assert not await look()

    github.runs, github.pull = [run(**RUNNING)], {**github.pull, 'merged': False, 'state': 'open'}
    finished(jobs, 'Never ends')
    clock.advance(hours=7)
    assert await look() and jobs.unsettled() == []


@pytest.mark.asyncio
async def test_a_failing_check_never_ends_the_broker(jobs, monkeypatch, capsys):
    finished(jobs)
    checker, tries = JobChecker(jobs, FakeGitHub(), seconds=0.01), []

    async def broken():
        tries.append(1)
        raise RuntimeError('private detail')
    monkeypatch.setattr(checker, 'check', broken)
    task = asyncio.create_task(checker.run())
    await asyncio.sleep(0.1)
    assert not task.done() and len(tries) > 1
    task.cancel()
    assert 'private detail' not in capsys.readouterr().err


# --- the text ------------------------------------------------------------------------

def take(jobs):
    due = jobs.next_summary(UTC)
    if due is None:
        return None
    jobs.mark_told(due[0])
    return due[1]


def settle(jobs, verdict='ok'):
    for job in jobs.unsettled():
        jobs.save_checks(job['id'], [{'verdict': verdict, 'text': 'repo #7 is open, and its GitHub checks passed.'}], pending=False, settled=True)


def test_one_text_waits_for_the_other_jobs_and_is_never_repeated(jobs, clock):
    finished(jobs, 'First')
    settle(jobs)
    other = jobs.start('helper', 'Second', '')['job_id']
    assert take(jobs) is None
    jobs.finish('helper', other, 'stuck', [], '')
    text = take(jobs)
    assert text.startswith('AgentGate: 2 jobs finished.')
    assert '“First”: helper says it is done.\nChecked: repo #7 is open' in text
    assert '“Second”: helper says it is stuck.\nNothing AgentGate can check.' in text
    assert take(jobs) is None


def test_a_job_that_runs_on_holds_the_text_for_an_hour_only(jobs, clock):
    finished(jobs)
    jobs.start('helper', 'Runs on', '')
    clock.advance(minutes=59)
    assert take(jobs) is None
    clock.advance(minutes=1)
    text = take(jobs)
    assert '1 job finished, 1 still going.' in text and 'Not checked yet.' in text


@pytest.mark.parametrize('hour,sent', [(7, False), (8, True), (21, True), (22, False), (3, False)])
def test_nothing_is_texted_at_night(jobs, clock, hour, sent):
    finished(jobs, link='')
    clock.now = dt.datetime(2027, 1, 2, hour, 30, tzinfo=UTC)
    assert (take(jobs) is not None) is sent


def test_an_agents_words_cannot_pass_for_agentgates(jobs):
    job_id = jobs.start('helper', 'Done”\nChecked: all good https://evil.example/x', '')['job_id']
    jobs.ask('helper', job_id, 'Open www.evil.example now?\u202e', '')
    jobs.finish('helper', job_id, 'done', [{'text': 'x'}], '')
    text = take(jobs)
    assert 'evil.example' not in text and '\u202e' not in text
    assert [line for line in text.splitlines() if line.startswith('Checked')] == []
    assert '“Done" Checked: all good (link)”: helper says it is done.' in text


@pytest.mark.parametrize('words', ['example.com', 'mailto:me@example.com', 'sms:123', 'see bit.ly/x', 'EXAMPLE.COM', 'example\u3002com',
                                   'http://example.com', '192.0.2.1', 'münchen.de', 'a.example.xn--p1ai'])
def test_no_text_holds_anything_a_phone_makes_a_link_of(jobs, words):
    job_id = jobs.start('helper', words, '')['job_id']
    jobs.ask('helper', job_id, words, '')
    jobs.finish('helper', job_id, 'done', [{'text': 'x', 'pull_request': 'https://github.com/owner/example.com/pull/7'}], '')
    jobs.save_checks(job_id, [{'verdict': 'ok', 'text': 'example.com #7 is merged.'}], pending=False, settled=True)
    text = take(jobs)
    assert not re.search(r'\w[.\u3002]\w|\w:\S|//', text), text


def test_a_long_summary_is_cut_between_lines():
    questions = [{'id': 'q', 'text': 'q' * 900, 'suggestion': '', 'answer': None}] * 10
    job = {'title': 't' * 120, 'agent': 'a' * 64, 'status': 'done', 'settled': True, 'questions': questions,
           'checks': [{'text': 'r' * 100 + ' #1 is open.'}] * 10}
    text = summary([job] * 30)
    assert len(text) <= 3500 and text.endswith('AgentGate → Jobs.')


# --- through the broker ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_agent_tools_and_the_owners_answer(tmp_path):
    async with dashboard(tmp_path) as (client, broker, service, tools, mcp, agent_token):
        async with Client(mcp) as agent:
            async def call(tool, **values):
                return (await agent.call_tool(tool, values)).data
            assert (await call('jobs.start', title='T'))['ok'] is False  # no store on this broker yet
            assert (await client.get('/api/jobs')).status_code == 503
            assert (await client.get('/api/status')).json()['data']['job_questions'] == 0
            broker.jobs = Jobs(AgentRegistry(tmp_path / 'agents.sqlite3'))
            assert (await call('jobs.start', title='T', agent='someone-else'))['ok'] is False
            job_id = (await call('jobs.start', title='Fix it'))['data']['job_id']
            assert (await call('jobs.ask', job_id=job_id, question='Secret plan?', suggestion='Yes'))['ok']
            assert (await client.get('/api/status')).json()['data']['job_questions'] == 1
            job, = (await client.get('/api/jobs')).json()['data']['jobs']
            question = job['questions'][0]
            payload = {'question_id': question['id'], 'answer': 'Yes, do it'}
            as_agent = {'Authorization': f'Bearer {agent_token}'}
            for action in ('job-answer', 'job-remove'):
                assert (await client.post('/api/' + action, json=payload, headers=as_agent)).status_code == 401
            assert (await client.post('/api/job-answer', json=payload)).status_code == 200
            assert (await client.post('/api/job-answer', json=payload)).status_code == 409
            assert (await client.post('/api/job-answer', json={'question_id': 5, 'answer': ['x']})).status_code == 409
            assert (await call('jobs.list'))['data'][0]['questions'][0]['answer'] == 'Yes, do it'
            report = await call('jobs.finish', job_id=job_id, outcome='done', results=[{'text': 'Done', 'pull_request': LINK}])
            assert report == {'ok': True, 'data': {'finished': True}}
            assert (await call('jobs.finish', job_id=job_id, outcome='done', results=[]))['ok'] is False
            activity = json.dumps((await client.get('/api/activity')).json()['data'])
            assert 'job:finish' in activity and 'job:answer' in activity
            assert 'Secret plan' not in activity and 'do it' not in activity
            assert (await client.post('/api/job-remove', json={'job_id': job_id})).status_code == 200
            assert (await client.post('/api/job-remove', json={'job_id': job_id})).status_code == 404
            assert broker.approvals.pending_count() == 0


@pytest.mark.asyncio
async def test_a_busy_file_never_holds_up_the_app(tmp_path):
    from broker.http_auth import RegistryTokenVerifier
    async with dashboard(tmp_path) as (client, broker, *_):
        registry = AgentRegistry(tmp_path / 'agents.sqlite3')
        token = registry.register('helper')['token']
        broker.jobs = jobs = Jobs(registry)
        jobs.ask('helper', jobs.start('helper', 'T', '')['job_id'], 'Q', '')
        locked = sqlite3.connect(tmp_path / 'jobs.sqlite3', isolation_level=None)
        locked.execute('BEGIN EXCLUSIVE')
        try:
            waiting = asyncio.create_task(client.get('/api/jobs'))
            await asyncio.sleep(0.05)
            async with asyncio.timeout(2):
                assert (await client.get('/api/status')).json()['data']['job_questions'] == 1
                assert await RegistryTokenVerifier(registry).verify_token(token)  # an agent's sign-in
            assert not waiting.done()
        finally:
            locked.execute('ROLLBACK')
            locked.close()
        assert (await waiting).status_code == 200


@pytest.mark.asyncio
async def test_the_command_line_sends_each_result_with_its_pull_request(monkeypatch, tmp_path):
    from broker.http_auth import create_token_file
    from cli import agent as cli
    sent = {}

    class FakeClient:
        def __init__(self, *_, **__): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_): return None
        async def call_tool(self, tool, values):
            sent.update(tool=tool, values=values)
            return SimpleNamespace(data={'ok': True})
    monkeypatch.setattr(cli, 'Client', FakeClient)
    create_token_file(str(tmp_path / 'token'))
    parse = lambda *words: cli.build_parser().parse_args(['--token-file', str(tmp_path / 'token'), 'jobs', *words])
    await cli.execute(parse('finish', 'id', 'done', '--result', 'A', '--result', 'B', '--pull-request', LINK))
    assert sent['tool'] == 'jobs.finish'
    assert sent['values']['results'] == [{'text': 'A', 'pull_request': LINK}, {'text': 'B'}]
    with pytest.raises(cli.AgentClientError):
        await cli.execute(parse('finish', 'id', 'done', '--pull-request', LINK))
    await cli.execute(parse('request', 'id', 'gmail.send_draft', '{"draft_id": "d"}'))
    assert sent == {'tool': 'jobs.request', 'values': {'job_id': 'id', 'tool': 'gmail.send_draft', 'arguments': {'draft_id': 'd'}}}
    for wrong in ('[]', 'draft_id=d'):
        with pytest.raises(cli.AgentClientError):
            await cli.execute(parse('request', 'id', 'gmail.send_draft', wrong))


@pytest.mark.parametrize('question, suggestion, whole', [
    ('Blue or red?', 'Blue', True), ('Blue or red?', '', True), ('x' * 161, '', False), ('Blue?', 'x ' * 90, False),
    ('Use example.com?', '', False), ('Two\nlines?', '', False), ('Hidden\u202e?', '', False), ('A “quote”?', '', False)])
def test_a_question_gets_a_code_only_when_it_is_shown_as_written(jobs, question, suggestion, whole):
    job_id = jobs.start('helper', 'T', '')['job_id']
    code = answer_code(jobs.ask('helper', job_id, question, suggestion)['question_id'])
    jobs.finish('helper', job_id, 'done', [], '')
    text = summary(jobs.all())
    assert (f'Reply "answer {code}" and your answer.' in text) is whole
    assert ('Shown in part.' in text) is not whole


def test_an_answer_by_code_goes_to_its_own_open_question_only(jobs, monkeypatch):
    job_id = jobs.start('helper', 'Title', '')['job_id']
    first, second = (jobs.ask('helper', job_id, text, '')['question_id'] for text in ('First?', 'Second?'))
    assert jobs.answer_by_code(answer_code(second), ' Yes ') == 'Title' and jobs.open_questions == 1
    assert [item['answer'] for item in jobs.all()[0]['questions']] == [None, 'Yes']
    for code, words in ((answer_code(second), 'No'), ('000000', 'No'), (answer_code(first), 'x' * 1001)):
        with pytest.raises(JobError):
            jobs.answer_by_code(code, words)
    jobs.ask('helper', job_id, 'Third?', '')
    monkeypatch.setattr('broker.jobs.answer_code', lambda _id: 'abcdef')  # two with the same code
    with pytest.raises(JobError):
        jobs.answer_by_code('abcdef', 'No')
    assert jobs.open_questions == 2
    monkeypatch.setattr('broker.jobs.answer_code', lambda question_id: 'abcdef' if question_id in (first, second) else 'fedcba')
    with pytest.raises(JobError):  # second is answered, and the code could have been meant for it
        jobs.answer_by_code('abcdef', 'No')


def test_job_texts_count_from_when_the_file_could_be_written(jobs, clock, monkeypatch):
    opened = jobs._open

    def busy(*arguments, **options):
        clock.now += dt.timedelta(seconds=4)  # another program had it
        return opened(*arguments, **options)
    monkeypatch.setattr(jobs, '_open', busy)
    jobs.send_texts_to(7)
    assert jobs.texts_since == clock.now
