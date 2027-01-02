"""Jobs the owner handed to an agent: what it says it did, what it needs to know, and what AgentGate found itself.

A job gives an agent no access. Everything an agent writes here is a claim and is shown as one. AgentGate looks up the
pull requests it names with the owner's own GitHub sign-in. Only the owner sees what it found, never the agent.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import re
import secrets
import sqlite3
import sys
import threading

from broker.agent_registry import AgentRegistry
from broker.brief import at, count
from broker.imessage_wording import _LINK, one_line

MAX_WORKING = 20
MAX_QUESTIONS = 10
MAX_REQUESTS = 30
STOPPED = 'AgentGate stopped before this had a result. If the owner had just approved it, check whether it was made before asking again.'
MAX_OPEN_QUESTIONS = 50  # of one agent, over all its jobs
MAX_RESULTS = 10
KEEP_FINISHED = 200
TITLE_LIMIT, GOAL_LIMIT, TEXT_LIMIT = 120, 4000, 1000
OUTCOMES = ('done', 'stuck')
PULL = re.compile(r'https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})/pull/([1-9][0-9]{0,8})/?')
REPOSITORY = re.compile(r'(?:https://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?')
MAX_PROJECTS = 20
PASSED = frozenset({'success', 'skipped', 'neutral'})

CHECK_SECONDS = 60
CHECK_TIMEOUT = 45
# An answer that is complete can still change, when a check is run again or a pull request is merged.
LOOK_AGAIN = dt.timedelta(minutes=10)
# GitHub needs a moment before it lists the checks of a new commit.
CHECKS_APPEAR = dt.timedelta(minutes=5)
RUN_PAGES = 3
STOP_CHECKING = dt.timedelta(hours=6)
# One text for the jobs that finish together: it waits for the others, but not for one that runs on or went silent.
WAIT_FOR_OTHERS = dt.timedelta(hours=1)
FIRST_HOUR, LAST_HOUR = 8, 22  # texts go out from 8 in the morning until 10 at night, on this computer's clock
SUMMARY_JOBS = 8
BRIEF_UNTIL = 12  # the first text of a day also tells about the night, if it can go out before this hour
BRIEF = 'brief:'  # with a date, it stands among the jobs of a text for that day's brief


async def to_the_end(work):
    """Await it, and when cancelled wait for it first: a thread goes on, and could undo what comes next."""
    work = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.wait({work})
            except asyncio.CancelledError:
                pass
        if not work.cancelled():
            work.exception()  # seen, so that asyncio does not report it
        raise


class JobError(ValueError):
    """A fixed message for the agent or the owner."""


def _stamp(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def daytime(now: dt.datetime, zone=None) -> bool:
    return FIRST_HOUR <= now.astimezone(zone).hour < LAST_HOUR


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


class _JobsFile(AgentRegistry):
    """As private as the identities, but a file of its own: a busy one must never hold up a sign-in or an approval."""

    def _initialize(self) -> None:
        pass  # Jobs makes its own tables


class Jobs:
    """Kept in a private SQLite file next to the identities."""

    def __init__(self, registry, clock=None):
        self._file = _JobsFile(registry.path.with_name('jobs.sqlite3'))
        self.path = self._file.path
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self._ended = {}  # results of requests that are not saved yet: id -> (status, result, time)
        self._not_told = set()  # jobs whose text was stopped after it was marked
        with self._open() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, title TEXT NOT NULL, goal TEXT NOT NULL,
                status TEXT NOT NULL, started_at TEXT NOT NULL, active_at TEXT NOT NULL, finished_at TEXT,
                results TEXT NOT NULL DEFAULT '[]', not_checked TEXT NOT NULL DEFAULT '',
                checks TEXT, pending INTEGER NOT NULL DEFAULT 0, settled INTEGER NOT NULL DEFAULT 0,
                told INTEGER NOT NULL DEFAULT 0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS job_questions (
                id TEXT PRIMARY KEY, job_id TEXT NOT NULL, text TEXT NOT NULL, suggestion TEXT NOT NULL,
                asked_at TEXT NOT NULL, answer TEXT, answered_at TEXT)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS job_requests (
                id TEXT PRIMARY KEY, job_id TEXT NOT NULL, tool TEXT NOT NULL, status TEXT NOT NULL,
                asked_at TEXT NOT NULL, ended_at TEXT, result TEXT)""")
            # They wait in memory only, so none is left from before. No answer never means yes.
            conn.execute("UPDATE job_requests SET status='stopped', ended_at=?, result=? WHERE status='waiting'",
                         (_stamp(self.clock()), json.dumps({'ok': False, 'reason': STOPPED})))
            conn.execute('CREATE TABLE IF NOT EXISTS job_texts (only_row INTEGER PRIMARY KEY CHECK (only_row=1), chat_id INTEGER, since TEXT)')
            row = conn.execute('SELECT chat_id, since FROM job_texts').fetchone()
            conn.execute('CREATE TABLE IF NOT EXISTS job_brief (day TEXT PRIMARY KEY)')
            # Days that had their brief. All of them, so that a clock that is set back brings none again.
            self._briefed = {row['day'] for row in conn.execute('SELECT day FROM job_brief')}
            conn.execute('CREATE TABLE IF NOT EXISTS job_projects (repo TEXT PRIMARY KEY COLLATE NOCASE)')
            self.projects = self._projects(conn)  # GitHub repositories that a texted job may be about
            # Kept in memory, because the app asks every second or two and may never wait for the file.
            self.open_questions = self._count(conn)
        self._asking, self._choosing = threading.Lock(), threading.Lock()
        # Which chat gets the summaries. Not in the iMessage settings, which an older AgentGate must be able to read.
        self.text_chat = row['chat_id'] if row else None
        self.texts_since = _when(row['since']) if row else None  # when that was last turned on or off

    def _open(self, write: bool = True):
        return _Transaction(self._file, write)

    @contextlib.contextmanager
    def _questions(self):
        """A change that may open or close questions. They are counted again once it is saved, and in the same order."""
        with self._asking:
            with self._open() as conn:
                yield conn
                count = self._count(conn)
            self.open_questions = count

    @staticmethod
    def _count(conn) -> int:
        return conn.execute('SELECT COUNT(*) FROM job_questions WHERE answer IS NULL').fetchone()[0]

    def _job(self, conn, row) -> dict:
        questions = conn.execute('SELECT * FROM job_questions WHERE job_id=? ORDER BY asked_at, rowid', (row['id'],))
        return {'id': row['id'], 'agent': row['agent_id'], 'title': row['title'], 'goal': row['goal'],
                'status': row['status'], 'started_at': row['started_at'], 'active_at': row['active_at'],
                'finished_at': row['finished_at'], 'results': json.loads(row['results']),
                'not_checked': row['not_checked'], 'checks': json.loads(row['checks']) if row['checks'] else None,
                'pending': bool(row['pending']), 'settled': bool(row['settled']),
                'questions': [{key: item[key] for key in ('id', 'text', 'suggestion', 'asked_at', 'answer', 'answered_at')}
                              for item in questions],
                'requests': [self._request(item) for item in conn.execute('SELECT * FROM job_requests WHERE job_id=? ORDER BY asked_at, rowid', (row['id'],))]}

    def _request(self, item) -> dict:
        request = {key: item[key] for key in ('id', 'tool', 'status', 'asked_at', 'ended_at')}
        request['result'] = json.loads(item['result']) if item['result'] else None
        ended = self._ended.get(item['id'])
        if ended is not None:
            request['status'], request['result'], request['ended_at'] = ended
        return request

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
                """SELECT id FROM jobs WHERE status!='working' AND id NOT IN (SELECT job_id FROM job_questions WHERE answer IS NULL)
                   AND id NOT IN (SELECT job_id FROM job_requests WHERE status='waiting')
                   ORDER BY MAX(finished_at, COALESCE((SELECT MAX(answered_at) FROM job_questions WHERE job_id=jobs.id), '')) DESC,
                   rowid DESC LIMIT -1 OFFSET ?""", (KEEP_FINISHED,))]  # the agent has still to read a new answer
            for item in old:
                self._delete(conn, item)
        return {'job_id': job_id}

    def hold(self, agent: str, job_id, tool: str) -> tuple[str, str]:
        """Note a change that is about to wait for the owner. Returns its id and the job's title."""
        now, request_id = _stamp(self.clock()), secrets.token_urlsafe(9)
        with self._open() as conn:
            row = self._mine(conn, agent, job_id)
            if conn.execute('SELECT COUNT(*) FROM job_requests WHERE job_id=?', (row['id'],)).fetchone()[0] >= MAX_REQUESTS:
                raise JobError('This job already has the most requests it can have.')
            conn.execute("INSERT INTO job_requests (id, job_id, tool, status, asked_at) VALUES (?, ?, ?, 'waiting', ?)",
                         (request_id, row['id'], tool, now))
            conn.execute('UPDATE jobs SET active_at=? WHERE id=?', (now, row['id']))
        return request_id, row['title']

    def end_request(self, request_id: str, status: str, result: dict) -> None:
        """Shown at once, even if the file cannot be written yet. The caller then tries again."""
        _, _, ended_at = self._ended.setdefault(request_id, (status, result, _stamp(self.clock())))
        with self._open() as conn:
            conn.execute('UPDATE job_requests SET status=?, result=?, ended_at=? WHERE id=?',
                         (status, json.dumps(result), ended_at, request_id))
        self._ended.pop(request_id, None)

    def ask(self, agent: str, job_id, question, suggestion) -> dict:
        question = _text(question, 'question', TEXT_LIMIT)
        suggestion = _text(suggestion, 'suggestion', TEXT_LIMIT, empty=True)
        now, question_id = _stamp(self.clock()), secrets.token_urlsafe(9)
        with self._questions() as conn:
            row = self._mine(conn, agent, job_id)
            if conn.execute('SELECT COUNT(*) FROM job_questions WHERE job_id=?', (row['id'],)).fetchone()[0] >= MAX_QUESTIONS:
                raise JobError('This job already has the most questions it can have.')
            if conn.execute("""SELECT COUNT(*) FROM job_questions JOIN jobs ON jobs.id=job_id
                               WHERE agent_id=? AND answer IS NULL""", (agent,)).fetchone()[0] >= MAX_OPEN_QUESTIONS:
                raise JobError('Too many of your questions are still unanswered. Go on without this one.')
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
            look = any(item['pull_request'] for item in results)
            conn.execute('UPDATE jobs SET status=?, results=?, not_checked=?, finished_at=?, active_at=?, pending=?, settled=? WHERE id=?',
                         (outcome, json.dumps(results), not_checked, now, now, int(look), int(not look), row['id']))
        return {'finished': True}

    def for_agent(self, agent: str, job_id='') -> list[dict]:
        """One of an agent's own jobs, or all: the unfinished ones first, then by start or latest answer, with the owner's answers and without what AgentGate found."""
        with self._open(write=False) as conn:
            rows = [self._mine(conn, agent, job_id, working=False)] if job_id else conn.execute(
                """SELECT * FROM jobs WHERE agent_id=? ORDER BY status!='working', MAX(started_at, COALESCE(
                       (SELECT MAX(answered_at) FROM job_questions WHERE job_id=jobs.id), '')) DESC, rowid DESC LIMIT ?""",
                (agent, MAX_WORKING + 20)).fetchall()
            jobs = [self._job(conn, row) for row in rows]
        return [{'job_id': job['id'], **{key: job[key] for key in ('title', 'goal', 'status', 'started_at', 'finished_at', 'results', 'not_checked')},
                 'questions': [{key: item[key] for key in ('text', 'suggestion', 'answer')} for item in job['questions']],
                 'requests': [{'request_id': item['id'], **{key: item[key] for key in ('tool', 'status', 'result')}}
                              for item in job['requests']]}
                for job in jobs]

    # --- what the owner sees and does ----------------------------------------------

    def all(self) -> list[dict]:
        """Every job that is kept: working ones first, then the newest."""
        with self._open(write=False) as conn:
            rows = conn.execute("""SELECT * FROM jobs ORDER BY status!='working', COALESCE(finished_at, started_at) DESC,
                                   rowid DESC""").fetchall()
            return [self._job(conn, row) for row in rows]

    def answer(self, question_id, answer) -> None:
        answer = _text(answer, 'The answer', TEXT_LIMIT)
        with self._questions() as conn:
            changed = conn.execute('UPDATE job_questions SET answer=?, answered_at=? WHERE id=? AND answer IS NULL',
                                   (answer, _stamp(self.clock()), question_id if isinstance(question_id, str) else ''))
            if not changed.rowcount:
                raise JobError('That question was already answered or removed.')

    def answer_by_code(self, code: str, answer) -> str:
        """Save the answer to the open question with this code. Returns its job's title."""
        answer = _text(answer, 'The answer', TEXT_LIMIT)
        with self._questions() as conn:
            # Answered ones count too: a late reply to one of those must not reach another with the same code.
            found = [row for row in conn.execute('SELECT job_questions.id, title, answer FROM job_questions JOIN jobs ON jobs.id=job_id')
                     if answer_code(row['id']) == code]
            if len(found) != 1 or found[0]['answer'] is not None:
                raise JobError('No open question matches that code. See AgentGate → Jobs.')
            conn.execute('UPDATE job_questions SET answer=?, answered_at=? WHERE id=?', (answer, _stamp(self.clock()), found[0]['id']))
        return found[0]['title']

    @staticmethod
    def _delete(conn, job_id) -> int:
        conn.execute('DELETE FROM job_questions WHERE job_id=?', (job_id,))
        conn.execute('DELETE FROM job_requests WHERE job_id=?', (job_id,))
        return conn.execute('DELETE FROM jobs WHERE id=?', (job_id,)).rowcount

    def remove(self, job_id) -> None:
        with self._questions() as conn:
            if not self._delete(conn, job_id if isinstance(job_id, str) else ''):
                raise JobError('That job was already removed.')

    @staticmethod
    def _projects(conn) -> list[str]:
        return [row['repo'] for row in conn.execute('SELECT repo FROM job_projects ORDER BY repo')]

    def now(self) -> str:
        return _stamp(self.clock())

    @contextlib.contextmanager
    def _change_projects(self):
        """The list in memory follows the saved one in the same order, or a removed project could come back."""
        with self._choosing:
            with self._open() as conn:
                yield conn
                projects = self._projects(conn)
            self.projects = projects

    def add_project(self, repo) -> None:
        found = REPOSITORY.fullmatch(repo.strip()) if isinstance(repo, str) else None
        if found is None or found[2] in ('.', '..'):
            raise JobError('Write the project as OWNER/NAME, as GitHub shows it.')
        with self._change_projects() as conn:
            if len(self._projects(conn)) >= MAX_PROJECTS:
                raise JobError('The list is full. Remove a project first.')
            conn.execute('INSERT OR IGNORE INTO job_projects VALUES (?)', (f'{found[1]}/{found[2]}',))

    def remove_project(self, repo) -> None:
        with self._change_projects() as conn:
            conn.execute('DELETE FROM job_projects WHERE repo=?', (repo if isinstance(repo, str) else '',))

    def unfinished(self, agent: str, until: str = '9999') -> list[str]:
        with self._open(write=False) as conn:
            return [row['id'] for row in conn.execute("SELECT id FROM jobs WHERE agent_id=? AND status='working' AND started_at<=?", (agent, until))]

    # --- checking and telling ------------------------------------------------------

    def unsettled(self) -> list[dict]:
        with self._open(write=False) as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status!='working' AND settled=0 ORDER BY finished_at").fetchall()
            return [self._job(conn, row) for row in rows]

    def save_checks(self, job_id: str, checks: list[dict], *, pending: bool, settled: bool) -> None:
        """``pending``: a better answer should come soon. ``settled``: there is no reason to look again."""
        with self._open() as conn:
            conn.execute('UPDATE jobs SET checks=?, pending=?, settled=? WHERE id=?',
                         (json.dumps(checks), int(pending), int(settled), job_id))

    def send_texts_to(self, chat_id: int | None) -> None:
        """Turn the summaries on for one chat, or off. Jobs that finished before are not news."""
        if chat_id is not None and chat_id == self.text_chat:
            return  # on already, so a text that is still to come stays so
        now = lambda: self.clock().astimezone(dt.timezone.utc)  # only once the file is ours: until then nothing has changed
        with self._open() as conn:
            if chat_id is not None:
                conn.execute("UPDATE jobs SET told=1 WHERE status!='working'")
            conn.execute('INSERT OR REPLACE INTO job_texts VALUES (1, ?, ?)', (chat_id, now().isoformat()))
        self.texts_since, self.text_chat = now(), chat_id
        self._not_told.clear()

    def daytime(self, zone=None) -> bool:
        return daytime(self.clock(), zone)

    def brief_day(self, zone=None) -> dt.date | None:
        """Today, if its brief is still to come. There is none on the day that texts were turned on."""
        local = self.clock().astimezone(zone)
        today = local.date()
        if not FIRST_HOUR <= local.hour < BRIEF_UNTIL or self.texts_since is None or self.texts_since >= at(today, FIRST_HOUR, zone):
            return None
        return today if today.isoformat() not in self._briefed or BRIEF + today.isoformat() in self._not_told else None

    def on_time(self, job_ids: list[str], zone=None) -> bool:
        """Whether a text with these in it may still go out: the computer may have slept since it was prepared."""
        local = self.clock().astimezone(zone)
        days = [item.removeprefix(BRIEF) for item in job_ids if item.startswith(BRIEF)]
        return self.daytime(zone) and all(day == local.date().isoformat() and local.hour < BRIEF_UNTIL for day in days)

    def next_summary(self, zone=None, night=None) -> tuple[list[str], str] | None:
        """The text that is due now, with the jobs in it. Call ``mark_told`` just before sending it.

        With ``night``, the first one of a day is the morning brief. Its text is empty if there is nothing to tell.
        """
        now = self.clock()
        if not self.daytime(zone):
            return None
        day = self.brief_day(zone) if night is not None else None
        with self._open(write=False) as conn:
            rows = [row for row in conn.execute("SELECT * FROM jobs WHERE status!='working' ORDER BY finished_at, rowid")
                    if not row['told'] or row['id'] in self._not_told]
            if not rows and day is None:
                return None
            working = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='working'").fetchone()[0]
            waited = not rows or now - _when(rows[0]['finished_at']) >= WAIT_FOR_OTHERS
            if not waited and (working or any(row['pending'] for row in rows)):
                return None
            told, jobs = [row['id'] for row in rows], [self._job(conn, row) for row in rows]
            if day is None:
                return told, summary(jobs, working)
            asked = [self._job(conn, row) for row in conn.execute("""SELECT * FROM jobs WHERE id IN
                (SELECT job_id FROM job_questions WHERE answer IS NULL) ORDER BY started_at, rowid""") if row['id'] not in told]
        yesterday = day - dt.timedelta(days=1)
        return [*told, BRIEF + day.isoformat()], brief(jobs, working, night.lines(at(yesterday, LAST_HOUR, zone)),
                                                       asked, _stamp(at(yesterday, FIRST_HOUR, zone)))

    def mark_told(self, job_ids: list[str]) -> None:
        with self._open() as conn:
            conn.executemany('UPDATE jobs SET told=1 WHERE id=?', [(job_id,) for job_id in job_ids])
            day = next((item.removeprefix(BRIEF) for item in job_ids if item.startswith(BRIEF)), None)
            if day is not None:
                conn.execute('INSERT OR IGNORE INTO job_brief VALUES (?)', (day,))
        if day is not None:
            self._briefed.add(day)
        self._not_told.difference_update(job_ids)

    def not_told(self, job_ids: list[str]) -> None:
        """Their text was not sent after all. It still comes if this cannot be saved, unless AgentGate ends first."""
        self._not_told.update(job_ids)
        try:
            with self._open() as conn:
                conn.executemany('UPDATE jobs SET told=0 WHERE id=?', [(job_id,) for job_id in job_ids])
                conn.executemany('DELETE FROM job_brief WHERE day=?', [(item.removeprefix(BRIEF),) for item in job_ids])
        except (sqlite3.Error, ValueError):
            pass


class _Transaction:
    def __init__(self, file: _JobsFile, write: bool):
        self._file, self._write = file, write

    def __enter__(self):
        self._conn = self._file._connect()
        try:
            self._conn.execute('BEGIN IMMEDIATE' if self._write else 'BEGIN')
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

_SCHEME = re.compile(r'\b([a-z][a-z0-9+.-]*:)(?=\S)', re.IGNORECASE)
_DOT = re.compile(r'(?<=\S)[.\u3002\uff0e\uff61](?=\w*[^\W\d])')
_ADDRESS = re.compile(r'\d{1,3}(?:\.\d{1,3}){3}')


def _no_links(text: str) -> str:
    """A phone also makes links of bare names such as example.com and of mailto:. A space keeps them readable and dead."""
    text = _ADDRESS.sub(lambda found: found[0].replace('.', ' .'), _LINK.sub('(link)', text))
    return _DOT.sub(' .', _SCHEME.sub(r'\1 ', text))


def quoted(text: str, limit: int) -> str:
    """An agent's words as one short line in quotes, which can neither hold a link nor end the quote early."""
    line = one_line(_no_links(one_line(text, limit * 2)), limit)
    return '“' + line.replace('“', '"').replace('”', '"') + '”'


def answer_code(question_id: str) -> str:
    """Says which question a text answers. It is no secret: only the owner's own chat is read."""
    return hashlib.sha256(question_id.encode()).hexdigest()[:6]


def _ask(question: dict) -> list[str]:
    """A code only for a question that is shown as the agent wrote it, so that nobody says yes to half of one."""
    asked, suggested = quoted(question['text'], 160), quoted(question['suggestion'], 160)
    lines = [f'Asks you: {asked}']
    if question['suggestion']:
        lines.append(f'It would: {suggested}')
    whole = asked == f'“{question["text"]}”' and suggested == f'“{question["suggestion"]}”'
    return [*lines, f'Reply "answer {answer_code(question["id"])}" and your answer.' if whole else 'Shown in part. Answer it in AgentGate → Jobs.']


def _finished(jobs: list[dict], working: int) -> str:
    return f'{count(len(jobs), "job")} finished{f", {working} still going" if working else ""}.'


def summary(jobs: list[dict], working: int = 0) -> str:
    return _whole([f'AgentGate: {_finished(jobs, working)}', *_reports(jobs)])


def brief(jobs: list[dict], working: int, night: list[str], asked: list[dict], news_since: str) -> str:
    """``asked``: other jobs with open questions. Ones from before ``news_since`` are counted, but are no reason for a text."""
    new = [(job, question) for job in asked for question in job['questions'] if question['answer'] is None and question['asked_at'] >= news_since]
    older = sum(question['answer'] is None for job in asked for question in job['questions']) - len(new)
    if not jobs and not night and not new:
        return ''
    lines = ['AgentGate: good morning.']
    if jobs:
        lines.append(_finished(jobs, working))
    elif working:
        lines.append(f'{count(working, "job")} still going.')
    lines += night
    if new:
        lines.append(f'New questions for you from other jobs: {len(new)}.')
    if older:
        lines.append(f'Older questions for you: {older}. They are in Jobs.')
    lines += _reports(jobs)  # before the questions: a long text is cut at its end, and the questions stay in Jobs
    for job, question in new[:3]:
        lines += ['', f'{quoted(job["title"], 80)}, from {_no_links(one_line(job["agent"], 40))}:', *_ask(question)]
    if len(new) > 3:
        lines += ['', f'And {count(len(new) - 3, "more question")}.']
    return _whole(lines, 3950)  # room for what stands above the jobs


def _reports(jobs: list[dict]) -> list[str]:
    lines = []
    for job in jobs[:SUMMARY_JOBS]:
        lines.append('')
        lines.append(f'{quoted(job["title"], 80)}: {_no_links(one_line(job["agent"], 40))} says it is {job["status"]}.')
        checks = [check for check in job['checks'] or [] if check]
        lines += [f'Checked: {_no_links(check["text"])}' for check in checks]  # an agent chose the repository's name
        if not checks:
            lines.append('Not checked yet.' if any(item['pull_request'] for item in job['results']) else 'Nothing AgentGate can check.')
        for question in [question for question in job['questions'] if question['answer'] is None][:3]:
            lines += _ask(question)
        waiting = sum(item['status'] == 'waiting' for item in job.get('requests', ()))
        if waiting:
            lines.append(f'Waits for your approval: {waiting} request{"" if waiting == 1 else "s"}.')
    if len(jobs) > SUMMARY_JOBS:
        lines += ['', f'And {len(jobs) - SUMMARY_JOBS} more.']
    return lines


def _whole(lines: list[str], limit: int = 3500) -> str:
    lines = [*lines, '', 'See the rest in AgentGate → Jobs.']
    text = '\n'.join(lines)
    return text if len(text) <= limit else text[:limit - 100].rsplit('\n', 1)[0] + '\n…\nSee the rest in AgentGate → Jobs.'


# --- looking for itself ------------------------------------------------------------

def _runs(github, **where) -> tuple[list[dict], bool]:
    """Every workflow run of a commit, and whether that is all of them."""
    runs = []
    for page in range(1, RUN_PAGES + 1):
        found = github.call('workflow_runs', **where, limit=100, page=page)
        runs += found
        if len(found) < 100:
            return runs, True
    return runs, False


def _passed(run: dict) -> bool:
    return run.get('status') == 'completed' and run.get('conclusion') in PASSED


def check_pull(github, link: str, *, early: bool = False) -> dict:
    """What GitHub says about a pull request an agent named. Only AgentGate's words and GitHub's facts.

    ``pending``: a better answer should come soon. ``final``: it cannot change any more.
    """
    owner, repo, number = PULL.fullmatch(link).groups()

    def found(verdict, text, *, pending=False, final=False):
        return {'verdict': verdict, 'text': f'{repo} #{number} {text}', 'pending': pending, 'final': final}
    try:
        pull = github.call('pull', owner=owner, repo=repo, number=int(number))
    except Exception as error:  # the message may hold anything; only whether GitHub knows it matters
        if getattr(error, 'status', None) == 404:
            return found('problem', 'was not found with your GitHub sign-in.')
        return found('unknown', 'could not be checked.', pending=True)
    merged = pull.get('merged') is True
    if pull.get('state') != 'open' and not merged:
        return found('problem', 'was closed without being merged.')
    state = 'is merged' if merged else 'is a draft' if pull.get('draft') else 'is open'
    if not merged and pull.get('mergeable') is False:
        return found('problem', f'{state}, and conflicts with the branch it goes into.')
    try:
        runs, complete = _runs(github, owner=owner, repo=repo, commit=(pull.get('head') or {}).get('sha'))
    except Exception:
        return found('unknown', f'{state}, but its checks could not be read.', pending=True)
    branch = (pull.get('head') or {}).get('ref')
    newest, unclear = {}, False  # two workflows may have the same name, so the name alone does not tell them apart
    for run in sorted(runs, key=lambda run: (str(run.get('created_at')), run.get('id') or 0)):
        # Two pull requests can have the same commit, and a check of one says nothing about the other.
        same_branch = branch is not None and run.get('head_branch') == branch
        if str(run.get('event')).startswith('pull_request'):
            pulls = set(run.get('pull_requests') or ())
            if int(number) not in pulls if pulls else not same_branch:
                continue
            related, surely = True, pulls == {int(number)}
        else:  # a run for a branch, such as after a push
            related = surely = same_branch
        key = run.get('workflow_id'), run.get('name'), run.get('event'), run.get('head_branch')
        older, older_surely, _ = newest.get(key, (None, True, True))
        # Runs for another branch follow each other there, so only those for this pull request can be mixed up.
        unclear = unclear or related and older is not None and not _passed(older) and not (surely and older_surely)
        newest[key] = run, surely, related
    # The commit failing on another branch is worth a look. Passing there does not confirm this pull request.
    newest = [run for run, _, related in newest.values() if related or not _passed(run)]
    failed = [run for run in newest if run.get('status') == 'completed' and not _passed(run)]
    running = any(run.get('status') != 'completed' for run in newest)
    if failed:
        return found('problem', f'{state}, and {len(failed)} of {len(newest)} GitHub checks did not pass.', pending=running)
    if running:
        return found('unknown', f'{state}, and its GitHub checks are still running.', pending=True)
    if unclear:
        return found('unknown', f'{state}. An earlier GitHub check did not pass, and the later one may be for another pull request.')
    if not complete:
        return found('unknown', f'{state}, and has more GitHub checks than AgentGate reads.')
    if not newest:
        return found('unknown', f'{state}. GitHub ran no checks on it.', pending=early)
    if not merged and pull.get('mergeable') is not True:
        return found('unknown', f'{state}, and GitHub has not said whether it can be merged.', pending=True)
    return found('ok', f'{state}, and its GitHub checks passed.', final=merged)


class _Stoppable:
    """GitHub for one lookup. A thread cannot be ended, so after a stop it makes no further request."""

    def __init__(self, github):
        self._github, self.stopped = github, False

    def _go_on(self):
        if self.stopped:
            raise JobError('The lookup was stopped.')

    def call(self, operation, **arguments):
        # The client may wait for another request first, so it asks again just before sending.
        return self._github.call(operation, before_dispatch=self._go_on, **arguments)


class JobChecker:
    """Looks up what finished jobs claim, while GitHub's answer can still change."""

    def __init__(self, jobs: Jobs, github, *, seconds: float = CHECK_SECONDS):
        self._jobs, self._github, self._seconds = jobs, github, seconds
        self._finished = asyncio.Event()
        self._looked = {}  # job id -> when, for answers that are complete

    def finished(self) -> None:
        self._finished.set()

    async def check(self) -> None:
        unsettled = await asyncio.to_thread(self._jobs.unsettled)
        self._looked = {job['id']: self._looked[job['id']] for job in unsettled if job['id'] in self._looked}
        for job in unsettled:
            now = self._jobs.clock()
            if job['id'] in self._looked and now - self._looked[job['id']] < LOOK_AGAIN:
                continue
            age, checks = now - _when(job['finished_at']), []
            for result in job['results']:
                if not result['pull_request']:
                    checks.append(None)
                    continue
                github = _Stoppable(self._github)
                try:
                    async with asyncio.timeout(CHECK_TIMEOUT):
                        checks.append(await asyncio.to_thread(check_pull, github, result['pull_request'], early=age < CHECKS_APPEAR))
                except asyncio.TimeoutError:
                    checks.append({'verdict': 'unknown', 'text': 'GitHub did not answer in time.', 'pending': True, 'final': False})
                finally:
                    github.stopped = True
            made = [check for check in checks if check]
            late = age >= STOP_CHECKING  # looked at once all the same: AgentGate may not have been running before
            pending = not late and any(check['pending'] for check in made)
            await asyncio.to_thread(self._jobs.save_checks, job['id'], checks, pending=pending,
                                    settled=late or all(check['final'] for check in made))
            if not pending:
                self._looked[job['id']] = now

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
    unknown = {'ok': False, 'reason': 'Authenticated agent identity is missing, inactive, or does not match the request.'}

    async def act(agent, method: str, *arguments) -> dict:
        resolved, guard = identity_resolver(agent)
        if resolved is None or not guard():
            return unknown
        jobs = getattr(broker, 'jobs', None)
        if jobs is None:
            return {'ok': False, 'reason': 'Jobs are not available on this broker.'}
        async def do():
            data = await (broker.held.request(resolved, *arguments) if method == 'request'
                          else asyncio.to_thread(getattr(jobs, method), resolved, *arguments))
            if method != 'for_agent':
                broker.audit.log_applied(agent=resolved, credential_requested=f'job:{method}', policy_matched='jobs',
                                         decision='completed', mode='jobs', token_expiry=None)
            return data
        try:
            data = await to_the_end(do())  # what is saved is also logged
        except JobError as error:
            return {'ok': False, 'reason': str(error)}
        except (sqlite3.Error, ValueError):
            return {'ok': False, 'reason': 'The job could not be saved.'}
        if method == 'for_agent' and not guard():  # revoked while it was being read
            return unknown
        checker = getattr(broker, 'job_checker', None)
        if method == 'finish' and checker is not None:
            checker.finished()
        return {'ok': True, 'data': data}

    @mcp.tool(name='jobs.start')
    async def start(title: str, goal: str = '', agent: str | None = None) -> dict:
        """Say that you are starting a job the owner handed you. Returns its job_id. It gives you no extra access."""
        return await act(agent, 'start', title, goal)

    @mcp.tool(name='jobs.list')
    async def list_jobs(job_id: str = '', agent: str | None = None) -> dict:
        """List your own jobs, or only the one with this job_id: what you reported, the owner's answers and what became of your requests."""
        return await act(agent, 'for_agent', job_id)

    @mcp.tool(name='jobs.ask')
    async def ask(job_id: str, question: str, suggestion: str = '', agent: str | None = None) -> dict:
        """Leave a question for the owner and go on with the rest of the job. It returns at once, without an answer.

        Ask only what the owner has to decide, and say what you would do. Look for the answer with jobs.list.
        """
        return await act(agent, 'ask', job_id, question, suggestion)

    @mcp.tool(name='jobs.request')
    async def request(job_id: str, tool: str, arguments: dict, agent: str | None = None) -> dict:
        """Ask for a change that the owner must approve, and go on without waiting. Use it when they may be away or asleep.

        tool is one of gmail.send_draft, github.create_issue, github.create_comment, calendar.create_event,
        calendar.change_event, calendar.cancel_event and calendar.answer_invitation, with that tool's own arguments.
        It waits for up to 24 hours. Nothing happens before the owner approves. Look for the result with jobs.list,
        under the request_id that this returns. That is AgentGate's own, not the request_id that some tools take in arguments.
        """
        answer = await act(agent, 'request', job_id, tool, arguments)
        if answer['ok'] and answer['data']['status'] not in ('waiting', 'done'):  # it ended before the owner was asked
            return {'ok': False, 'reason': answer['data']['result'].get('reason') or 'The request failed.'}
        return answer

    @mcp.tool(name='jobs.finish')
    async def finish(job_id: str, outcome: str, results: list[dict], not_checked: str = '', agent: str | None = None) -> dict:
        """Report a job as done or stuck. The owner gets this report, and AgentGate checks the pull requests itself.

        Each result is {"text": ..., "pull_request": "https://github.com/OWNER/REPO/pull/NUMBER"}; leave out
        pull_request when there is none. Say in not_checked what you did not test.
        """
        return await act(agent, 'finish', job_id, outcome, results, not_checked)
