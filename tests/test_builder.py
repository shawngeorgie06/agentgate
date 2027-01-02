import asyncio
import contextlib
import datetime as dt
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from broker import builder as module
from broker.agent_registry import AgentRegistry, AgentRegistryError
from broker.builder import MODEL, WORKER, Builder, names, node_folder, settings, swift_folders
from broker.jobs import JobError, Jobs
from broker.operator_api import OperatorApi, Refused

REPO = 'owner/Room-Finder'
SIGNED_IN = {'loggedIn': True, 'authMethod': 'claude.ai'}
REPORT = {'finished': True, 'title': 'Fix the search', 'summary': 'The search works. Thanks @octocat.', 'not_checked': 'Phones'}

# Stands in for Claude Code: notes how it was called, does what the test wrote down, and answers.
CLAUDE = '''#!{python}
import json, os, pathlib, subprocess, sys, time
home = pathlib.Path(os.environ['HOME'])
if sys.argv[1:] == ['--version']:
    print((home / 'version').read_text()); sys.exit()
if sys.argv[1:3] == ['auth', 'status']:
    print((home / 'status.json').read_text()); sys.exit()
(home / 'call.json').write_text(json.dumps({{'argv': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd(), 'prompt': sys.stdin.read(), 'pid': os.getpid()}}))
exec((home / 'work.py').read_text())
print((home / 'answer.json').read_text())
'''
GH = '''#!{python}
import json, os, pathlib, sys
home = pathlib.Path(os.environ['HOME'])
(home / 'gh.json').write_text(json.dumps({{'argv': sys.argv[1:], 'body': sys.stdin.read()}}))
print((home / 'link').read_text()); sys.exit(int((home / 'gh-exit').read_text()))
'''


def git(*arguments, cwd):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *arguments], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


@contextlib.contextmanager
def moved_to(folder, elsewhere):
    """A GitHub where owner/… has moved: it sends git on to another owner, as GitHub does. Yields what was asked of that one."""
    asked = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *arguments):
            super().__init__(*arguments, directory=str(folder))

        def do_GET(self):
            if self.path.startswith('/owner/'):
                self.send_response(301)
                self.send_header('Location', self.path.replace('/owner/', f'/{elsewhere}/', 1))
                self.end_headers()
            else:
                asked.append(self.path)
                super().do_GET()

        def log_message(self, *_):
            pass
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', asked
        finally:
            server.shutdown()


@pytest.fixture
def place(tmp_path):
    """A computer with a GitHub of its own: git finds github.com in a folder."""
    home, github = tmp_path / 'home', tmp_path / 'github' / 'owner'
    home.mkdir(), github.mkdir(parents=True)
    source = tmp_path / 'source'
    source.mkdir()
    git('init', '-q', '-b', 'trunk', cwd=source)
    (source / 'app.txt').write_text('one\n')
    (source / '.github').mkdir()
    (source / '.github' / 'ci.yml').write_text('on: push\n')
    git('add', '-A', cwd=source), git('commit', '-qm', 'first', cwd=source)
    git('clone', '-q', '--bare', str(source), str(github / 'Room-Finder.git'), cwd=tmp_path)
    (home / '.gitconfig').write_text('[user]\n name = Owner\n email = owner@example.invalid\n')
    for name, text in (('claude', CLAUDE), ('gh', GH)):
        (home / name).write_text(text.format(python=sys.executable))
        (home / name).chmod(0o700)
    place = SimpleNamespace(home=home, remote=github / 'Room-Finder.git', jobs=Jobs(AgentRegistry(tmp_path / 'agents.sqlite3')), audit=[])
    place.jobs.add_project(REPO)
    place.write = lambda name, value: (home / name).write_text(value if isinstance(value, str) else json.dumps(value))
    place.read = lambda name: json.loads((home / name).read_text())
    place.answer = lambda report=REPORT, **more: place.write('answer.json', {'is_error': False, 'modelUsage': {MODEL: {}}, 'structured_output': report, **more})
    place.write('status.json', SIGNED_IN), place.write('version', '2.1.354 (Claude Code)'), place.answer()
    place.write('work.py', "pathlib.Path('app.txt').write_text('two\\n')")
    place.write('link', f'https://github.com/{REPO}/pull/7'), place.write('gh-exit', '0')
    place.branches = lambda: git('branch', '--format=%(refname:short)', cwd=place.remote).split()
    place.builder = Builder(place.jobs, audit=SimpleNamespace(log_applied=lambda **entry: place.audit.append(entry['credential_requested'])),
                            home=home, github=f'file://{tmp_path}/github', programs=lambda name: '/usr/bin/git' if name == 'git' else str(home / name))
    return place


async def until(condition, seconds=20):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.02)


async def carry_out(place, task='fix the search'):
    running = asyncio.create_task(place.builder.run())
    try:
        await place.builder.start(REPO, task)
        await until(lambda: place.jobs.all()[0]['status'] != 'working')
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    return place.jobs.all()[0]


async def test_a_job_ends_as_one_pull_request_from_a_new_branch(place):
    before = git('rev-parse', 'trunk', cwd=place.remote)
    job = await carry_out(place)
    assert (job['agent'], job['title'], job['status'], job['not_checked']) == (WORKER, 'Room-Finder: fix the search', 'done', 'Phones')
    assert job['results'] == [{'text': REPORT['summary'], 'pull_request': f'https://github.com/{REPO}/pull/7'}]
    branch, = [name for name in place.branches() if name != 'trunk']
    assert branch.startswith('agentgate/fix-the-search-')
    assert git('show', f'{branch}:app.txt', cwd=place.remote) == 'two'
    assert git('log', '-1', '--format=%an %s', branch, cwd=place.remote) == 'Owner Fix the search'
    assert git('rev-parse', 'trunk', cwd=place.remote) == before == git('rev-parse', f'{branch}~1', cwd=place.remote)
    call = place.read('gh.json')
    assert call['argv'][:8] == ['pr', 'create', '--repo', REPO, '--base', 'trunk', '--head', branch]
    assert '@octocat' not in call['body'] and 'Phones' in call['body']
    assert place.audit == ['job:start', 'job:finish']
    assert list(place.builder._folder.iterdir()) == []


async def test_claude_code_gets_the_subscription_sonnet_and_no_way_out(place, monkeypatch):
    for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'AGENTGATE_MASTER_PASSWORD', 'GITHUB_TOKEN'):
        monkeypatch.setenv(name, 'secret')
    await carry_out(place)
    call = place.read('call.json')
    assert 'secret' not in json.dumps(call)
    assert {value for name, value in call['env'].items() if name.endswith('_MODEL')} == {MODEL}
    argv = call['argv']
    assert argv[argv.index('--model') + 1] == MODEL and '--restricted' in argv and '--bare' not in argv
    assert argv[argv.index('--tools') + 1] == 'Bash,Read,Edit,Write,Glob,Grep'  # no web, and no helper agents
    given = json.loads(argv[argv.index('--settings') + 1])
    assert given['sandbox'].items() >= {'enabled': True, 'failIfUnavailable': True, 'allowUnsandboxedCommands': False, 'allowAppleEvents': False}.items()
    assert given['sandbox']['network']['strictAllowlist'] and not any('github' in name for name in given['sandbox']['network']['allowedDomains'])
    assert given['permissions']['blockReadsOutsideWorkingDirectories'] and given['disableAllHooks']
    assert 'fix the search' in call['prompt'] and 'fix the search' not in ' '.join(argv)


@pytest.mark.parametrize('work, words', [
    ("pathlib.Path('.github/ci.yml').write_text('on: [push]')", '.github'),
    ("pathlib.Path('.GitHub').mkdir(exist_ok=True); pathlib.Path('.GitHub/new.yml').write_text('x')", '.github'),
    ("pathlib.Path('.github/ci.yml').unlink()", '.github'),
    ("pathlib.Path('key.txt').write_text('ghp_' + 'a' * 36)", 'key or a token'),
    ("pathlib.Path('.circleci').write_text('x')", '.github'),
    ("[pathlib.Path(f'{n}.txt').write_text('x') for n in range(301)]", '301 files'),
    ("pathlib.Path('big').write_bytes(b'x' * 3_000_000)", 'too big'),
    ("subprocess.run('git init -q in && cd in && git -c user.name=t -c user.email=t@e.invalid commit -q --allow-empty -m x', shell=True, check=True)", 'another repository'),
])
async def test_what_a_texted_job_may_not_send_stays_here(place, work, words):
    place.write('work.py', work)
    job = await carry_out(place)
    assert job['status'] == 'stuck' and words in job['results'][0]['text'] and 'Nothing was sent' in job['results'][0]['text']
    assert place.branches() == ['trunk'] and not (place.home / 'gh.json').exists()


async def test_nothing_the_work_leaves_behind_runs_outside_the_sandbox(place):
    place.write('work.py', '''
mark = f'#!/bin/sh\\ntouch {home}/ran\\n'
for name in ('hook', 'post-commit', 'pre-push', 'pre-commit'):
    pathlib.Path(name).write_text(mark); pathlib.Path(name).chmod(0o700)
pathlib.Path('.git').unlink()
subprocess.run(['git', 'init', '-q', '.'], check=True)
for name, value in (('core.hooksPath', os.getcwd()), ('core.fsmonitor', f'{os.getcwd()}/hook'), ('filter.x.clean', f'{os.getcwd()}/hook'), ('diff.external', f'{os.getcwd()}/hook')):
    subprocess.run(['git', 'config', name, value], check=True)
pathlib.Path('.gitattributes').write_text('* filter=x diff=x\\n')
''')
    job = await carry_out(place)
    assert job['status'] == 'done' and not (place.home / 'ran').exists()


@pytest.mark.parametrize('status', ['', '{}', {'loggedIn': False}, {'loggedIn': True, 'authMethod': 'api_key'}])
async def test_without_the_subscription_nothing_is_started(place, status):
    place.write('status.json', status)
    job = await carry_out(place)
    assert job['status'] == 'stuck' and '/login' in job['results'][0]['text'] and not (place.home / 'call.json').exists()


async def test_work_that_was_not_finished_is_kept_and_called_that(place):
    place.answer(is_error=True, result='You have reached your usage limit')
    job = await carry_out(place)
    assert job['status'] == 'stuck' and 'usage limit' in job['results'][0]['text'] and job['results'][0]['pull_request']
    assert 'Unfinished: fix the search' in place.read('gh.json')['argv']


async def test_another_model_ends_the_job_as_unfinished(place):
    place.answer(modelUsage={MODEL: {}, 'claude-opus-5-6': {}})
    job = await carry_out(place)
    assert job['status'] == 'stuck' and 'another model' in job['results'][0]['text'] and place.branches() == ['trunk']


async def test_no_change_makes_no_pull_request(place):
    place.write('work.py', '')
    job = await carry_out(place)
    assert job['status'] == 'done' and job['results'][0]['text'].startswith('Nothing was changed.') and place.branches() == ['trunk']


async def test_a_pull_request_that_could_not_be_made_names_the_branch(place):
    place.write('gh-exit', '1')
    job = await carry_out(place)
    branch, = [name for name in place.branches() if name != 'trunk']
    assert job['status'] == 'stuck' and branch in job['results'][0]['text']


async def test_a_link_to_another_project_is_not_taken(place):
    place.write('link', 'https://github.com/other/project/pull/7')
    assert 'could not be made' in (await carry_out(place))['results'][0]['text']


async def test_a_project_that_cannot_be_copied_says_so(place):
    place.jobs.add_project('owner/gone')
    running = asyncio.create_task(place.builder.run())
    await place.builder.start('owner/gone', 'x')
    await until(lambda: place.jobs.all()[0]['status'] == 'stuck')
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert 'could not copy owner/gone' in place.jobs.all()[0]['results'][0]['text']


def alive(pid):
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')


async def test_the_owners_filters_and_addresses_are_not_used(place):
    with (place.home / '.gitconfig').open('a') as file:
        file.write(f'[filter "lfs"]\n clean = touch {place.home}/ran\n smudge = touch {place.home}/ran\n required = true\n'
                   f'[url "file:///nowhere/"]\n insteadOf = file://\n pushInsteadOf = file://\n[core]\n hooksPath = {place.home}\n')
    place.write('work.py', "pathlib.Path('.gitattributes').write_text('* filter=lfs\\n'); pathlib.Path('app.txt').write_text('two')")
    assert (await carry_out(place))['status'] == 'done' and not (place.home / 'ran').exists()


@pytest.mark.parametrize('field', ['title', 'summary', 'not_checked'])
async def test_a_key_in_the_report_is_not_sent(place, field):
    place.answer({**REPORT, field: 'I saw ghp_' + 'a' * 36})
    job = await carry_out(place)
    assert job['status'] == 'stuck' and 'key or a token' in job['results'][0]['text'] and place.branches() == ['trunk']


async def test_a_report_is_saved_once_the_file_is_free(place, monkeypatch):
    monkeypatch.setattr(module, 'SAVE_AGAIN', 0.05)
    finish, tries = place.jobs.finish, []

    def busy(*arguments):
        tries.append(arguments)
        if len(tries) < 3:
            raise sqlite3.OperationalError('database is locked')
        return finish(*arguments)
    monkeypatch.setattr(place.jobs, 'finish', busy)
    job = await carry_out(place)
    assert len(tries) == 3 and job['status'] == 'done' and job['results'][0]['pull_request']


async def test_a_report_still_waiting_when_agentgate_stops_is_tried_once_more(place, monkeypatch, capsys):
    monkeypatch.setattr(place.jobs, 'finish', lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError('locked')))
    running = asyncio.create_task(place.builder.run())
    await place.builder.start(REPO, 'x')
    await until(lambda: place.builder._unsaved and not place.builder.busy())
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert f'{REPO}/pull/7' in capsys.readouterr().err


async def test_a_removed_project_gets_nothing(place):
    await place.builder.start(REPO, 'x')
    place.jobs.remove_project(REPO)
    running = asyncio.create_task(place.builder.run())
    await until(lambda: place.jobs.all()[0]['status'] == 'stuck')
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert 'You removed' in place.jobs.all()[0]['results'][0]['text'] and not (place.home / 'call.json').exists()


async def test_a_project_removed_during_the_work_gets_nothing(place):
    place.write('work.py', "pathlib.Path('app.txt').write_text('two'); (home / 'at-work').write_text(''); time.sleep(1)")
    running = asyncio.create_task(place.builder.run())
    await place.builder.start(REPO, 'x')
    await until((place.home / 'at-work').exists)
    place.jobs.remove_project(REPO)
    await until(lambda: place.jobs.all()[0]['status'] == 'stuck')
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert place.branches() == ['trunk']


@pytest.mark.parametrize('then', ['', 'time.sleep(60)'])
async def test_a_server_in_a_session_of_its_own_ends_with_the_job(place, then, monkeypatch):
    monkeypatch.setattr(module, 'WORK_MINUTES', 2 / 60)
    place.write('work.py', "child = subprocess.Popen(['sleep', '60'], start_new_session=True, stdin=-3, stdout=-3, stderr=-3); (home / 'child').write_text(str(child.pid)); " + then)
    await carry_out(place)
    await until(lambda: not alive(int((place.home / 'child').read_text())), 3)


async def test_a_key_in_an_error_is_not_sent(place):
    place.answer(None, is_error=True, result='failed with ghp_' + 'a' * 36)
    job = await carry_out(place)
    assert 'key or a token' in job['results'][0]['text'] and place.branches() == ['trunk']


@pytest.mark.parametrize('before', ['', 'backup_', 'my-'])
@pytest.mark.parametrize('key', ['ghp_' + 'a' * 36, 'github_pat_' + 'a' * 30, 'sk-' + 'a' * 30, 'AKIA' + 'A' * 16,
                                 'npm_' + 'a' * 36, 'pypi-' + 'a' * 60, 'glpat-' + 'a' * 20, 'hf_' + 'a' * 34, 'sk_live_' + 'a' * 24])
def test_a_key_is_found_after_other_words(before, key):
    assert module.SECRET.search(before + key) and module.ADDED_SECRET.search(f'+x = {before}{key}')
    assert not module.SECRET.search('task-with-a-long-descriptive-name')


def test_two_agentgates_in_different_folders_never_share_one_for_copies(tmp_path, monkeypatch):
    folders = []
    for name in ('one', 'two'):
        (tmp_path / name).mkdir()
        monkeypatch.chdir(tmp_path / name)
        folders.append(Builder(Jobs(AgentRegistry('data/agents.sqlite3')), home=tmp_path)._folder)
    assert folders[0] != folders[1]


async def test_another_agentgate_leaves_the_copy_alone(place, tmp_path):
    place.write('work.py', "pathlib.Path('app.txt').write_text('two'); (home / 'at-work').write_text(''); time.sleep(1)")
    (tmp_path / 'other').mkdir()
    other = Builder(Jobs(AgentRegistry(tmp_path / 'other' / 'agents.sqlite3')), home=place.home)
    running = asyncio.create_task(place.builder.run())
    await place.builder.start(REPO, 'x')
    await until((place.home / 'at-work').exists)
    second = asyncio.create_task(other.run())
    await until(lambda: place.jobs.all()[0]['status'] != 'working')
    for task in (running, second):
        task.cancel()
    await asyncio.gather(running, second, return_exceptions=True)
    assert place.jobs.all()[0]['status'] == 'done'


async def test_a_key_in_the_name_of_an_empty_file_is_not_sent(place):
    place.write('work.py', "pathlib.Path('backup_ghp_' + 'a' * 36).write_text('')")
    job = await carry_out(place)
    assert 'key or a token' in job['results'][0]['text'] and place.branches() == ['trunk']


async def test_a_key_in_the_report_is_not_kept_when_nothing_was_changed(place):
    place.write('work.py', '')
    place.answer({**REPORT, 'summary': 'Found ghp_' + 'a' * 36})
    job = await carry_out(place)
    assert 'key or a token' in job['results'][0]['text'] and 'ghp_' not in json.dumps(job)


@pytest.mark.parametrize('version', ['2.1.353 (Claude Code)', '1.9.999', 'hello', ''])
async def test_an_old_claude_code_is_not_started(place, version):
    place.write('version', version)
    job = await carry_out(place)
    assert '2.1.354 or newer' in job['results'][0]['text'] and not (place.home / 'call.json').exists()


@pytest.mark.parametrize('name', ['release+next', '开发', 'a/b.c', 'release\u00a0candidate\u00a0', 'n' * 220])
async def test_the_main_branch_can_have_any_name(place, name):
    git('branch', '-m', 'trunk', name, cwd=place.remote)
    job = await carry_out(place)
    assert job['status'] == 'done' and place.read('gh.json')['argv'][4:6] == ['--base', name]


async def test_what_counts_is_the_size_that_is_sent(place, monkeypatch):
    monkeypatch.setattr(module, 'OUTPUT_LIMIT', 20_000)
    place.write('work.py', "pathlib.Path('.gitattributes').write_text('*.txt working-tree-encoding=UTF-16BE\\n'); pathlib.Path('app.txt').write_bytes(('漢' * 4000).encode('utf-16-be'))")
    job = await carry_out(place)  # 8,000 bytes here, 12,000 for git
    assert 'too big' in job['results'][0]['text'] and place.branches() == ['trunk']


@pytest.mark.parametrize('work', ['', "pathlib.Path('app.txt').write_text('two')"])
async def test_half_a_character_in_the_report_does_no_harm(place, work):
    place.write('work.py', work)
    place.answer({**REPORT, 'title': 'Fix \ud800 it\0', 'summary': 'Half \ud800', 'not_checked': '\udfff'})
    job = await carry_out(place)
    assert job['status'] == 'done' and job['not_checked'] == '?' and bool(job['results'][0].get('pull_request')) is bool(work)


async def test_a_project_removed_while_the_commit_is_made_gets_nothing(place, monkeypatch):
    output = module._Copy._output

    async def remove(self, *arguments, **more):
        if arguments[0] == 'commit':
            place.jobs.remove_project(REPO)
        return await output(self, *arguments, **more)
    monkeypatch.setattr(module._Copy, '_output', remove)
    job = await carry_out(place)
    assert 'You removed' in job['results'][0]['text'] and place.branches() == ['trunk']


async def test_a_deleted_big_file_is_fine_and_endless_output_is_not(place, monkeypatch):
    monkeypatch.setattr(module, 'OUTPUT_LIMIT', 20_000)
    git('clone', '-q', str(place.remote), str(place.home / 'seed'), cwd=place.home)
    (place.home / 'seed' / 'big').write_text('x\\n' * 30_000)
    git('add', '-A', cwd=place.home / 'seed'), git('commit', '-qm', 'big', cwd=place.home / 'seed'), git('push', '-q', cwd=place.home / 'seed')
    place.write('work.py', "pathlib.Path('big').unlink()")
    assert (await carry_out(place))['status'] == 'done'
    place.write('work.py', "print('x' * 30_000)")
    await carry_out(place)
    assert any('more to read' in job['results'][0]['text'] for job in place.jobs.all())


async def test_a_read_only_folder_in_the_copy_is_deleted_too(place):
    place.write('work.py', "pathlib.Path('a/b').mkdir(parents=True); pathlib.Path('a/b/c').write_text('x'); pathlib.Path('a/b').chmod(0o500); pathlib.Path('a').chmod(0o500)")
    assert (await carry_out(place))['status'] == 'done'
    assert list(place.builder._folder.iterdir()) == []


def test_a_very_deep_folder_is_deleted_too(tmp_path):
    here = os.open(tmp_path, os.O_RDONLY)
    for name in ['copy', *['d'] * 3000]:
        os.mkdir(name, dir_fd=here)
        inner = os.open(name, os.O_RDONLY, dir_fd=here)
        os.close(here)
        here = inner
    os.close(here)
    (tmp_path / 'kept').mkdir(), (tmp_path / 'kept').chmod(0o500)
    (tmp_path / 'copy' / 'link').symlink_to(tmp_path / 'kept')
    module._delete(tmp_path / 'copy')
    assert not (tmp_path / 'copy').exists() and (tmp_path / 'kept').stat().st_mode & 0o777 == 0o500


async def test_stop_ends_the_work_before_it_saves_anything(place, monkeypatch):
    place.write('work.py', "(home / 'at-work').write_text(''); time.sleep(60)")
    running = asyncio.create_task(place.builder.run())
    await place.builder.start(REPO, 'first')
    await place.builder.start(REPO, 'second')
    await until((place.home / 'at-work').exists)
    work, free, finish = place.builder._working[1], threading.Event(), place.jobs.finish

    def slow(*arguments):
        free.wait(10)
        return finish(*arguments)
    monkeypatch.setattr(place.jobs, 'finish', slow)
    stopping = asyncio.create_task(place.builder.stop())
    try:
        await until(work.cancelling, 3)  # while no report can be saved
    finally:
        free.set()
        assert await stopping == 2
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert {job['status'] for job in place.jobs.all()} == {'stuck'} and place.branches() == ['trunk']


@pytest.mark.parametrize('how', ['stop', 'removed', 'one'])
async def test_a_job_that_is_being_saved_can_be_stopped(place, how, monkeypatch):
    saved, go_on, start = threading.Event(), threading.Event(), place.jobs.start

    def slow(*arguments):
        job = start(*arguments)
        saved.set(), go_on.wait(5)
        return job
    monkeypatch.setattr(place.jobs, 'start', slow)
    starting = asyncio.create_task(place.builder.start(REPO, 'fix it'))
    assert await asyncio.to_thread(saved.wait, 5)
    if how == 'one':  # the app can know its number already
        stopping = asyncio.create_task(place.builder.stop(place.jobs.unfinished(WORKER)[0]))
        await asyncio.sleep(0.05)
        go_on.set()
        await starting
        assert await stopping == 1 and place.builder.busy() == [] and place.jobs.all()[0]['status'] == 'stuck'
        return
    assert await (place.builder.stop() if how == 'stop' else place.builder.removed(REPO)) == 1
    go_on.set()
    with pytest.raises(JobError, match='You'):
        await starting
    assert place.builder.busy() == [] and place.jobs.all()[0]['status'] == 'stuck' and not place.builder.starting()


async def test_a_job_that_is_stopped_before_its_first_step_is_reported(place, monkeypatch):
    job, stopping = place.builder._job, []

    def stopped_first(*arguments):
        stopping.append(asyncio.create_task(place.builder._stop(lambda *_: True, 'x')))  # its turn comes before the job's
        return job(*arguments)
    monkeypatch.setattr(place.builder, '_job', stopped_first)
    running = asyncio.create_task(place.builder.run())
    await place.builder.start(REPO, 'fix it')
    await until(lambda: stopping and stopping[0].done(), 5)
    assert stopping[0].result() == 1 and place.jobs.all()[0]['status'] == 'stuck' and place.builder.busy() == []
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert not (place.home / 'call.json').exists()


async def test_a_job_stopped_before_its_first_step_cannot_be_removed_before_its_report_is_saved(place, monkeypatch):
    job, finish, stopping, saving, free = place.builder._job, place.jobs.finish, [], threading.Event(), threading.Event()

    def stopped_first(*arguments):
        stopping.append(asyncio.create_task(place.builder._stop(lambda *_: True, 'x')))
        return job(*arguments)

    def slow(*arguments):
        saving.set(), free.wait(5)
        return finish(*arguments)
    monkeypatch.setattr(place.builder, '_job', stopped_first), monkeypatch.setattr(place.jobs, 'finish', slow)
    await place.builder.start(REPO, 'first')
    await place.builder.start(REPO, 'second')
    first, api = place.builder.busy()[0], OperatorApi.__new__(OperatorApi)
    api.broker = SimpleNamespace(jobs=place.jobs, builder=place.builder)
    running = asyncio.create_task(place.builder.run())
    assert await asyncio.to_thread(saving.wait, 5)
    await until(lambda: not place.builder.busy(), 5)
    with pytest.raises(Refused, match='being saved'):
        await api.remove_job({'job_id': first})
    free.set()
    assert await stopping[0] == 2 and {item['status'] for item in place.jobs.all()} == {'stuck'} and place.builder.unsaved() == []
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)


async def test_a_stop_is_for_the_jobs_from_before_it(place):
    early, sent, late = (dt.datetime(2027, 1, 1, 12, minute, tzinfo=dt.timezone.utc) for minute in range(3))
    await place.builder.start(REPO, 'early', early)
    await place.builder.start(REPO, 'late', late)
    assert await place.builder.stop(sent=sent) == 1 and len(place.builder.busy()) == 1
    assert {job['title'][-5:]: job['status'] for job in place.jobs.all()} == {'early': 'stuck', ' late': 'working'}
    assert await place.builder.stop(sent=late + dt.timedelta(seconds=1)) == 1


async def test_a_project_that_moved_is_not_followed(place, tmp_path):
    git('update-server-info', cwd=place.remote)
    place.remote.parent.rename(tmp_path / 'github' / 'team')
    with moved_to(tmp_path / 'github', 'team') as (place.builder.github, asked):
        job = await carry_out(place)
    assert 'under its new name' in job['results'][0]['text'] and asked == [] and not (place.home / 'call.json').exists()


async def test_a_late_stop_leaves_a_newer_job_alone_while_its_report_is_saved(place, monkeypatch):
    sent, go = (dt.datetime(2027, 1, 1, 12, minute, tzinfo=dt.timezone.utc) for minute in (1, 2))
    saving, free, finish = threading.Event(), threading.Event(), place.jobs.finish

    def slow(*arguments):
        saving.set()
        free.wait(5)
        return finish(*arguments)
    monkeypatch.setattr(place.jobs, 'finish', slow)
    running = asyncio.create_task(place.builder.run())
    try:
        await place.builder.start(REPO, 'newer', go)
        assert await asyncio.to_thread(saving.wait, 20)
        assert await place.builder.stop(sent=sent) == 0
        assert await place.builder.stop() == 0 and not place.builder.going()  # its pull request is there already
    finally:
        free.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_any_trouble_with_saving_is_tried_again(place, monkeypatch):
    monkeypatch.setattr(module, 'SAVE_AGAIN', 0.05)
    finish, tries = place.jobs.finish, []

    def odd(*arguments):
        tries.append(arguments)
        if len(tries) < 3:
            raise RuntimeError('odd')
        return finish(*arguments)
    monkeypatch.setattr(place.jobs, 'finish', odd)
    await place.builder.start(REPO, 'x')
    assert await place.builder.stop() == 1
    await until(lambda: place.jobs.all()[0]['status'] == 'stuck', 5)


async def test_a_folder_that_cannot_be_reached_does_not_end_the_work(place, capsys):
    place.builder._folder.parent.mkdir(parents=True, exist_ok=True)
    place.builder._folder.mkdir()
    place.builder._folder.parent.chmod(0)
    try:
        job = await carry_out(place)
    finally:
        place.builder._folder.parent.chmod(0o700)
    assert job['status'] == 'stuck'


async def test_a_job_cannot_be_removed_before_its_report_is_saved(place, monkeypatch):
    first, second = [(await place.builder.start(REPO, task), place.builder.busy()[-1])[1] for task in ('first', 'second')]
    saving, free, finish = threading.Event(), threading.Event(), place.jobs.finish

    def slow(*arguments):
        saving.set(), free.wait(5)
        return finish(*arguments)
    monkeypatch.setattr(place.jobs, 'finish', slow)
    api = OperatorApi.__new__(OperatorApi)
    api.broker = SimpleNamespace(jobs=place.jobs, builder=place.builder)
    stopping = asyncio.create_task(place.builder.stop())
    assert await asyncio.to_thread(saving.wait, 5)
    for job_id in (first, second):
        with pytest.raises(Refused, match='being saved'):
            await api.remove_job({'job_id': job_id})
    free.set()
    assert await stopping == 2 and place.builder.unsaved() == [] and {job['status'] for job in place.jobs.all()} == {'stuck'}


async def test_a_stop_during_the_first_clean_up_reports_what_waits(place, monkeypatch):
    cleaning, free = threading.Event(), threading.Event()
    monkeypatch.setattr(module, '_delete', lambda folder: (cleaning.set(), free.wait(5)))
    running = asyncio.create_task(place.builder.run())
    assert await asyncio.to_thread(cleaning.wait, 5)
    await place.builder.start(REPO, 'x')
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert not free.is_set() and place.jobs.all()[0]['status'] == 'stuck'
    free.set()


async def test_removing_a_project_ends_its_jobs_also_when_it_is_put_back(place):
    place.write('work.py', "pathlib.Path('app.txt').write_text('two'); (home / 'at-work').write_text(''); time.sleep(1)")
    api = OperatorApi.__new__(OperatorApi)
    api.broker, api.audit_applied = SimpleNamespace(jobs=place.jobs, builder=place.builder), lambda *_: None
    running = asyncio.create_task(place.builder.run())
    await place.builder.start(REPO, 'first')
    await place.builder.start(REPO, 'second')
    await until((place.home / 'at-work').exists)
    await api.remove_job_project({'repo': REPO.upper()})
    await api.add_job_project({'repo': REPO})
    assert place.builder.busy() == [] and place.jobs.unfinished(WORKER) == [] and place.jobs.projects == [REPO]
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert place.branches() == ['trunk']


async def test_old_jobs_are_closed_once_the_file_is_free(place, monkeypatch):
    monkeypatch.setattr(module, 'SAVE_AGAIN', 0.05)
    old = place.jobs.start(WORKER, 'Old', '')['job_id']
    unfinished, tries = place.jobs.unfinished, []

    def busy(*arguments):
        tries.append(arguments)
        if len(tries) < 3:
            raise sqlite3.OperationalError('locked')
        return unfinished(*arguments)
    monkeypatch.setattr(place.jobs, 'unfinished', busy)
    builder = Builder(place.jobs, home=place.home)
    running = asyncio.create_task(builder.run())
    await until(lambda: place.jobs.all()[0]['status'] == 'stuck')
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert place.jobs.all()[0]['id'] == old


async def test_a_new_job_is_not_taken_for_an_old_one(place, monkeypatch):
    now, unfinished, locked = place.jobs.clock(), place.jobs.unfinished, [True]
    place.jobs.clock = lambda: now  # all in the same second
    old = place.jobs.start(WORKER, 'Old', '')['job_id']

    def busy(*arguments):
        if locked:
            raise sqlite3.OperationalError('locked')
        return unfinished(*arguments)
    monkeypatch.setattr(place.jobs, 'unfinished', busy)
    monkeypatch.setattr(module, 'SAVE_AGAIN', 0.05)
    builder = Builder(place.jobs, home=place.home)
    with pytest.raises(JobError, match='busy'):
        await builder.start(REPO, 'fix it')
    assert len(place.jobs.all()) == 1
    locked.clear()
    await builder.start(REPO, 'fix it')
    new, = builder.busy()
    await until(lambda: unfinished(WORKER) == [new] and builder._saving is None)
    assert {job['id']: job['status'] for job in place.jobs.all()} == {old: 'stuck', new: 'working'}


SLEEP = "child = subprocess.Popen(['sleep', '60']); (home / 'child').write_text(str(child.pid)); time.sleep(60)"


@pytest.mark.parametrize('how', ['stop', 'end', 'time'])
async def test_a_job_that_is_ended_leaves_nothing_running(place, how, monkeypatch):
    place.write('work.py', SLEEP)
    if how == 'time':
        monkeypatch.setattr(module, 'WORK_MINUTES', 1 / 60)
    running = asyncio.create_task(place.builder.run())
    await place.builder.start(REPO, 'first')
    await place.builder.start(REPO, 'second')
    await until(lambda: (place.home / 'child').exists() and (place.home / 'child').read_text())
    pids = place.read('call.json')['pid'], int((place.home / 'child').read_text())
    first = next(job['id'] for job in place.jobs.all() if job['title'].endswith('first'))
    if how == 'stop':
        place.write('work.py', '')
        assert await place.builder.stop(first) == 1
        await until(lambda: not place.jobs.unfinished(WORKER))  # the next one gets its turn
    elif how == 'time':
        await until(lambda: first not in place.jobs.unfinished(WORKER))
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert not any(map(alive, pids))
    assert place.jobs.unfinished(WORKER) == [] and place.branches() == ['trunk']
    text = next(job['results'][0]['text'] for job in place.jobs.all() if job['id'] == first)
    assert ('stopped' in text) and place.builder.busy() == []


async def test_a_job_from_before_a_restart_is_closed(place):
    place.jobs.start(WORKER, 'Old', '')
    other = place.jobs.start('helper', 'Not ours', '')['job_id']
    running = asyncio.create_task(Builder(place.jobs, home=place.home).run())
    await until(lambda: not place.jobs.unfinished(WORKER))
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert place.jobs.unfinished('helper') == [other]


async def test_only_chosen_projects_and_only_a_few_at_a_time(place):
    with pytest.raises(JobError, match='no longer'):
        await place.builder.start('owner/other', 'x')
    for _ in range(module.MAX_WAITING):
        await place.builder.start(REPO, 'x')
    with pytest.raises(JobError, match='Too many'):
        await place.builder.start(REPO, 'x')
    assert await place.builder.stop() == module.MAX_WAITING and place.jobs.unfinished(WORKER) == []


def test_no_agent_can_take_the_name_of_the_worker(tmp_path):
    with pytest.raises((AgentRegistryError, ValueError)):
        AgentRegistry(tmp_path / 'agents.sqlite3').register(WORKER)


@pytest.mark.parametrize('repo, text, found', [
    ('o/Room-Finder', 'fix the search in room finder', True), ('o/NotchPill', 'Notch pill needs a fix', True),
    ('o/NotchPill', 'fix notchpill.', True), ('o/readiness-coach', 'Readiness Coach: new icon', True),
    ('o/Room-Finder', 'fix the bathroom finder', False), ('o/NotchPill', 'notchpills', False), ('o/app2', 'fix app 2', True),
    ('alice/room-finder', 'fix search in bob/room-finder', False), ('alice/room-finder', 'fix search in Alice/Room-Finder', True),
    ('alice/room-finder', 'fix search in malice/room-finder', False), ('alice/room-finder', 'see https://github.com/alice/room-finder', True),
    ('alice/room-finder', 'fix bob/some-room-finder', False), ('alice/room-finder', 'fix some-room-finder', False), ('alice/room-finder', 'fix room-finder-old', False),
    ('alice/room-finder', 'fix alice/room-finder.', True), ('alice/room-finder', 'see github.com/alice/room-finder/issues/3', True),
    ('alice/room-finder', 'fix https://github.com/bob/other/tree/alice/room-finder', False), ('alice/room-finder', 'fix gitlab.com/alice/room-finder', False),
    ('alice/room-finder', 'Fix https://example.com/~alice/room-finder', False), ('alice/room-finder', 'fix https://example.com/?x=alice/room-finder', False),
    ('alice/room-finder', "fix (alice/room-finder's) search", True), ('alice/room-finder', 'fix https://github.com/alice/room-finder?tab=readme', True),
    ('alice/room-finder', 'fix alice/room-finder: search', True), ('alice/room-finder', 'fix alice/room-finder-old', False),
    ('alice/room-finder', 'fix alice/room-finder/src', True), ('alice/room-finder', 'fix web/app.py in Room Finder. Thanks', True), ('alice/room-finder', 'fix alice/room-finder.git', True),
])
def test_projects_are_found_as_people_write_them(repo, text, found):
    assert names(text, repo) is found


@pytest.mark.parametrize('given, kept', [('owner/name', 'owner/name'), (' https://github.com/owner/name.git ', 'owner/name'), ('https://github.com/owner/na.me/', 'owner/na.me')])
def test_a_project_can_be_pasted_as_its_address(place, given, kept):
    place.jobs.remove_project(REPO), place.jobs.add_project(given), place.jobs.add_project(given.upper() if '://' not in given else given)
    assert place.jobs.projects == [kept]


@pytest.mark.parametrize('given', ['', 'name', 'a/b/c', '../x', 'o/..', '-o/x', 'https://evil.example/o/x', 'o/x y', 'o/x\n--upload-pack=y', None, 7])
def test_anything_else_is_not_a_project(place, given):
    with pytest.raises(JobError):
        place.jobs.add_project(given)


def test_a_removed_project_does_not_come_back_when_two_changes_meet(place, monkeypatch):
    saved, removed, opened = threading.Event(), threading.Event(), place.jobs._open

    @contextlib.contextmanager
    def slow_after_saving():
        with opened() as conn:
            yield conn
        if threading.current_thread() is adding:
            saved.set()
            removed.wait(0.5)
    monkeypatch.setattr(place.jobs, '_open', slow_after_saving)
    adding = threading.Thread(target=place.jobs.add_project, args=('owner/other',))
    adding.start()
    assert saved.wait(5)
    place.jobs.remove_project(REPO)
    removed.set(), adding.join()
    assert place.jobs.projects == ['owner/other']


async def test_a_job_that_is_just_starting_cannot_be_removed(place, monkeypatch):
    saved, go_on, start = threading.Event(), threading.Event(), place.jobs.start

    def slow(*arguments):
        job = start(*arguments)
        saved.set(), go_on.wait(5)
        return job
    monkeypatch.setattr(place.jobs, 'start', slow)
    api = OperatorApi.__new__(OperatorApi)
    api.broker = SimpleNamespace(jobs=place.jobs, builder=place.builder)
    starting = asyncio.create_task(place.builder.start(REPO, 'fix it'))
    assert await asyncio.to_thread(saved.wait, 5)
    job_id, = place.jobs.unfinished(WORKER)
    with pytest.raises(Refused, match='just starting'):
        await api.remove_job({'job_id': job_id})
    go_on.set()
    await starting
    with pytest.raises(Refused, match='Stop this job first'):
        await api.remove_job({'job_id': job_id})
    assert place.jobs.unfinished(WORKER) == place.builder.busy() == [job_id]


async def test_node_from_nvm_can_be_read_and_found(place):
    for version in ('v9.1.0', 'v24.18.0', 'v24.2.0', 'vnext'):
        folder = place.home / '.nvm/versions/node' / version / 'bin'
        folder.mkdir(parents=True), (folder / 'node').write_text('')
    newest = place.home / '.nvm/versions/node/v24.18.0'
    assert node_folder(place.home) == newest and node_folder(place.home / 'nobody') is None
    await carry_out(place)
    call = place.read('call.json')
    files = json.loads(call['argv'][call['argv'].index('--settings') + 1])['sandbox']['filesystem']
    assert str(newest) in files['allowRead'] and 'allowWrite' not in files and call['env']['PATH'].startswith(f'{newest}/bin:')


def test_only_swift_projects_on_a_mac_may_write_to_its_shared_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(module.sys, 'platform', 'darwin')
    monkeypatch.setattr(module.os, 'confstr', lambda name: str(tmp_path) + '/')
    assert swift_folders(tmp_path) == []
    (tmp_path / 'App.xcodeproj').mkdir()
    assert swift_folders(tmp_path) == [f'{tmp_path}/TemporaryItems', f'{tmp_path}/TemporaryDirectory.**']


def test_claude_code_may_read_the_git_data_but_not_change_it(tmp_path):
    files = settings(tmp_path / 'git')['sandbox']['filesystem']
    assert files == {'allowRead': [str(tmp_path / 'git')], 'denyWrite': [str(tmp_path / 'git')]}
