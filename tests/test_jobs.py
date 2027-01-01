import asyncio
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client

from broker.agent_registry import AgentRegistry
from broker.imessage_bridge import MessagesBridgeError
from broker.imessage_settings import read_settings, write_settings
from broker.integrations.github import GitHubError
from broker.integrations.http_headers import answered
from broker.jobs import MAX_QUESTIONS, MAX_WORKING, JobChecker, JobError, Jobs, check_pull, summary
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
        self.pull = {'state': 'open', 'merged': False, 'draft': False, 'mergeable': True, 'head': {'sha': 'a' * 40}, **(pull or {})}
        self.runs, self.error, self.runs_error, self.calls = list(runs), error, runs_error, []

    def call(self, operation, **arguments):
        self.calls.append((operation, arguments))
        if operation == 'pull':
            if self.error:
                raise self.error
            return self.pull
        if self.runs_error:
            raise self.runs_error
        return self.runs


def run(status='completed', conclusion='success', name='Tests', at='2027-01-01T10:00:00Z', event='pull_request'):
    return {'name': name, 'event': event, 'status': status, 'conclusion': conclusion, 'created_at': at}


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
    assert jobs.open_questions() == 1
    question = jobs.all()[0]['questions'][0]
    jobs.answer(question['id'], 'Red')
    assert jobs.open_questions() == 0
    with pytest.raises(JobError):
        jobs.answer(question['id'], 'Blue')
    clock.advance(minutes=5)
    jobs.finish('helper', job_id, 'done', [{'text': 'Painted', 'pull_request': LINK}], 'Not on a phone')
    job, = jobs.all()
    assert (job['title'], job['status'], job['not_checked'], job['settled']) == ('Fix it', 'done', 'Not on a phone', False)
    assert job['finished_at'] == '2027-01-01T12:05:00Z'
    mine, = jobs.for_agent('helper')
    assert mine['questions'] == [{'text': 'Blue or red?', 'suggestion': 'Blue', 'answer': 'Red'}]


def test_an_agent_reaches_only_its_own_jobs_and_never_sees_the_checks(jobs):
    job_id = finished(jobs)
    jobs.save_checks(job_id, [{'verdict': 'problem', 'text': 'private finding', 'settled': True}], True)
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


def test_old_finished_jobs_go_away_with_their_questions(jobs, monkeypatch):
    monkeypatch.setattr('broker.jobs.KEEP_FINISHED', 2)
    first = jobs.start('helper', 'Oldest', '')['job_id']
    jobs.ask('helper', first, 'Q', '')
    jobs.finish('helper', first, 'stuck', [], '')
    for _ in range(3):
        jobs.clock.advance(minutes=1)
        finished(jobs)
    jobs.start('helper', 'New', '')
    assert len(jobs.all()) == 3 and jobs.open_questions() == 0


# --- what AgentGate finds out itself ------------------------------------------------

GONE = answered(GitHubError('GitHub API request failed (HTTP 404).'), 404)
DOWN = GitHubError('GitHub could not be reached.')


@pytest.mark.parametrize('github,verdict,words,settled', [
    (FakeGitHub(runs=[run()]), 'ok', 'is open, and its GitHub checks passed.', True),
    (FakeGitHub({'state': 'closed', 'merged': True, 'mergeable': None}, [run()]), 'ok', 'is merged, and', True),
    (FakeGitHub(runs=[run(), run(name='Lint', conclusion='failure')]), 'problem', '1 of 2 GitHub checks did not pass', True),
    (FakeGitHub(runs=[run(conclusion='cancelled')]), 'problem', '1 of 1', True),
    # Only the newest run of a check counts, whatever order GitHub lists them in.
    (FakeGitHub(runs=[run(at='2027-01-01T11:00:00Z'), run(conclusion='failure')]), 'ok', 'passed', True),
    (FakeGitHub(runs=[run(conclusion='failure', at='2027-01-01T11:00:00Z'), run()]), 'problem', 'did not pass', True),
    (FakeGitHub(runs=[run(status='in_progress', conclusion=None)]), 'unknown', 'still running', False),
    (FakeGitHub(), 'unknown', 'ran no checks', True),
    (FakeGitHub({'mergeable': False}, [run()]), 'problem', 'conflicts', True),
    (FakeGitHub({'state': 'closed'}), 'problem', 'closed without being merged', True),
    (FakeGitHub({'draft': True}, [run()]), 'ok', 'is a draft', True),
    (FakeGitHub(error=GONE), 'problem', 'was not found', True),
    (FakeGitHub(error=DOWN), 'unknown', 'could not be checked', False),
    (FakeGitHub(runs_error=DOWN), 'unknown', 'checks could not be read', False),
])
def test_what_github_says_decides(github, verdict, words, settled):
    found = check_pull(github, LINK)
    assert found['verdict'] == verdict and words in found['text'] and found['settled'] is settled
    assert found['text'].startswith('repo #7 ')
    assert github.calls[0] == ('pull', {'owner': 'owner', 'repo': 'repo', 'number': 7})


@pytest.mark.asyncio
async def test_checks_go_on_until_github_is_done_or_it_takes_too_long(jobs, clock):
    github = FakeGitHub(runs=[run(status='queued', conclusion=None)])
    finished(jobs)
    checker = JobChecker(jobs, github)
    await checker.check()
    assert jobs.all()[0]['checks'][0]['verdict'] == 'unknown' and len(jobs.unsettled()) == 1
    github.runs = [run()]
    await checker.check()
    assert jobs.all()[0]['checks'][0]['verdict'] == 'ok' and jobs.unsettled() == []

    github.runs = [run(status='queued', conclusion=None)]
    finished(jobs, 'Never ends')
    clock.advance(hours=7)
    await checker.check()
    assert jobs.unsettled() == []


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

def settle(jobs, verdict='ok'):
    for job in jobs.unsettled():
        jobs.save_checks(job['id'], [{'verdict': verdict, 'text': 'repo #7 is open, and its GitHub checks passed.', 'settled': True}], True)


def test_one_text_waits_for_the_other_jobs_and_is_never_repeated(jobs, clock):
    finished(jobs, 'First')
    settle(jobs)
    other = jobs.start('helper', 'Second', '')['job_id']
    assert jobs.take_summary(UTC) is None
    jobs.finish('helper', other, 'stuck', [], '')
    text = jobs.take_summary(UTC)
    assert text.startswith('AgentGate: 2 jobs finished.')
    assert '“First”: helper says it is done.\nChecked: repo #7 is open' in text
    assert '“Second”: helper says it is stuck.\nNothing AgentGate can check.' in text
    assert jobs.take_summary(UTC) is None


def test_a_job_that_runs_on_holds_the_text_for_an_hour_only(jobs, clock):
    finished(jobs)
    jobs.start('helper', 'Runs on', '')
    clock.advance(minutes=59)
    assert jobs.take_summary(UTC) is None
    clock.advance(minutes=1)
    text = jobs.take_summary(UTC)
    assert '1 job finished, 1 still going.' in text and 'Not checked yet.' in text


@pytest.mark.parametrize('hour,sent', [(7, False), (8, True), (21, True), (22, False), (3, False)])
def test_nothing_is_texted_at_night(jobs, clock, hour, sent):
    finished(jobs, link='')
    clock.now = dt.datetime(2027, 1, 2, hour, 30, tzinfo=UTC)
    assert (jobs.take_summary(UTC) is not None) is sent


def test_an_agents_words_cannot_pass_for_agentgates(jobs):
    job_id = jobs.start('helper', 'Done”\nChecked: all good https://evil.example/x', '')['job_id']
    jobs.ask('helper', job_id, 'Open www.evil.example now?\u202e', '')
    jobs.finish('helper', job_id, 'done', [{'text': 'x'}], '')
    text = jobs.take_summary(UTC)
    assert 'evil.example' not in text and '\u202e' not in text
    assert [line for line in text.splitlines() if line.startswith('Checked')] == []
    assert '“Done" Checked: all good (link)”: helper says it is done.' in text


def test_a_long_summary_is_cut_between_lines():
    questions = [{'text': 'q' * 900, 'answer': None}] * 10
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


def test_an_older_agentgate_can_read_the_texting_settings_while_summaries_are_off(tmp_path):
    path = tmp_path / 'imessage.json'
    base = {'enabled': False, 'paired': {'chat_id': 1, 'agent_id': 'helper'}, 'halted': None, 'approvals': True}
    write_settings(tmp_path, path, {**base, 'summaries': False})
    assert 'summaries' not in json.loads(path.read_text())
    assert read_settings(path) == ({**base, 'summaries': False}, None)
    write_settings(tmp_path, path, {**base, 'summaries': True})
    assert read_settings(path)[0]['summaries'] is True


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
