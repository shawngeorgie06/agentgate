"""Jobs the owner handed to an agent: what it says it did, what it needs to know, and what AgentGate found itself.

A job gives an agent no access. Everything an agent writes here is a claim and is shown as one. AgentGate looks up the
pull requests it names with the owner's own GitHub sign-in. Only the owner sees what it found, never the agent.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import secrets
import sqlite3
import sys

from broker.imessage_wording import _LINK, one_line

MAX_WORKING = 20
MAX_QUESTIONS = 10
MAX_RESULTS = 10
KEEP_FINISHED = 200
TITLE_LIMIT, GOAL_LIMIT, TEXT_LIMIT = 120, 4000, 1000
OUTCOMES = ('done', 'stuck')
PULL = re.compile(r'https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})/pull/([1-9][0-9]{0,8})/?')
PASSED = frozenset({'success', 'skipped', 'neutral'})

CHECK_SECONDS = 60
CHECK_TIMEOUT = 45
STOP_CHECKING = dt.timedelta(hours=6)
# One text for the jobs that finish together: it waits for the others, but not for one that runs on or went silent.
WAIT_FOR_OTHERS = dt.timedelta(hours=1)
FIRST_HOUR, LAST_HOUR = 8, 22  # texts go out from 8 in the morning until 10 at night, on this computer's clock
SUMMARY_JOBS = 8


class JobError(ValueError):
    """A fixed message for the agent or the owner."""


def _stamp(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _when(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))


def _text(value, label: str, limit: int, *, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise JobError(f'{label} must be {"at most" if empty else "1 to"} {limit} characters of text.')
    return value.strip()


def _results(value) -> list[dict]:
    if not isinstance(value, list) or len(value) > MAX_RESULTS:
        raise JobError(f'results must be a list of at most {MAX_RESULTS} items.')
    results = []
    for item in value:
        if not isinstance(item, dict) or not {'text'} <= set(item) <= {'text', 'pull_request'}:
            raise JobError('Each result needs text, and may have pull_request.')
        link = item.get('pull_request') or ''
        if link and (not isinstance(link, str) or not PULL.fullmatch(link)):
            raise JobError('pull_request must look like https://github.com/OWNER/REPO/pull/NUMBER.')
        results.append({'text': _text(item['text'], 'A result', TEXT_LIMIT), 'pull_request': link.rstrip('/')})
    return results


class Jobs:
    """Kept in the same permission-restricted SQLite file as identities."""

    def __init__(self, registry, clock=None):
        self.registry = registry
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        with self._open() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, title TEXT NOT NULL, goal TEXT NOT NULL,
                status TEXT NOT NULL, started_at TEXT NOT NULL, active_at TEXT NOT NULL, finished_at TEXT,
                results TEXT NOT NULL DEFAULT '[]', not_checked TEXT NOT NULL DEFAULT '',
                checks TEXT, settled INTEGER NOT NULL DEFAULT 0, told INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS job_questions (
                id TEXT PRIMARY KEY, job_id TEXT NOT NULL, text TEXT NOT NULL, suggestion TEXT NOT NULL,
                asked_at TEXT NOT NULL, answer TEXT, answered_at TEXT)""")

    def _open(self):
        return _Transaction(self.registry)

    @staticmethod
    def _job(conn, row) -> dict:
        questions = conn.execute('SELECT * FROM job_questions WHERE job_id=? ORDER BY asked_at, rowid', (row['id'],))
        return {'id': row['id'], 'agent': row['agent_id'], 'title': row['title'], 'goal': row['goal'],
                'status': row['status'], 'started_at': row['started_at'], 'active_at': row['active_at'],
                'finished_at': row['finished_at'], 'results': json.loads(row['results']),
                'not_checked': row['not_checked'], 'checks': json.loads(row['checks']) if row['checks'] else None,
                'settled': bool(row['settled']),
                'questions': [{key: item[key] for key in ('id', 'text', 'suggestion', 'asked_at', 'answer', 'answered_at')}
                              for item in questions]}

    def _mine(self, conn, agent: str, job_id, *, working: bool = True):
        row = conn.execute('SELECT * FROM jobs WHERE id=? AND agent_id=?', (job_id if isinstance(job_id, str) else '', agent)).fetchone()
        if row is None:
            raise JobError('You have no job with this job_id. Use jobs.list to see yours.')
        if working and row['status'] != 'working':
            raise JobError('This job is already finished. Start a new one for more work.')
        return row

    # --- what an agent can do ------------------------------------------------------

    def start(self, agent: str, title, goal) -> dict:
        title, goal = _text(title, 'title', TITLE_LIMIT), _text(goal, 'goal', GOAL_LIMIT, empty=True)
        now, job_id = _stamp(self.clock()), secrets.token_urlsafe(9)
        with self._open() as conn:
            if conn.execute("SELECT COUNT(*) FROM jobs WHERE agent_id=? AND status='working'", (agent,)).fetchone()[0] >= MAX_WORKING:
                raise JobError('You have too many unfinished jobs. Finish one first.')
            conn.execute("INSERT INTO jobs (id, agent_id, title, goal, status, started_at, active_at) VALUES (?, ?, ?, ?, 'working', ?, ?)",
                         (job_id, agent, title, goal, now, now))
            old = [row['id'] for row in conn.execute(
                "SELECT id FROM jobs WHERE status!='working' ORDER BY finished_at DESC, rowid DESC LIMIT -1 OFFSET ?", (KEEP_FINISHED,))]
            for item in old:
                self._delete(conn, item)
        return {'job_id': job_id}

    def ask(self, agent: str, job_id, question, suggestion) -> dict:
        question = _text(question, 'question', TEXT_LIMIT)
        suggestion = _text(suggestion, 'suggestion', TEXT_LIMIT, empty=True)
        now, question_id = _stamp(self.clock()), secrets.token_urlsafe(9)
        with self._open() as conn:
            row = self._mine(conn, agent, job_id)
            if conn.execute('SELECT COUNT(*) FROM job_questions WHERE job_id=?', (row['id'],)).fetchone()[0] >= MAX_QUESTIONS:
                raise JobError('This job already has the most questions it can have.')
            conn.execute('INSERT INTO job_questions VALUES (?, ?, ?, ?, ?, NULL, NULL)', (question_id, row['id'], question, suggestion, now))
            conn.execute('UPDATE jobs SET active_at=? WHERE id=?', (now, row['id']))
        return {'question_id': question_id}

    def finish(self, agent: str, job_id, outcome, results, not_checked) -> dict:
        if outcome not in OUTCOMES:
            raise JobError('outcome must be done or stuck.')
        results, not_checked = _results(results), _text(not_checked, 'not_checked', TEXT_LIMIT, empty=True)
        now = _stamp(self.clock())
        with self._open() as conn:
            row = self._mine(conn, agent, job_id)
            settled = not any(item['pull_request'] for item in results)
            conn.execute('UPDATE jobs SET status=?, results=?, not_checked=?, finished_at=?, active_at=?, settled=? WHERE id=?',
                         (outcome, json.dumps(results), not_checked, now, now, int(settled), row['id']))
        return {'finished': True}

    def for_agent(self, agent: str) -> list[dict]:
        """An agent's own jobs, newest first, with the owner's answers and without what AgentGate found."""
        with self._open() as conn:
            rows = conn.execute('SELECT * FROM jobs WHERE agent_id=? ORDER BY started_at DESC, rowid DESC LIMIT 20', (agent,)).fetchall()
            jobs = [self._job(conn, row) for row in rows]
        return [{'job_id': job['id'], **{key: job[key] for key in ('title', 'goal', 'status', 'started_at', 'finished_at')},
                 'questions': [{key: item[key] for key in ('text', 'suggestion', 'answer')} for item in job['questions']]}
                for job in jobs]

    # --- what the owner sees and does ----------------------------------------------

    def all(self) -> list[dict]:
        """Working jobs first, then the finished ones, newest first."""
        with self._open() as conn:
            rows = conn.execute("""SELECT * FROM jobs ORDER BY status!='working', COALESCE(finished_at, started_at) DESC,
                                   rowid DESC LIMIT 50""").fetchall()
            return [self._job(conn, row) for row in rows]

    def open_questions(self) -> int:
        with self._open() as conn:
            return conn.execute('SELECT COUNT(*) FROM job_questions WHERE answer IS NULL').fetchone()[0]

    def answer(self, question_id, answer) -> None:
        answer = _text(answer, 'The answer', TEXT_LIMIT)
        with self._open() as conn:
            changed = conn.execute('UPDATE job_questions SET answer=?, answered_at=? WHERE id=? AND answer IS NULL',
                                   (answer, _stamp(self.clock()), question_id if isinstance(question_id, str) else ''))
            if not changed.rowcount:
                raise JobError('That question was already answered or removed.')

    @staticmethod
    def _delete(conn, job_id) -> int:
        conn.execute('DELETE FROM job_questions WHERE job_id=?', (job_id,))
        return conn.execute('DELETE FROM jobs WHERE id=?', (job_id,)).rowcount

    def remove(self, job_id) -> None:
        with self._open() as conn:
            if not self._delete(conn, job_id if isinstance(job_id, str) else ''):
                raise JobError('That job was already removed.')

    # --- checking and telling ------------------------------------------------------

    def unsettled(self) -> list[dict]:
        with self._open() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status!='working' AND settled=0 ORDER BY finished_at").fetchall()
            return [self._job(conn, row) for row in rows]

    def save_checks(self, job_id: str, checks: list[dict], settled: bool) -> None:
        with self._open() as conn:
            conn.execute('UPDATE jobs SET checks=?, settled=? WHERE id=?', (json.dumps(checks), int(settled), job_id))

    def forget_untold(self) -> None:
        """Texts were just turned on: jobs that finished before are not news."""
        with self._open() as conn:
            conn.execute("UPDATE jobs SET told=1 WHERE status!='working'")

    def take_summary(self, zone=None) -> str | None:
        """The one text to send now, if any. Its jobs count as told at once, so it is never sent twice."""
        now = self.clock()
        if not FIRST_HOUR <= now.astimezone(zone).hour < LAST_HOUR:
            return None
        with self._open() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status!='working' AND told=0 ORDER BY finished_at, rowid").fetchall()
            if not rows:
                return None
            working = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='working'").fetchone()[0]
            waited = now - _when(rows[0]['finished_at']) >= WAIT_FOR_OTHERS
            if not waited and (working or not all(row['settled'] for row in rows)):
                return None
            conn.executemany('UPDATE jobs SET told=1 WHERE id=?', [(row['id'],) for row in rows])
            return summary([self._job(conn, row) for row in rows], working)


class _Transaction:
    def __init__(self, registry):
        self._registry = registry

    def __enter__(self):
        self._conn = self._registry._connect()
        try:
            self._conn.execute('BEGIN IMMEDIATE')
        except BaseException:
            self._conn.close()
            raise
        return self._conn

    def __exit__(self, kind, *_):
        try:
            self._conn.execute('ROLLBACK' if kind else 'COMMIT')
        finally:
            self._conn.close()


# --- the text ----------------------------------------------------------------------

def _quote(text: str, limit: int) -> str:
    """An agent's words as one short line in quotes, which can neither hold a link nor end the quote early."""
    line = one_line(_LINK.sub('(link)', one_line(text, limit * 2)), limit)
    return '“' + line.replace('“', '"').replace('”', '"') + '”'


def summary(jobs: list[dict], working: int = 0) -> str:
    count = f'{len(jobs)} job{"" if len(jobs) == 1 else "s"}'
    lines = [f'AgentGate: {count} finished{f", {working} still going" if working else ""}.']
    for job in jobs[:SUMMARY_JOBS]:
        lines.append('')
        lines.append(f'{_quote(job["title"], 80)}: {one_line(job["agent"], 40)} says it is {job["status"]}.')
        checks = [check for check in job['checks'] or [] if check]
        lines += [f'Checked: {check["text"]}' for check in checks]
        if not checks:
            lines.append('Nothing AgentGate can check.' if job['settled'] else 'Not checked yet.')
        lines += [f'Asks you: {_quote(question["text"], 160)}' for question in job['questions'] if question['answer'] is None][:3]
    if len(jobs) > SUMMARY_JOBS:
        lines += ['', f'And {len(jobs) - SUMMARY_JOBS} more.']
    lines += ['', 'Answer and see the rest in AgentGate → Jobs.']
    text = '\n'.join(lines)
    return text if len(text) <= 3500 else text[:3400].rsplit('\n', 1)[0] + '\n…\nSee the rest in AgentGate → Jobs.'


# --- looking for itself ------------------------------------------------------------

def check_pull(github, link: str) -> dict:
    """What GitHub says about a pull request an agent named. Only AgentGate's words and GitHub's facts."""
    owner, repo, number = PULL.fullmatch(link).groups()
    name = f'{repo} #{number}'

    def found(verdict, text, *, settled=True):
        return {'verdict': verdict, 'text': f'{name} {text}', 'settled': settled}
    try:
        pull = github.call('pull', owner=owner, repo=repo, number=int(number))
    except Exception as error:  # the message may hold anything; only whether GitHub knows it matters
        if getattr(error, 'status', None) == 404:
            return found('problem', 'was not found with your GitHub sign-in.')
        return found('unknown', 'could not be checked.', settled=False)
    merged = pull.get('merged') is True
    if pull.get('state') != 'open' and not merged:
        return found('problem', 'was closed without being merged.')
    state = 'is merged' if merged else 'is a draft' if pull.get('draft') else 'is open'
    try:
        runs = github.call('workflow_runs', owner=owner, repo=repo, commit=(pull.get('head') or {}).get('sha'), limit=100)
    except Exception:
        return found('unknown', f'{state}, but its checks could not be read.', settled=False)
    newest = {}
    for run in sorted(runs, key=lambda run: str(run.get('created_at'))):
        newest[run.get('name'), run.get('event')] = run
    failed = [run for run in newest.values() if run.get('status') == 'completed' and run.get('conclusion') not in PASSED]
    if failed:
        return found('problem', f'{state}, and {len(failed)} of {len(newest)} GitHub checks did not pass.')
    if any(run.get('status') != 'completed' for run in newest.values()):
        return found('unknown', f'{state}, and its GitHub checks are still running.', settled=False)
    if not merged and pull.get('mergeable') is False:
        return found('problem', f'{state}, and conflicts with the branch it goes into.')
    if not newest:
        return found('unknown', f'{state}. GitHub ran no checks on it.')
    return found('ok', f'{state}, and its GitHub checks passed.')


class JobChecker:
    """Looks up what finished jobs claim, until GitHub's answer is final."""

    def __init__(self, jobs: Jobs, github, *, seconds: float = CHECK_SECONDS):
        self._jobs, self._github, self._seconds = jobs, github, seconds
        self._finished = asyncio.Event()

    def finished(self) -> None:
        self._finished.set()

    async def check(self) -> None:
        for job in await asyncio.to_thread(self._jobs.unsettled):
            checks = []
            for result in job['results']:
                if not result['pull_request']:
                    checks.append(None)
                    continue
                try:
                    async with asyncio.timeout(CHECK_TIMEOUT):
                        checks.append(await asyncio.to_thread(check_pull, self._github, result['pull_request']))
                except asyncio.TimeoutError:
                    checks.append({'verdict': 'unknown', 'text': 'GitHub did not answer in time.', 'settled': False})
            late = self._jobs.clock() - _when(job['finished_at']) >= STOP_CHECKING
            settled = late or all(check is None or check['settled'] for check in checks)
            await asyncio.to_thread(self._jobs.save_checks, job['id'], checks, settled)

    async def run(self) -> None:
        while True:
            self._finished.clear()
            try:
                await self.check()
            except Exception as error:
                # The broker ends when one of its tasks does, and a failed check is no reason for that.
                print(f'[AgentGate] finished jobs could not be checked ({type(error).__name__}).', file=sys.stderr)
            try:
                async with asyncio.timeout(self._seconds):
                    await self._finished.wait()
            except asyncio.TimeoutError:
                pass


def register_job_tools(mcp, broker, *, identity_resolver) -> None:
    def act(agent, method: str, *arguments) -> dict:
        resolved, guard = identity_resolver(agent)
        if resolved is None or not guard():
            return {'ok': False, 'reason': 'Authenticated agent identity is missing, inactive, or does not match the request.'}
        jobs = getattr(broker, 'jobs', None)
        if jobs is None:
            return {'ok': False, 'reason': 'Jobs are not available on this broker.'}
        try:
            data = getattr(jobs, method)(resolved, *arguments)
        except JobError as error:
            return {'ok': False, 'reason': str(error)}
        except (sqlite3.Error, ValueError):
            return {'ok': False, 'reason': 'The job could not be saved.'}
        if method != 'for_agent':
            broker.audit.log_applied(agent=resolved, credential_requested=f'job:{method}', policy_matched='jobs',
                                     decision='completed', mode='jobs', token_expiry=None)
        checker = getattr(broker, 'job_checker', None)
        if method == 'finish' and checker is not None:
            checker.finished()
        return {'ok': True, 'data': data}

    @mcp.tool(name='jobs.start')
    async def start(title: str, goal: str = '', agent: str | None = None) -> dict:
        """Say that you are starting a job the owner handed you. Returns its job_id. It gives you no extra access."""
        return act(agent, 'start', title, goal)

    @mcp.tool(name='jobs.list')
    async def list_jobs(agent: str | None = None) -> dict:
        """List your own jobs with the owner's answers to your questions."""
        return act(agent, 'for_agent')

    @mcp.tool(name='jobs.ask')
    async def ask(job_id: str, question: str, suggestion: str = '', agent: str | None = None) -> dict:
        """Leave a question for the owner and go on with the rest of the job. It returns at once, without an answer.

        Ask only what the owner has to decide, and say what you would do. Look for the answer with jobs.list.
        """
        return act(agent, 'ask', job_id, question, suggestion)

    @mcp.tool(name='jobs.finish')
    async def finish(job_id: str, outcome: str, results: list[dict], not_checked: str = '', agent: str | None = None) -> dict:
        """Report a job as done or stuck. The owner gets this report, and AgentGate checks the pull requests itself.

        Each result is {"text": ..., "pull_request": "https://github.com/OWNER/REPO/pull/NUMBER"}; leave out
        pull_request when there is none. Say in not_checked what you did not test.
        """
        return act(agent, 'finish', job_id, outcome, results, not_checked)
