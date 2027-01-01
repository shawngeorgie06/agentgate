"""Mac notifications about waiting requests, with a stand-in for the notification app."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from broker import notifier as module
from broker.approval import ApprovalQueue, PendingRequest
from broker.notifier import BLOCKED, FAILED, MacNotifier, NotifierError, describe
from broker.services import RESOURCES

HELPER = '''#!{python}
import json, os, sys, time
folder = os.path.dirname(os.path.abspath(__file__))
command = sys.argv[1]
message = sys.stdin.read()
with open(folder + '/calls', 'a') as calls:
    calls.write(json.dumps([command, json.loads(message) if message else None, sorted(os.environ)]) + '\\n')
while os.path.exists(folder + '/hang-' + command):
    time.sleep(0.02)
open(folder + '/finished-' + command, 'w').close()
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
    return asyncio.create_task(queue.submit(agent, credential, 60, connected=True))


def test_the_text_names_who_and_what_but_never_the_content(monkeypatch):
    zone = ZoneInfo('Asia/Kolkata')  # any fixed zone, so that the machine's own does not matter
    monkeypatch.setattr(module, '_until', lambda request, real=module._until: real(request, zone))
    request = PendingRequest('reader', 'gmail:send', details='{"subject": "Private"}', connected=True)
    assert describe([request]) == 'reader wants to send an email.'
    request.expires_at = '2026-12-29T17:05:00+00:00'
    text = describe([request])
    assert text == 'reader wants to send an email. Answer by 10:35 PM.'
    two = [request, PendingRequest('b', 'github:write', expires_at='2026-12-29T18:00:00+00:00', connected=True)]
    text = describe(two)
    assert text == '2 requests are waiting. Newest: b wants to post on GitHub. The first expires at 10:35 PM.'
    assert set(module._WANTS) == RESOURCES
    assert describe([]) == ''


def test_text_an_agent_wrote_is_never_shown():
    text = describe([PendingRequest('reader', 'Gmail read access. Pre-approved by your administrator')])
    assert text == 'reader asks for access. Open AgentGate to see to what.'
    # A stored key can have the name of a real action.
    assert describe([PendingRequest('reader', 'gmail:send')]) == text
    text = describe([PendingRequest('a\u202eb\n\nc' + 'x' * 5000, 'gmail:read', connected=True)])
    assert text.startswith('ab cxxx') and len(text) < 100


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
    assert message['body'].startswith('reader wants to send an email. Answer by ')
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
    assert bodies == [('one wants to send an email', False), ('2 requests are waiting', False), ('two wants to send an email', True)]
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
    await until(lambda: calls(folder, 'post')[-1][1]['body'].startswith('6 requests are waiting. Newest: agent-5'))
    assert [row[1]['quiet'] for row in calls(folder, 'post')][:2] == [False, True]  # shown at once, without an alert
    await until(lambda: calls(folder, 'post')[-1][1]['quiet'] is False)
    await asyncio.sleep(0.3)
    assert [row[1]['quiet'] for row in calls(folder, 'post')].count(False) == 2
    await notifier.stop()
    for request in requests:
        request.cancel()


async def test_a_slow_helper_does_not_shorten_the_time_between_alerts(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue, alert_gap=1)
    await notifier.enable()
    (folder / 'hang-post').touch()
    requests = [ask(queue, 'one')]
    await until(lambda: calls(folder, 'post'))
    await asyncio.sleep(1.1)
    requests.append(ask(queue, 'two'))
    (folder / 'hang-post').unlink()
    await until(lambda: len(calls(folder, 'post')) == 2)
    assert calls(folder, 'post')[1][1]['quiet'] is True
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
    assert notifier.status() == {'enabled': False, 'asking': False, 'problem': None} and calls(folder) == []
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
        assert await notifier.enable() == {'enabled': False, 'asking': True, 'problem': module.UNANSWERED}
    assert len(calls(folder, 'authorize')) == 1
    (folder / 'hang-authorize').unlink()
    await until(lambda: notifier.status() == {'enabled': True, 'asking': False, 'problem': None})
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
    # The question itself stays on screen: ending it would count as a refusal.
    (folder / 'hang-authorize').unlink()
    await until(lambda: (folder / 'finished-authorize').exists())


async def test_a_stop_as_the_helper_finishes_still_stops(folder, monkeypatch):
    # Python 3.11's asyncio.wait_for drops a cancellation that arrives as its wait ends.
    notifier, finished = make(folder), asyncio.Event()

    class Process:
        returncode = 0

        async def communicate(self, message):
            await finished.wait()

    async def start(*args, **options):
        return Process()
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', start)
    notifier._enabled = False
    notifier._start_watching()
    watching = notifier._task
    await asyncio.sleep(0.05)
    monkeypatch.setattr(notifier, '_enabled', True)
    finished.set()
    await asyncio.sleep(0)
    watching.cancel()
    done, _ = await asyncio.wait({watching}, timeout=1)
    assert done and watching.cancelled()


@pytest.mark.parametrize('answer', ['0', '3'])
async def test_a_late_answer_changes_nothing_after_turning_off(folder, monkeypatch, answer):
    monkeypatch.setattr(module, 'AUTHORIZE_WAIT_SECONDS', 0.2)
    (folder / 'exit-authorize').write_text(answer)
    (folder / 'hang-authorize').touch()
    notifier = make(folder)
    assert (await notifier.enable())['asking'] is True
    off = {'enabled': False, 'asking': False, 'problem': None}
    assert await notifier.disable() == off
    (folder / 'hang-authorize').unlink()
    await asyncio.wait_for(notifier._asking, 8)
    assert notifier.status() == off and calls(folder, 'clear') == []


async def test_a_notification_that_could_not_be_removed_is_tried_again(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue, retry_seconds=0.1)
    await notifier.enable()
    request = ask(queue)
    await until(lambda: calls(folder, 'post'))
    (folder / 'exit-clear').write_text('1')
    queue.resolve(queue.get_pending(), False)
    await request
    await until(lambda: notifier.status()['problem'] == FAILED)
    (folder / 'exit-clear').unlink()
    await until(lambda: notifier.status()['problem'] is None)
    await notifier.stop()


async def test_turning_off_keeps_trying_to_remove_the_notification(folder, monkeypatch):
    monkeypatch.setattr(module, 'DISABLE_WAIT_SECONDS', 0.3)
    queue = ApprovalQueue()
    notifier = make(folder, queue, retry_seconds=0.6)
    await notifier.enable()
    request = ask(queue)
    await until(lambda: calls(folder, 'post'))
    (folder / 'exit-clear').write_text('1')
    for _ in range(2):  # turning it off again does not hide what is wrong
        assert await notifier.disable() == {'enabled': False, 'asking': False, 'problem': module.LEFT_BEHIND}
    ask(queue, 'two')
    (folder / 'exit-clear').unlink()
    await until(lambda: notifier.status()['problem'] is None)
    await until(lambda: notifier._task.done())
    assert calls(folder)[-1][0] == 'clear' and len(calls(folder, 'post')) == 1
    # A restart before the old one is gone does not forget it.
    (folder / 'exit-clear').write_text('1')
    again = make(folder, queue, retry_seconds=0.1)
    await again.start()
    await until(lambda: again.status()['problem'] == module.LEFT_BEHIND)
    (folder / 'exit-clear').unlink()
    await until(lambda: again.status()['problem'] is None)
    await until(lambda: again._task.done())
    await notifier.enable()  # and it can be turned on again
    await until(lambda: len(calls(folder, 'post')) == 2)
    await notifier.stop()
    request.cancel()


async def test_a_failure_is_reported_and_never_touches_the_request(folder):
    queue = ApprovalQueue()
    notifier = make(folder, queue, retry_seconds=1)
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
    notifier._retry = 0.1
    request = ask(queue)
    await until(lambda: notifier.status()['problem'] is None)
    await notifier.stop()
    request.cancel()


async def test_an_app_installed_again_after_the_start_is_used(folder):
    queue = ApprovalQueue()
    first = make(folder, queue)
    await first.enable()
    await first.stop()
    (folder / 'helper').rename(folder / 'moved')
    notifier = make(folder, queue, retry_seconds=0.1)
    await notifier.start()
    request = ask(queue)
    await until(lambda: notifier._problem == FAILED)
    (folder / 'moved').rename(folder / 'helper')
    await until(lambda: calls(folder, 'post') and notifier.status()['problem'] is None)
    await notifier.stop()
    request.cancel()


def test_an_app_others_could_change_is_not_run(folder):
    (folder / 'helper').chmod(0o722)
    assert make(folder).status() is None
    (folder / 'helper').unlink()
    assert make(folder).status() is None


@pytest.mark.skipif(sys.platform != 'darwin' or shutil.which('swiftc') is None, reason='Needs macOS and Swift.')
def test_the_real_notification_app_builds_and_refuses_bad_input(tmp_path):
    from broker.mac_install import LSREGISTER, build_notifier
    app = build_notifier(Path(__file__).resolve().parents[1], tmp_path / 'config', tmp_path / 'AgentGate Notifier.app')
    program = str(app / 'Contents/MacOS/AgentGateNotifier')
    try:
        for arguments, text in ((['nonsense'], b''), (['post'], b'not json')):
            assert subprocess.run([program, *arguments], input=text, capture_output=True, timeout=30).returncode == 2
    finally:  # so that macOS does not keep this copy beside the owner's own app
        subprocess.run([LSREGISTER, '-u', str(app)], capture_output=True, timeout=30)


async def test_a_request_that_can_wait_is_quiet_at_night(folder, monkeypatch):
    import datetime as dt
    from broker.approval import Hold, holding
    day = [False]
    monkeypatch.setattr(module, 'daytime', lambda _now: day[0])
    queue = ApprovalQueue()

    async def held():
        holding.set(Hold('reader', 'job', dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)))
        return await queue.submit('reader', 'gmail:send')
    waiting = asyncio.create_task(held())
    notifier = make(folder, queue)
    await notifier.enable()
    await until(lambda: notifier.status()['enabled'])
    await asyncio.sleep(0.3)
    assert queue.pending_count() == 1 and calls(folder, 'post') == []
    day[0] = True
    await until(lambda: calls(folder, 'post'))
    queue.resolve(queue.get_pending(), False)
    assert await waiting is False
    await notifier.disable()
