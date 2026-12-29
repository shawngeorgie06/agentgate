"""Mac notifications about waiting requests, with a stand-in for the notification app."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from broker import notifier as module
from broker.approval import ApprovalQueue, PendingRequest
from broker.notifier import BLOCKED, FAILED, MacNotifier, NotifierError, describe

HELPER = '''#!{python}
import json, os, sys, time
folder = os.path.dirname(os.path.abspath(__file__))
command = sys.argv[1]
message = sys.stdin.read()
with open(folder + '/calls', 'a') as calls:
    calls.write(json.dumps([command, json.loads(message) if message else None, sorted(os.environ)]) + '\\n')
while os.path.exists(folder + '/hang-' + command):
    time.sleep(0.02)
code = folder + '/exit-' + command
sys.exit(int(open(code).read()) if os.path.exists(code) else 0)
'''


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    path = tmp_path / 'app'
    path.mkdir(mode=0o700)
    (path / 'helper').write_text(HELPER.replace('{python}', sys.executable))
    (path / 'helper').chmod(0o700)
    return path


def calls(folder, *commands):
    path = folder / 'calls'
    rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [row for row in rows if not commands or row[0] in commands]


async def until(condition):
    async with asyncio.timeout(8):
        while not condition():
            await asyncio.sleep(0.01)


def make(folder, queue=None, **options):
    options = {'check_seconds': 0.01, 'alert_gap': 0, **options}
    return MacNotifier(queue or ApprovalQueue(), folder / 'helper', folder.parent, **options)


def ask(queue, agent='reader', credential='gmail:send'):
    return asyncio.create_task(queue.submit(agent, credential, 60))


def test_the_text_names_who_and_what_but_never_the_content():
    request = PendingRequest('reader', 'gmail:send', details='{"subject": "Private"}')
    assert describe([request]) == 'reader wants gmail:send.'
    request.expires_at = '2026-12-29T17:05:00+00:00'
    text = describe([request])
    assert text.startswith('reader wants gmail:send. Answer by ') and text.endswith(('05 AM.', '05 PM.'))
    assert describe([PendingRequest('a', 'x'), PendingRequest('b', 'y')]) == '2 requests are waiting. Newest: b wants y.'
    assert describe([]) == ''


def test_agent_text_cannot_hide_or_flood():
    text = describe([PendingRequest('a\u202eb\n\nc', 'k\u200bey ' + 'x' * 5000)])
    assert text.startswith('ab c wants key xxx') and '\n' not in text and len(text) < 150


async def test_a_request_is_announced_once_and_cleared_when_answered(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue)
    await notifier.enable()
    await until(lambda: calls(folder, 'clear'))  # removes anything an earlier run left behind
    request = ask(queue)
    await until(lambda: calls(folder, 'post'))
    await asyncio.sleep(0.3)
    (_, message, environment), = calls(folder, 'post')
    assert message['title'] == 'Approval needed' and message['quiet'] is False
    assert message['body'].startswith('reader wants gmail:send. Answer by ')
    assert not any('AGENTGATE' in name or 'PATH' in name and name != 'PATH' for name in environment)
    queue.resolve(queue.get_pending(), False)
    assert await request is False
    await until(lambda: len(calls(folder, 'clear')) == 2)
    await notifier.stop()


async def test_a_second_request_alerts_and_an_answered_one_only_updates(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue)
    await notifier.enable()
    first = ask(queue, 'one')
    await until(lambda: len(calls(folder, 'post')) == 1)
    second = ask(queue, 'two')
    await until(lambda: len(calls(folder, 'post')) == 2)
    queue.resolve(queue.waiting()[0], False)
    await until(lambda: len(calls(folder, 'post')) == 3)
    bodies = [(row[1]['body'].split('.')[0], row[1]['quiet']) for row in calls(folder, 'post')]
    assert bodies == [('one wants gmail:send', False), ('2 requests are waiting', False), ('two wants gmail:send', True)]
    # The same agent asking for the same thing again is a new request.
    queue.resolve(queue.waiting()[0], False)
    await asyncio.gather(first, second)
    await until(lambda: calls(folder)[-1][0] == 'clear')
    third = ask(queue, 'two')
    await until(lambda: len(calls(folder, 'post')) == 4)
    assert calls(folder, 'post')[-1][1]['quiet'] is False
    await notifier.stop()
    third.cancel()


async def test_a_burst_makes_few_alerts(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue, alert_gap=1)
    await notifier.enable()
    requests = [ask(queue, 'agent-0')]
    await until(lambda: len(calls(folder, 'post')) == 1)
    requests += [ask(queue, f'agent-{n}') for n in range(1, 6)]
    await until(lambda: len(calls(folder, 'post')) == 2)
    assert calls(folder, 'post')[1][1]['body'].startswith('6 requests are waiting. Newest: agent-5')
    await asyncio.sleep(0.3)
    assert len(calls(folder, 'post')) == 2
    await notifier.stop()
    for request in requests:
        request.cancel()


async def test_requests_the_owner_started_do_not_notify(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue)
    await notifier.enable()
    request = ask(queue, 'operator')
    await asyncio.sleep(0.3)
    assert calls(folder, 'post') == []
    await notifier.stop()
    request.cancel()


async def test_the_choice_is_kept_and_off_by_default(folder):
    notifier = make(folder)
    await notifier.start()
    assert notifier.status() == {'enabled': False, 'problem': None} and calls(folder) == []
    await notifier.enable()
    await notifier.stop()
    again = make(folder)
    assert again.status()['enabled'] is True
    before = len(calls(folder))
    await again.start()
    await until(lambda: len(calls(folder)) > before)
    await again.disable()
    assert make(folder).status()['enabled'] is False
    (folder.parent / 'notifications.json').write_text('broken')
    assert make(folder).status()['enabled'] is False


@pytest.mark.parametrize('code, reason', [(3, BLOCKED), (1, FAILED)])
async def test_notifications_macos_refuses_are_not_turned_on(folder, code, reason):
    (folder / 'exit-authorize').write_text(str(code))
    notifier = make(folder)
    with pytest.raises(NotifierError) as error:
        await notifier.enable()
    assert str(error.value) == reason and notifier.status()['enabled'] is False


async def test_a_late_answer_to_macos_still_counts(folder, monkeypatch):
    monkeypatch.setattr(module, 'AUTHORIZE_WAIT_SECONDS', 0.2)
    (folder / 'hang-authorize').touch()
    notifier = make(folder)
    for _ in range(2):  # clicking again waits for the same question
        with pytest.raises(NotifierError, match='Choose Allow'):
            await notifier.enable()
    assert notifier.status() == {'enabled': False, 'problem': module.UNANSWERED}
    assert len(calls(folder, 'authorize')) == 1
    (folder / 'hang-authorize').unlink()
    await until(lambda: notifier.status() == {'enabled': True, 'problem': None})
    await notifier.stop()


async def test_an_open_question_does_not_hold_up_shutdown(folder, monkeypatch):
    (folder / 'hang-authorize').touch()
    notifier = make(folder)
    enabling = asyncio.create_task(notifier.enable())
    await until(lambda: calls(folder, 'authorize'))
    await asyncio.wait_for(notifier.stop(), 2)
    with pytest.raises(NotifierError):
        await enabling
    assert make(folder).status()['enabled'] is False


async def test_a_failure_is_reported_once_and_never_touches_the_request(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue)
    await notifier.enable()
    (folder / 'exit-post').write_text('3')
    request = ask(queue)
    await until(lambda: notifier.status()['problem'] == BLOCKED)
    await asyncio.sleep(0.2)
    assert len(calls(folder, 'post')) == 1 and queue.pending_count() == 1
    queue.resolve(queue.get_pending(), True)
    assert await request is True
    await until(lambda: calls(folder)[-1][0] == 'clear')
    assert notifier.status()['problem'] == BLOCKED
    (folder / 'exit-post').unlink()
    request = ask(queue)
    await until(lambda: notifier.status()['problem'] is None)
    await notifier.stop()
    request.cancel()


def test_an_app_others_could_change_is_not_run(folder):
    (folder / 'helper').chmod(0o722)
    assert make(folder).status() is None
    (folder / 'helper').unlink()
    assert make(folder).status() is None


@pytest.mark.skipif(sys.platform != 'darwin' or shutil.which('swiftc') is None, reason='Needs macOS and Swift.')
def test_the_real_notification_app_builds_and_refuses_bad_input(tmp_path):
    from broker.mac_install import build_notifier
    app = build_notifier(Path(__file__).resolve().parents[1], tmp_path / 'config', tmp_path / 'AgentGate Notifier.app')
    program = str(app / 'Contents/MacOS/AgentGateNotifier')
    for arguments, text in ((['nonsense'], b''), (['post'], b'not json')):
        assert subprocess.run([program, *arguments], input=text, capture_output=True, timeout=30).returncode == 2
