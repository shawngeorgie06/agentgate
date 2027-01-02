"""Jobs the owner texts to AgentGate: Claude Code works on a copy of a project, and AgentGate makes the pull request.

Claude Code runs in its own sandbox with the owner's Claude subscription. It cannot read a sign-in, reach GitHub or
change anything but its copy. AgentGate takes the files it leaves, and makes one new branch and one pull request of
them. Nothing here can merge, and nothing starts before the owner said go.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import getpass
import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

from broker.jobs import PULL, TEXT_LIMIT, TITLE_LIMIT, JobError, to_the_end
from broker.imessage_wording import one_line

WORKER = 'Claude Code'  # an agent's name cannot have a space, so no agent can take this one
MODEL = 'claude-sonnet-5-6'
WORK_MINUTES = 90
COMMAND_SECONDS, CLONE_SECONDS = 300, 900
SAVE_AGAIN, SAVE_AGAIN_MOST = 5.0, 300.0  # seconds
DELETE_SECONDS = 120
STOP_SECONDS = 3  # macOS gives a service that it stops 20 seconds in all
MAX_WAITING = 5
MAX_FILES = 300
OUTPUT_LIMIT = 4_000_000
# Package registries only. GitHub is not one of them: what can be read there could also be written there.
REGISTRIES = ('registry.npmjs.org', 'pypi.org', 'files.pythonhosted.org')
# What runs on GitHub with the owner's secrets is not for an unattended job to change.
PROTECTED = ('.github/', '.circleci/', '.gitmodules/')
# An underscore may stand before a key, as in backup_sk-…, but 'task-…' is none.
KEY = (r'(?:gh[pousr]_[A-Za-z0-9]{20}|github_pat_[A-Za-z0-9_]{20}|(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{20}|AKIA[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{30}'
       r'|xox[a-z]-[A-Za-z0-9-]{10}|npm_[A-Za-z0-9]{36}|pypi-[A-Za-z0-9_-]{50}|glpat-[A-Za-z0-9_-]{20}|hf_[A-Za-z0-9]{30}'
       r'|[sr]k_live_[A-Za-z0-9]{16})|-----BEGIN [A-Z ]*PRIVATE KEY-----)')
SECRET, ADDED_SECRET = re.compile(KEY), re.compile(r'^\+.*' + KEY, re.MULTILINE)
BRANCH = re.compile(r'(?!-)[^\x00-\x20\x7f]{1,255}')  # git has checked the rest; it must not read as an option
OLDEST = 2, 1, 354  # Claude Code from before does not know MODEL, or every limit in settings()
ENDED_EARLY = 'AgentGate stopped before it could save how this job ended. Look on GitHub for a pull request or a branch whose name starts with agentgate/ before you text it again.'
SIGN_IN = 'Claude Code is not signed in with your Claude subscription on this computer. Open Terminal, type claude, and sign in with /login. Then text the job again.'

REPORT = {
    'type': 'object', 'additionalProperties': False, 'required': ['finished', 'title', 'summary', 'not_checked'],
    'properties': {
        'finished': {'type': 'boolean', 'description': 'Whether the whole task is done.'},
        'title': {'type': 'string', 'description': 'What changed, as a pull request title of at most 70 characters.'},
        'summary': {'type': 'string', 'description': 'What you changed and why, and what you assumed. Plain words, at most 900 characters.'},
        'not_checked': {'type': 'string', 'description': 'What you could not test, or an empty text.'},
    },
}


def prompt(repo: str, task: str) -> str:
    return f"""The owner of {repo} sent you this task by text message:

<task>
{task}
</task>

You are in a fresh copy of {repo}. Read CLAUDE.md and AGENTS.md first, if they are here, and follow them.
Nobody can answer a question while you work. Take the simplest reading of the task, and say in the summary what you assumed. If it is too unclear to do well, or already done, change nothing and say so.
You cannot commit, push or reach GitHub. Leave your changes in the files: AgentGate makes one pull request of them, and the owner reads it before anything is merged.
Do only this task. Do not change anything in .github. Do not leave notes, logs or other files that do not belong in the project.
Run the tests you can. For Swift, use: swift build --disable-sandbox --cache-path "$TMPDIR/c" --config-path "$TMPDIR/f" --security-path "$TMPDIR/s", with CLANG_MODULE_CACHE_PATH="$TMPDIR/clang". Some tools do not work in this sandbox; say in not_checked what you could not run, and never claim a check that you did not see pass.
You have {WORK_MINUTES} minutes."""


class Problem(Exception):
    """Why a job ended without a pull request, in words for the owner."""


def settings(git_dir: Path, readable=(), writable=()) -> dict:
    """Claude Code's settings for one job. They come with the command, so no file in the project can change them."""
    return {
        'disableAllHooks': True,
        'permissions': {'blockReadsOutsideWorkingDirectories': True, 'denyInsteadOfPrompting': True,
                        'allow': ['Read', 'Edit', 'Write', 'Glob', 'Grep', 'Bash']},
        'sandbox': {
            'enabled': True, 'failIfUnavailable': True, 'autoAllowBashIfSandboxed': True,
            'allowUnsandboxedCommands': False, 'allowAppleEvents': False,
            'filesystem': {'allowRead': [str(git_dir), *map(str, readable)], 'denyWrite': [str(git_dir)],
                           **({'allowWrite': list(writable)} if writable else {})},
            'network': {'strictAllowlist': True, 'allowedDomains': list(REGISTRIES)},
        },
    }


def node_folder(home: Path) -> Path | None:
    """The newest Node.js that nvm installed. It is below the home folder, which the sandbox hides."""
    found = [(tuple(map(int, version[0].split('.'))), path) for path in (home / '.nvm/versions/node').glob('v*')
             if (version := re.findall(r'^v(\d+\.\d+\.\d+)$', path.name)) and (path / 'bin/node').is_file()]
    return max(found)[1] if found else None


def swift_folders(work: Path) -> list[str]:
    """Where Swift builds must write on a Mac. Other programs use the first one too, so only Swift projects get them."""
    if sys.platform != 'darwin' or not ((work / 'Package.swift').is_file() or any(work.glob('*.xcodeproj'))):
        return []
    # _CS_DARWIN_USER_TEMP_DIR, which not every Python knows by name
    temporary = os.path.realpath(os.confstr(65537))
    return [f'{temporary}/TemporaryItems', f'{temporary}/TemporaryDirectory.**']


_WITH_SLASH = re.compile(r'\S*/\S*')


def names(text: str, repo: str) -> bool:
    """Whether a text names this project, as people type it: 'readiness-coach' is also 'Readiness Coach', and 'NotchPill' 'notch pill'.

    What has a slash in it counts only as this OWNER/NAME, or as an address on GitHub that begins with it.
    """
    exact = re.compile(r'(?:(?:https?://)?(?:www\.)?github\.com/)?' + re.escape(repo) + r"(?:\.git)?(?:['’]s)?(?:[/?#].*)?", re.IGNORECASE)
    if any(exact.fullmatch(written.strip('.,;:!?()<>[]{}"\'“”‘’`*')) for written in _WITH_SLASH.findall(text)):
        return True
    name = repo.partition('/')[2]
    words = re.findall(r'[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+', name)
    return re.search(r'(?<![A-Za-z0-9])(?<![A-Za-z0-9][._-])' + r'[\s._-]*'.join(map(re.escape, words or [name])) + r'(?![._-]?[A-Za-z0-9])',
                     _WITH_SLASH.sub(' / ', text), re.IGNORECASE) is not None


def find_program(name: str, home: Path) -> str:
    """A background service has a short PATH, so look where these are usually installed."""
    for folder in (home / '.local/bin', Path('/opt/homebrew/bin'), Path('/usr/local/bin'), Path('/usr/bin')):
        if os.access(folder / name, os.X_OK) and (folder / name).is_file():
            return str(folder / name)
    raise Problem(f'AgentGate could not find the program {name} on this computer.')


class Builder:
    def __init__(self, jobs, *, audit=None, finished=None, home: Path | None = None, folder: Path | None = None, programs=None,
                 github: str = 'https://github.com'):
        self._jobs, self._audit = jobs, audit
        self._finished = finished or (lambda: None)  # tells the checker to look at the pull request
        self._home = home or Path.home()
        # Its own for every jobs file: another AgentGate on this computer, such as a test, empties its folder when it starts.
        self._folder = folder or self._home / '.cache' / 'agentgate-jobs' / hashlib.sha256(str(jobs.path.resolve()).encode()).hexdigest()[:16]
        self._programs = programs or (lambda name: find_program(name, self._home))
        self.github = github
        self._unsaved, self._saving = {}, None  # reports that the jobs file did not take yet, and the task that tries again
        self._waiting = []  # (job_id, repo, task), oldest first
        self._arrived = asyncio.Event()
        self._working = None  # (job_id, asyncio task, repo) of the one that is going
        self._said_go = {}  # job_id -> when the owner's go for it was sent; kept, as a job can still be ending after its report
        self._starting = []  # [repo, why it was stopped, when the go was sent] of those that are being saved and not in line yet
        self._reported = set()
        self.pushed = ''  # what may be on GitHub already, if the job ends now
        self._since = jobs.now()  # jobs that are unfinished since before this are from before a stop; None once they are found
        self._finding = threading.Lock()
        self._find_old()

    # --- for the owner -------------------------------------------------------------

    def named_in(self, text: str) -> list[str]:
        """The chosen projects that a text names."""
        return [repo for repo in self._jobs.projects if names(text, repo)]

    async def start(self, repo: str, task: str, said_go: dt.datetime | None = None) -> int:
        """Put it in line. Returns how many go before it."""
        if repo not in self._jobs.projects:
            raise JobError('That project is no longer in the list in AgentGate → Jobs.')
        if len(self._waiting) + len(self._starting) >= MAX_WAITING:
            raise JobError('Too many jobs are waiting already. Text it again when one is finished.')
        title = one_line(f'{repo.partition("/")[2]}: {task}', TITLE_LIMIT)
        new = [repo, '', said_go]
        self._starting.append(new)
        try:
            if self._since:  # first find the old ones, or this job could be taken for one of them
                await to_the_end(asyncio.to_thread(self._find_old))
                self._go_on_saving()
                if self._since:
                    raise JobError('The list of jobs is busy. Text it again in a minute.')
            return await to_the_end(self._start(new, title, task))
        finally:
            self._begun(new)

    def _begun(self, new):
        self._starting = [item for item in self._starting if item is not new]

    async def _start(self, new, title, task):
        job = await asyncio.to_thread(self._jobs.start, WORKER, title, task)
        self._log('job:start')
        if new[1]:
            await self._finish(job['job_id'], 'stuck', new[1])
            raise JobError(new[1])
        before = len(self._waiting) + (self._working is not None)
        self._begun(new)  # in the same moment, so that it is never counted twice or not at all
        self._waiting.append((job['job_id'], new[0], task))
        self._said_go[job['job_id']] = new[2]
        self._arrived.set()
        return before

    def busy(self) -> list[str]:
        return [*([self._working[0]] if self._working else []), *(job_id for job_id, _, _ in self._waiting)]

    def going(self) -> bool:
        """Whether there is anything to stop."""
        return bool(self._starting or set(self.busy()) - self._reported)  # after its report, a job only clears up

    def unsaved(self) -> list[str]:
        """Jobs that ended, but whose report is not in the list yet."""
        return list(self._unsaved)

    def starting(self) -> bool:
        """A job may be saved already and not be in line yet."""
        return bool(self._starting)

    async def stop(self, job_id: str | None = None, *, sent: dt.datetime | None = None) -> int:
        """Stop one job, or all of them. A stop that was sent before the go for a job is not meant for that job. What is already on GitHub stays there. Returns how many were stopped."""
        while job_id is not None and self._starting and job_id not in self.busy():  # it could be the one that is being saved
            await asyncio.sleep(0.02)
        return await to_the_end(self._stop(lambda job, _, said_go: job_id in (None, job) and (sent is None or said_go is None or said_go < sent), 'You stopped this job before it began.'))

    async def removed(self, repo: str) -> int:
        """The owner took this project off the list. Its jobs end, also if it is put back on the list later."""
        return await to_the_end(self._stop(lambda _job, project, _go: project.casefold() == repo.casefold(), 'You removed this project from the list, so this job did not begin.'))

    async def _stop(self, chosen, text):
        waiting = [item for item in self._waiting if chosen(*item[:2], self._said_go.get(item[0]))]
        self._waiting = [item for item in self._waiting if item not in waiting]
        starting = [item for item in self._starting if not item[1] and chosen('', item[0], item[2])]
        for item in starting:  # it has no number yet, and ends itself once it is saved
            item[1] = text
        going, work = self._working[:2] if self._working is not None and self._working[0] not in self._reported and chosen(self._working[0], self._working[2], self._said_go.get(self._working[0])) else ('', None)
        if work is not None:  # before anything that may take time
            work.cancel()
        for item in waiting:  # all at once, so that none can be removed from the list while another is saved
            self._report(item[0], 'stuck', text)
        for item in waiting:
            await to_the_end(self._save(item[0]))
        self._go_on_saving()
        if work is not None:
            await asyncio.wait({work})
            await self._finish(going, 'stuck', 'This job was stopped.')
        return len(starting) + len(waiting) + (work is not None)

    def _log(self, resource, decision='completed'):
        if self._audit is not None:
            self._audit.log_applied(agent='operator', credential_requested=resource, policy_matched='texted-job',
                                    decision=decision, mode='jobs', token_expiry=None)

    # --- the work --------------------------------------------------------------------

    async def run(self) -> None:
        try:
            await asyncio.to_thread(_delete, self._folder)  # when AgentGate stops, the reports do not wait for this
            for job_id in list(self._unsaved):
                await to_the_end(self._save(job_id))
            self._go_on_saving()
            while True:
                while not self._waiting:
                    self._arrived.clear()
                    await self._arrived.wait()
                job_id, repo, task = self._waiting.pop(0)
                work = asyncio.create_task(self._job(job_id, repo, task))
                self._working = job_id, work, repo
                # When it was stopped before its first step, it could not report itself. In the list of reports before it leaves busy().
                work.add_done_callback(lambda _, job_id=job_id: self._report(job_id, 'stuck', 'This job was stopped.'))
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    if not work.done() or asyncio.current_task().cancelling():  # AgentGate itself is stopping
                        work.cancel()
                        await asyncio.wait({work})
                        await self._finish(job_id, 'stuck', 'This job was stopped.')
                        raise
                except Exception as error:  # nothing here may end AgentGate, which approvals need
                    print(f'[AgentGate] a texted job failed ({type(error).__name__}).', file=sys.stderr)
                    self._go_on_saving()
                finally:
                    self._working = None
        finally:
            waiting, self._waiting = self._waiting, []
            for job_id, _, _ in waiting:
                self._report(job_id, 'stuck', 'AgentGate stopped before this job began. Text it again.')
            await self._save_last()

    def _find_old(self):
        """Jobs from before a stop cannot go on."""
        with self._finding:
            if self._since is None:
                return
            try:
                for job_id in self._jobs.unfinished(WORKER, self._since):
                    self._unsaved.setdefault(job_id, ('stuck', [{'text': ENDED_EARLY}], ''))
                self._since = None
            except (OSError, sqlite3.Error, ValueError):  # busy; the next round finds them
                pass

    def _report(self, job_id, outcome, text, *, link='', not_checked=''):
        if job_id not in self._reported:  # the first one counts
            self._reported.add(job_id)
            result = {'text': text.strip()[:TEXT_LIMIT] or 'No summary.', **({'pull_request': link} if link else {})}
            self._unsaved[job_id] = outcome, [result], not_checked.strip()[:TEXT_LIMIT]

    async def _finish(self, job_id, outcome, text, **more):
        self._report(job_id, outcome, text, **more)

        async def do():
            await self._save(job_id)
            self._go_on_saving()
        await to_the_end(do())  # what is saved is also logged

    def _go_on_saving(self):
        if (self._unsaved or self._since) and self._saving is None:
            self._saving = asyncio.create_task(self._save_again())

    async def _save(self, job_id):
        report = self._unsaved.get(job_id)
        if report is None:  # saved meanwhile
            return
        try:
            await asyncio.to_thread(self._jobs.finish, WORKER, job_id, *report)
        except JobError:  # already reported, or removed from the list
            self._unsaved.pop(job_id, None)
        except Exception:  # the file is busy or damaged. Whatever it is, it is tried again, and ends nothing else
            pass
        else:
            self._unsaved.pop(job_id, None)
            self._log('job:finish')
            self._finished()

    async def _save_again(self):
        """Until it works: the list would otherwise say that the job is still going, and not name its pull request."""
        wait = SAVE_AGAIN
        print('[AgentGate] the report of a texted job could not be saved yet.', file=sys.stderr)
        while self._unsaved or self._since:
            await asyncio.sleep(wait)
            if self._since:
                await to_the_end(asyncio.to_thread(self._find_old))
            for job_id in list(self._unsaved):
                await to_the_end(self._save(job_id))
            wait = min(wait * 2, SAVE_AGAIN_MOST)
        self._saving = None

    async def _save_last(self):
        if self._saving is not None:
            self._saving.cancel()
            await asyncio.wait({self._saving})
            self._saving = None
        for job_id, (_, results, _) in list(self._unsaved.items()):
            await to_the_end(self._save(job_id))
            if job_id in self._unsaved:
                print(f'[AgentGate] the report of a texted job was lost. {results[0].get("pull_request") or "It made no pull request."}', file=sys.stderr)

    async def _job(self, job_id, repo, task):
        place, self.pushed = self._folder / secrets.token_hex(8), ''
        try:
            await self._finish(job_id, **await self._carry_out(place, repo, task))
        except Problem as problem:
            await self._finish(job_id, 'stuck', str(problem) + self.pushed)
        except asyncio.CancelledError:
            await self._finish(job_id, 'stuck', 'This job was stopped.' + self.pushed)
            raise
        except Exception as error:  # the next job must still get its turn
            print(f'[AgentGate] a texted job failed ({type(error).__name__}).', file=sys.stderr)
            await self._finish(job_id, 'stuck', 'AgentGate could not carry out this job.' + self.pushed)
        finally:
            await to_the_end(asyncio.to_thread(_delete, place))

    async def _carry_out(self, place, repo, task):
        """What to report, as _finish takes it."""
        self.still_chosen(repo)
        claude, gh, git = self._programs('claude'), self._programs('gh'), self._programs('git')
        place.mkdir(parents=True, mode=0o700)
        self._folder.chmod(0o700)
        copy = _Copy(self, place, repo, git, gh)
        await self._signed_in(claude)
        base = await copy.make()
        report, trouble = await self._ask_claude(claude, copy, repo, task)
        changed = await copy.changes()
        summary = report.get('summary') or ''
        not_checked = report.get('not_checked') or ''
        title = one_line(report.get('title') or task, 70)
        if any(SECRET.search(text) for text in (title, summary, not_checked, trouble)):
            raise Problem('Its report contains what looks like a key or a token. Nothing was sent to GitHub.')
        if not changed:
            if trouble:
                raise Problem(trouble)
            return {'outcome': 'done' if report['finished'] else 'stuck', 'text': f'Nothing was changed. {summary}', 'not_checked': not_checked}
        done = report.get('finished') is True and not trouble
        self.still_chosen(repo)
        link = await copy.publish(base, title if done else f'Unfinished: {title}', summary or trouble, not_checked)
        return {'outcome': 'done' if done else 'stuck', 'text': ' '.join(filter(None, (trouble, summary))), 'link': link, 'not_checked': not_checked}

    def still_chosen(self, repo):
        if repo not in self._jobs.projects:
            raise Problem('You removed this project from the list, so this job ended.')

    def environment(self, **more) -> dict:
        """Only what is listed here, so no key in AgentGate's own environment reaches these programs."""
        return {'HOME': str(self._home), 'USER': getpass.getuser(), 'LANG': 'en_US.UTF-8',
                'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin', **more}

    async def _signed_in(self, claude):
        code, out, _ = await self.command([claude, '--version'], env=self.environment(), seconds=60)
        version = re.match(r'(\d+)\.(\d+)\.(\d+)\b', out)
        if code != 0 or version is None or tuple(map(int, version.groups())) < OLDEST:
            raise Problem(f'Jobs need Claude Code {".".join(map(str, OLDEST))} or newer on this computer. In Terminal, type: claude update. Then text the job again.')
        code, out, _ = await self.command([claude, 'auth', 'status'], env=self.environment(), seconds=60)
        try:
            status = json.loads(out)
            # Never an API key: that would be paid for separately.
            if code == 0 and status['loggedIn'] is True and status['authMethod'] == 'claude.ai':
                return
        except (ValueError, KeyError, TypeError):
            pass
        raise Problem(SIGN_IN)

    async def _ask_claude(self, claude, copy, repo, task):
        """(report, trouble). The report is empty when Claude Code did not give one."""
        node = node_folder(self._home)
        given = settings(copy.git_dir, [node] if node else [], await asyncio.to_thread(swift_folders, copy.work))
        command = [claude, '-p', '--restricted', '--tools', 'Bash,Read,Edit,Write,Glob,Grep', '--permission-mode', 'dontAsk',
                   '--permission-prompts', 'none', '--strict-mcp-config', '--settings', json.dumps(given),
                   '--model', MODEL, '--no-session-persistence', '--output-format', 'json', '--json-schema', json.dumps(REPORT)]
        if sys.platform == 'darwin':
            command = ['/usr/bin/caffeinate', '-i', *command]  # the computer stays awake for as long as this runs
        # Small side tasks of Claude Code use other models unless they are told not to.
        env = self.environment(**{f'ANTHROPIC_DEFAULT_{name}_MODEL': MODEL for name in ('HAIKU', 'OPUS', 'FABLE', 'SONNET')},
                               DISABLE_AUTOUPDATER='1', CLAUDE_CODE_DISABLE_AUTO_MEMORY='1',
                               PIP_USE_DEPRECATED='legacy-certs')  # pip cannot ask macOS about certificates from the sandbox
        if node:
            env['PATH'] = f'{node}/bin:{env["PATH"]}'
        try:
            code, out, _ = await self.command(command, env=env, cwd=copy.work, stdin=prompt(repo, task), seconds=WORK_MINUTES * 60, below=copy.work)
        except asyncio.TimeoutError:
            return {}, f'Claude Code was not finished after {WORK_MINUTES} minutes, so it was stopped.'
        try:
            answer = json.loads(out)
            used, report = set(answer.get('modelUsage') or ()), answer.get('structured_output')
        except (ValueError, AttributeError):
            return {}, 'Claude Code stopped without an answer.'
        if any('sonnet' not in name for name in used):
            raise Problem('Claude Code used another model than Sonnet, so this job ended. Nothing was sent to GitHub.')
        if code != 0 or answer.get('is_error') or not isinstance(report, dict) or type(report.get('finished')) is not bool:
            said = answer.get('result')
            said = f' It said: “{one_line(_sound(said), 200)}”' if isinstance(said, str) and said.strip() else ''
            return {}, f'Claude Code stopped before it was finished.{said}'
        return {**{key: _sound(value) for key, value in report.items() if isinstance(value, str)}, 'finished': report['finished']}, ''

    async def command(self, command, *, env, cwd=None, stdin='', seconds=COMMAND_SECONDS, below=None):
        """Run one program to its end: (exit code, output, errors). It and its group end with this call.

        ``below``: also end what left its group but still works in this folder, such as a server in the background.
        One that left both goes on, still inside the sandbox.
        """
        process = await asyncio.create_subprocess_exec(*command, env=env, cwd=cwd, stdin=asyncio.subprocess.PIPE,
                                                       stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                       start_new_session=True)
        try:
            async with asyncio.timeout(seconds):
                out, errors, _, _ = await asyncio.gather(_read(process.stdout), _read(process.stderr), _write(process.stdin, stdin), process.wait())
            if len(out) > OUTPUT_LIMIT:
                raise Problem('There was more to read than AgentGate takes, so this job ended.')
            return process.returncode, out.decode(errors='replace'), errors.decode(errors='replace')
        finally:
            await to_the_end(_end(process, below))


def _sound(text: str) -> str:
    """Without half characters and NUL, which can neither be saved nor be given to a program."""
    return text.encode(errors='replace').decode().replace('\0', '')


async def _read(stream) -> bytes:
    """At most one byte more than the limit is kept. The rest is read and dropped, so that the program can end."""
    kept = bytearray()
    while chunk := await stream.read(65536):
        kept += chunk[:OUTPUT_LIMIT + 1 - len(kept)]
    return bytes(kept)


async def _write(stream, text):
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # it ended without reading
        stream.write(text.encode())
        await stream.drain()
    stream.close()


def _delete(folder: Path) -> None:
    """Also folders that a build made read-only. These programs, unlike Python, take folders of any depth, and follow no links."""
    if not os.path.lexists(folder):
        return
    for command in (['/bin/chmod', '-R', 'u+rwX', str(folder)], ['/bin/rm', '-rf', str(folder)]):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=DELETE_SECONDS)
    if os.path.lexists(folder):
        print(f'[AgentGate] the copy of a texted job could not be deleted: {folder}', file=sys.stderr)


async def _end(process, below=None):
    """Also what it left running: a server that a test started must not outlive the job."""
    left = await asyncio.to_thread(_descendants, process.pid) if below is not None and process.returncode is None else set()
    for sent in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sent)
        with contextlib.suppress(asyncio.TimeoutError):
            async with asyncio.timeout(STOP_SECONDS):
                await process.wait()
    if below is not None:
        for pid in left | await asyncio.to_thread(_working_in, below):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


def _listed(*command) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, errors='replace', timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ''


def _descendants(pid: int) -> set[int]:
    children = {}
    for line in _listed('/bin/ps', '-axo', 'pid=,ppid=').splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    found, look = set(), [pid]
    while look:
        for child in children.get(look.pop(), ()):
            if child not in found:
                found.add(child)
                look.append(child)
    return found


def _working_in(folder: Path) -> set[int]:
    """The owner's programs whose current folder is this one or below it."""
    top, found = os.path.realpath(folder), set()
    if sys.platform == 'darwin':
        pid = 0
        for line in _listed('/usr/sbin/lsof', '-w', '-a', '-u', str(os.getuid()), '-d', 'cwd', '-Fpn').splitlines():
            if line.startswith('p'):
                pid = int(line[1:])
            elif line.startswith('n') and (line[1:] == top or line[1:].startswith(top + '/')):
                found.add(pid)
    else:
        for entry in Path('/proc').glob('[0-9]*'):
            with contextlib.suppress(OSError):
                place = os.readlink(entry / 'cwd')
                if place == top or place.startswith(top + '/'):
                    found.add(int(entry.name))
    return found - {os.getpid()}


class _Copy:
    """A fresh copy of one project. Claude Code may change its files, but not the git data, which AgentGate uses later."""

    def __init__(self, builder, place, repo, git, gh):
        self._builder, self._place, self._repo, self._git, self._gh = builder, place, repo, git, gh
        self.work, self.git_dir = place / 'work', place / 'git'
        self._address, self._owner = f'{builder.github}/{repo}.git', ()

    async def _run_git(self, *arguments, stdin='', seconds=COMMAND_SECONDS, here=True):
        """Nothing in the project can make git run a program: its settings and hooks are ours.

        The owner's own git settings are left out too. They can hold filters, which a file in the project could choose,
        and other addresses for github.com.
        """
        # The owner's own GitHub sign-in on this computer, through gh, which git asks for it. AgentGate never sees it.
        helper = f"!{shlex.quote(self._gh)} auth git-credential"
        own = ('core.hooksPath=/dev/null', 'core.fsmonitor=false', 'commit.gpgSign=false', 'diff.ignoreSubmodules=dirty',
               'credential.helper=', 'credential.https://github.com.helper=', f'credential.https://github.com.helper={helper}')
        # A project that moved has another name, which the owner did not choose. GitHub would send git on to it.
        own += ('http.followRedirects=false', 'core.attributesFile=/dev/null', 'core.excludesFile=/dev/null', *self._owner)
        command = [self._git, *(part for item in own for part in ('-c', item))]
        if here:
            command += [f'--git-dir={self.git_dir}', f'--work-tree={self.work}']
        return await self._builder.command([*command, *arguments], stdin=stdin, seconds=seconds, cwd=self.work if here else self._place,
                                           env=self._builder.environment(GIT_TERMINAL_PROMPT='0', GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_SYSTEM='/dev/null',
                                                                          GIT_CONFIG_NOSYSTEM='1', GIT_ATTR_NOSYSTEM='1'))

    async def _output(self, *arguments, **more):
        code, out, _ = await self._run_git(*arguments, **more)
        if code != 0:
            raise Problem('AgentGate could not prepare the changes.')
        return out

    async def make(self) -> str:
        """Returns the branch that the project's pull requests go into."""
        await self._find_owner()
        try:
            code, _, _ = await self._run_git('clone', '--quiet', '--no-tags', f'--separate-git-dir={self.git_dir}',
                                             self._address, str(self.work), here=False, seconds=CLONE_SECONDS)
        except asyncio.TimeoutError:
            code = 1
        if code != 0:
            raise Problem(f'AgentGate could not copy {self._repo} from GitHub. Check its name in AgentGate → Jobs (one that was moved or renamed must be added again under its new name), and that gh is signed in on this computer.')
        base = (await self._output('symbolic-ref', '--short', 'refs/remotes/origin/HEAD')).removesuffix('\n').removeprefix('origin/')
        if not BRANCH.fullmatch(base):
            raise Problem('AgentGate could not tell which branch the pull request should go into.')
        return base

    async def _find_owner(self):
        """The name for the commit is the only thing taken from the owner's git settings."""
        for key in ('user.name', 'user.email'):
            code, out, _ = await self._builder.command([self._git, 'config', '--global', '--get', key], cwd=self._place,
                                                       env=self._builder.environment())
            if code != 0 or not out.strip():
                raise Problem('Git on this computer does not know your name yet. In Terminal, set it with: git config --global user.name and git config --global user.email.')
            self._owner += (f'{key}={out.strip()}',)

    async def changes(self) -> bool:
        """Take up every changed file, and refuse what an unattended job must not send."""
        await self._output('add', '--all')
        listed = (await self._output('diff', '--cached', '--raw', '-z', '--no-abbrev', '--no-renames', 'HEAD')).split('\0')
        files = list(zip(listed[0::2], listed[1::2]))
        if not files:
            return False
        if len(files) > MAX_FILES:
            raise Problem(f'It changed {len(files)} files, which is too many for one pull request. Nothing was sent to GitHub.')
        if any('160000' in modes[:14] for modes, _ in files):
            raise Problem('It added another repository inside the project. Nothing was sent to GitHub.')
        if any(f'{path}/'.casefold().startswith(PROTECTED) for _, path in files):
            raise Problem('It changed what runs on GitHub (.github), which a texted job may not do. Nothing was sent to GitHub.')
        # As git keeps them, which is what is sent. In the folder they can be smaller.
        kept = ''.join(modes.split()[3] + '\n' for modes, _ in files if not modes.endswith('D'))
        sizes = (await self._output('cat-file', '--batch-check=%(objectsize)', stdin=kept)).split()
        if sum(map(int, sizes)) > OUTPUT_LIMIT // 2:
            raise Problem('Its files are too big for one pull request. Nothing was sent to GitHub.')
        difference = await self._output('diff', '--cached', '--text', '--irreversible-delete', '--no-ext-diff', '--no-textconv', '--no-color', 'HEAD')
        # The name of an empty file is in no line of the difference.
        if ADDED_SECRET.search(difference) or any(SECRET.search(path) for modes, path in files if not modes.endswith('D')):
            raise Problem('Its changes contain what looks like a key or a token. Nothing was sent to GitHub.')
        return True

    async def publish(self, base, title, summary, not_checked) -> str:
        """One new branch and one pull request. Returns its link."""
        await self._output('commit', '--quiet', '--no-verify', '--file=-', stdin=f'{title}\n\nWritten by Claude Code for a job texted to AgentGate.\n')
        self._builder.still_chosen(self._repo)
        branch = f'agentgate/{re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:40].strip("-") or "job"}-{secrets.token_hex(3)}'
        self._builder.pushed = f' The branch {branch} may be on GitHub.'
        try:
            # The lease says that the branch must not exist yet, so nothing there can be overwritten.
            code, _, _ = await self._run_git('push', '--quiet', '--no-verify', f'--force-with-lease=refs/heads/{branch}:',
                                             self._address, f'HEAD:refs/heads/{branch}')
        except asyncio.TimeoutError:
            raise Problem('GitHub did not answer in time.') from None
        if code != 0:
            raise Problem('GitHub did not take the changes.')
        self._builder.pushed = f' The branch {branch} is on GitHub, and there may be a pull request for it.'
        self._builder.still_chosen(self._repo)
        body = [summary, *(['**Not checked:** ' + not_checked] if not_checked else []),
                'Written by Claude Code (Sonnet) for a job texted to AgentGate. Nobody has read it yet.']
        try:
            code, out, _ = await self._builder.command(
                [self._gh, 'pr', 'create', '--repo', self._repo, '--base', base, '--head', branch, '--title', _quiet(title), '--body-file', '-'],
                cwd=self._place, stdin=_quiet('\n\n'.join(body)), env=self._builder.environment(GH_PROMPT_DISABLED='1', GH_NO_UPDATE_NOTIFIER='1'))
        except asyncio.TimeoutError:
            raise Problem('GitHub did not answer in time.') from None
        link = (out.split() or [''])[-1]
        found = PULL.fullmatch(link)
        if code != 0 or not found or f'{found[1]}/{found[2]}'.casefold() != self._repo.casefold():
            raise Problem('The pull request could not be made.')
        return link


def _quiet(text: str) -> str:
    """GitHub tells everyone whose @name is in a pull request. A mark that cannot be seen keeps them out of it."""
    return re.sub(r'@(?=[A-Za-z0-9])', '@\u200b', text)
