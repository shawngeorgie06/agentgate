import asyncio
import datetime as dt
import errno
import json
import os
import re
import signal
import sqlite3
import stat
import sys
import threading

import pytest

from broker import imessage_commands as commands, imessage_service as svc
from broker.agent_registry import AgentRegistry
from broker.approval import ApprovalQueue
from broker.imessage_bridge import MessagesBridgeError
from broker.imessage_service import AsyncAppleModel, IMessageService, ModelError

T0 = dt.datetime(2026, 10, 12, 12, 0, tzinfo=dt.timezone.utc)
SELF_CHAT = 424242
GROUP_CHAT = 424300
OTHER_CHAT = 424243
HANDLE = '+15550100'
GUID = 'iMessage;-;+15550100'
CODE_PATTERN = re.compile(r'AG-[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{6}')


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += dt.timedelta(seconds=seconds)


class FakeModel:
    def __init__(self, available=True):
        self.prompts = []
        self.threads = []
        self._available = available

    async def plan(self, prompt, history=''):
        self.prompts.append(prompt)
        return {'action': 'chat', 'query': '', 'message_id': '', 'owner': '', 'repo': '', 'path': '', 'ref': ''}

    async def answer(self, prompt, context, history='', style=''):
        return 'Summary'

    def availability(self):
        self.threads.append(threading.get_ident())
        if self._available:
            return {'available': True, 'reason': 'Available on this Mac.'}
        return {'available': False, 'reason': 'Apple Intelligence is not enabled.'}


class FakeTools:
    def __init__(self):
        self.calls = []

    async def execute(self, agent, resource, operation, *, identity_guard, **args):
        self.calls.append((agent, resource, operation))
        return {'ok': False, 'reason': 'not used'}


class FakeWorld:
    """Shared state for every FakeBridge a service opens during one test."""

    def __init__(self):
        self.chats = {SELF_CHAT: self_chat()}
        self.history = {}
        self.database = 'db-1'
        self.queue = asyncio.Queue()
        self.sent = []
        self.send_attempts = 0
        self.send_error = None
        self.on_send = None
        self.history_calls = []
        self.opened = []
        self.subscriptions = []
        self.crash_messages = 0

    def bridge(self, chat_id):
        self.opened.append(chat_id)
        return FakeBridge(self, chat_id)


class FakeBridge:
    def __init__(self, world, chat_id):
        self.world = world
        self.chat_id = chat_id
        self.closed = False

    async def start(self):
        return None

    async def close(self):
        self.closed = True

    def database_identity(self):
        return self.world.database

    async def list_chats(self, limit=25):
        return list(self.world.chats)[:limit]

    async def get_chat(self, chat_id):
        if chat_id not in self.world.chats:
            raise MessagesBridgeError('rpc_error')
        return self.world.chats[chat_id]

    async def history(self, chat_id, limit=10):
        self.world.history_calls.append(chat_id)
        return list(self.world.history.get(chat_id, []))

    async def subscribe(self, since_rowid=0):
        self.world.subscriptions.append(since_rowid)
        return 1

    async def messages(self):
        if self.world.crash_messages > 0:
            self.world.crash_messages -= 1
            raise MessagesBridgeError('bridge_closed')
        while True:
            yield await self.world.queue.get()

    async def send_text(self, text):
        self.world.send_attempts += 1
        if self.world.send_error is not None:
            raise self.world.send_error
        self.world.sent.append((self.chat_id, text))
        if self.world.on_send is not None:
            self.world.on_send()
        return True


def self_chat(chat_id=SELF_CHAT, **overrides):
    value = {'id': chat_id, 'guid': GUID, 'service': 'iMessage', 'is_group': False,
             'participants': [HANDLE], 'account_login': 'P:' + HANDLE}
    value.update(overrides)
    return value


def history_row(rowid, text, *, chat_id=SELF_CHAT, from_me=True, date=None):
    return {'rowid': rowid, 'chat_id': chat_id, 'text': text, 'is_from_me': from_me,
            'date': date or T0 + dt.timedelta(seconds=1)}


def event(clock, rowid, text, *, chat_id=SELF_CHAT, from_me=True, is_group=False, guid=None):
    return {'chat_id': chat_id, 'chat_guid': GUID, 'guid': guid or f'G{rowid}', 'rowid': rowid,
            'date': clock.now + dt.timedelta(seconds=1), 'text': text, 'is_from_me': from_me,
            'is_group': is_group, 'sender': ''}


def make_service(tmp_path, world, clock, *, registry=None, helpers=True, model=None, approvals=None, gmail=None,
                 calendar=None, jobs=None, builder=None):
    registry = registry or AgentRegistry(tmp_path / 'agents.sqlite3')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir(exist_ok=True)
    imsg = bin_dir / 'imsg'
    model_helper = bin_dir / 'agentgate-model'
    if helpers:
        for path in (imsg, model_helper):
            path.write_text('#!/bin/sh\n')
            path.chmod(0o700)
    return IMessageService(tmp_path / 'config', registry, gmail or FakeTools(), FakeTools(),
                           imsg_path=imsg, model_helper_path=model_helper,
                           bridge_factory=world.bridge, model=model or FakeModel(), clock=clock,
                           approvals=approvals, calendar_tools=calendar, jobs=jobs, builder=builder)


def settings_path(tmp_path):
    return tmp_path / 'config' / 'imessage.json'


async def wait_until(predicate, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError('condition was not reached in time')
        await asyncio.sleep(0.01)


async def pair(service, world, agent_id='helper'):
    status = await service.start_pairing(agent_id)
    code = status['pairing']['code']
    world.history[SELF_CHAT] = [history_row(501, f'/agent pair {code}')]
    await wait_until(lambda: service.status()['paired'])
    return code


@pytest.fixture(autouse=True)
def fast_timers(monkeypatch):
    monkeypatch.setattr(svc, 'PAIRING_POLL_SECONDS', 0.01)
    monkeypatch.setattr(svc, 'RETRY_BASE_SECONDS', 0.01)
    monkeypatch.setattr(svc, 'APPROVAL_POLL_SECONDS', 0.01)


@pytest.fixture
def registry(tmp_path):
    reg = AgentRegistry(tmp_path / 'agents.sqlite3')
    reg.register('helper')
    return reg


# --- status and availability ----------------------------------------------

async def test_status_without_helpers_reports_unavailable_and_nothing_else(tmp_path, registry):
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry, helpers=False)
    status = await service.snapshot()
    assert status == {
        'available': False, 'enabled': False, 'paired': False, 'running': False, 'agent': None,
        'model': {'available': True, 'reason': 'Available on this Mac.'},
        'pairing': None, 'recent': [], 'style': {'messages': 0, 'learning': True, 'needed': svc.MIN_MESSAGES}, 'error': None,
        'approvals': False, 'summaries': False, 'connected': False, 'grant_path': None,
    }


async def test_status_reports_model_unavailable_reason(tmp_path, registry):
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry,
                           model=FakeModel(available=False))
    assert (await service.snapshot())['model'] == {'available': False, 'reason': 'Apple Intelligence is not enabled.'}


async def test_model_check_is_cached_for_a_minute_and_runs_off_the_loop(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    model = FakeModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    assert service.status()['model']['available'] is False  # Not checked yet; sync status never blocks.
    assert model.threads == []
    await service.snapshot()
    await service.snapshot()
    service.status()
    assert len(model.threads) == 1
    assert model.threads[0] != threading.get_ident()
    clock.advance(59)
    await service.snapshot()
    assert len(model.threads) == 1
    clock.advance(2)
    await service.snapshot()
    assert len(model.threads) == 2


async def test_async_mutations_check_the_model_off_the_loop(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    model = FakeModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    await service.disable()
    assert model.threads
    assert threading.get_ident() not in model.threads
    await service.stop()


async def test_start_pairing_refuses_unknown_revoked_or_invalid_agents(tmp_path, registry):
    clock = Clock()
    service = make_service(tmp_path, FakeWorld(), clock, registry=registry)
    with pytest.raises(ValueError):
        await service.start_pairing('nobody')
    with pytest.raises(ValueError):
        await service.start_pairing(None)
    registry.revoke('helper')
    with pytest.raises(ValueError):
        await service.start_pairing('helper')
    assert service.status()['pairing'] is None


async def test_start_pairing_issues_code_valid_for_ten_minutes(tmp_path, registry):
    clock = Clock()
    service = make_service(tmp_path, FakeWorld(), clock, registry=registry)
    status = await service.start_pairing('helper')
    assert CODE_PATTERN.fullmatch(status['pairing']['code'])
    assert dt.datetime.fromisoformat(status['pairing']['expires_at']) == T0 + dt.timedelta(minutes=10)
    assert status['enabled'] is False and status['paired'] is False
    await service.stop()


async def test_start_pairing_without_helpers_reports_error_and_issues_no_code(tmp_path, registry):
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry, helpers=False)
    status = await service.start_pairing('helper')
    assert status['pairing'] is None
    assert status['error'] == svc.ERR_UNAVAILABLE


async def test_status_never_exposes_chat_ids_handles_guids_or_text(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    world.queue.put_nowait(event(clock, 900, '/agent check hello there'))
    await wait_until(lambda: len(world.sent) == 2)
    text = json.dumps(service.status())
    for secret in (str(SELF_CHAT), HANDLE, GUID, 'hello there', 'check'):
        assert secret not in text
    await service.stop()


# --- pairing ---------------------------------------------------------------

async def test_pairing_accepts_exact_code_in_one_to_one_self_chat(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    status = service.status()
    assert status['paired'] is True and status['enabled'] is False and status['pairing'] is None
    assert status['agent'] == {'id': 'helper', 'name': 'helper'}
    assert json.loads(settings_path(tmp_path).read_text()) == {
        'enabled': False, 'paired': {'chat_id': SELF_CHAT, 'agent_id': 'helper'}, 'halted': None,
        'approvals': False}
    assert stat.S_IMODE(os.stat(settings_path(tmp_path)).st_mode) == 0o600
    assert world.sent == [(SELF_CHAT, 'AgentGate paired.')]
    await service.stop()


async def test_pairing_accepts_self_chat_identified_by_last_addressed_handle(tmp_path, registry):
    # macOS 27 shape: 'any;-;' GUID, email login, phone self-chat.
    world, clock = FakeWorld(), Clock()
    world.chats[SELF_CHAT] = self_chat(guid='any;-;' + HANDLE, account_login='me@icloud.com',
                                       last_addressed_handle=HANDLE)
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    assert service.status()['paired'] is True
    assert world.sent == [(SELF_CHAT, 'AgentGate paired.')]
    await service.stop()


@pytest.mark.parametrize('case', ['group', 'other_participant', 'sms', 'not_from_me', 'extra_text', 'wrong_case', 'other_code'])
async def test_pairing_ignores_everything_but_the_exact_code_in_a_self_chat(tmp_path, registry, case):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    code = (await service.start_pairing('helper'))['pairing']['code']
    if case == 'group':
        world.chats[GROUP_CHAT] = self_chat(GROUP_CHAT, is_group=True, guid='iMessage;+;chat1')
        world.history[GROUP_CHAT] = [history_row(501, f'/agent pair {code}', chat_id=GROUP_CHAT)]
    elif case == 'other_participant':
        world.chats[OTHER_CHAT] = self_chat(OTHER_CHAT, participants=['+15559999'])
        world.history[OTHER_CHAT] = [history_row(501, f'/agent pair {code}', chat_id=OTHER_CHAT)]
    elif case == 'sms':
        world.chats[OTHER_CHAT] = self_chat(OTHER_CHAT, service='SMS')
        world.history[OTHER_CHAT] = [history_row(501, f'/agent pair {code}', chat_id=OTHER_CHAT)]
    elif case == 'not_from_me':
        world.history[SELF_CHAT] = [history_row(501, f'/agent pair {code}', from_me=False)]
    elif case == 'extra_text':
        world.history[SELF_CHAT] = [history_row(501, f'/agent pair {code} please')]
    elif case == 'wrong_case':
        world.history[SELF_CHAT] = [history_row(501, f'/agent pair {code.lower()}')]
    elif case == 'other_code':
        world.history[SELF_CHAT] = [history_row(501, '/agent pair AG-ZZZZZZ')]
    await asyncio.sleep(0.1)
    status = service.status()
    assert status['paired'] is False
    assert status['pairing'] is not None
    assert GROUP_CHAT not in world.history_calls
    assert OTHER_CHAT not in world.history_calls
    await service.stop()


async def test_pairing_never_reads_history_of_non_self_chats(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    world.chats[GROUP_CHAT] = self_chat(GROUP_CHAT, is_group=True)
    world.chats[OTHER_CHAT] = self_chat(OTHER_CHAT, participants=['+15559999'])
    service = make_service(tmp_path, world, clock, registry=registry)
    await service.start_pairing('helper')
    await asyncio.sleep(0.1)
    assert GROUP_CHAT not in world.history_calls
    assert OTHER_CHAT not in world.history_calls
    await service.stop()


async def test_pairing_code_expires_after_ten_minutes(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    code = (await service.start_pairing('helper'))['pairing']['code']
    clock.advance(601)
    await wait_until(lambda: service.status()['pairing'] is None)
    assert service.status()['error'] == svc.ERR_EXPIRED
    world.history[SELF_CHAT] = [history_row(501, f'/agent pair {code}')]
    await asyncio.sleep(0.05)
    assert service.status()['paired'] is False
    await service.stop()


async def test_cancel_pairing_stops_polling(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    code = (await service.start_pairing('helper'))['pairing']['code']
    status = await service.cancel_pairing()
    assert status['pairing'] is None
    world.history[SELF_CHAT] = [history_row(501, f'/agent pair {code}')]
    await asyncio.sleep(0.05)
    assert service.status()['paired'] is False
    await service.stop()


async def test_restarting_pairing_invalidates_the_previous_code(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    first = (await service.start_pairing('helper'))['pairing']['code']
    second = (await service.start_pairing('helper'))['pairing']['code']
    assert first != second
    world.history[SELF_CHAT] = [history_row(501, f'/agent pair {first}')]
    await asyncio.sleep(0.05)
    assert service.status()['paired'] is False
    world.history[SELF_CHAT] = [history_row(502, f'/agent pair {second}')]
    await wait_until(lambda: service.status()['paired'])
    await service.stop()


async def test_repairing_disables_an_enabled_agent_until_explicitly_enabled(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    assert service.status()['running'] is True
    await service.start_pairing('helper')
    status = service.status()
    assert status['enabled'] is False and status['running'] is False
    await service.stop()


# --- enablement and persistence --------------------------------------------

async def test_enable_requires_pairing(tmp_path, registry):
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry)
    status = await service.enable()
    assert status['enabled'] is False and status['error'] == svc.ERR_NOT_PAIRED


async def test_enable_refused_when_model_unavailable(tmp_path, registry):
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry, model=FakeModel(available=False))
    await pair(service, world)
    status = await service.enable()
    assert status['enabled'] is False and status['running'] is False
    assert status['error'] == svc.ERR_MODEL
    await service.stop()


async def test_enable_disable_unpair_persist_and_restart_respects_enabled_flag(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    assert (await service.enable())['enabled'] is True
    assert json.loads(settings_path(tmp_path).read_text())['enabled'] is True
    assert (await service.disable())['running'] is False
    assert json.loads(settings_path(tmp_path).read_text())['enabled'] is False

    await service.enable()
    restarted = make_service(tmp_path, world, clock, registry=registry)
    await restarted.start()
    assert restarted.status()['running'] is True
    await restarted.stop()
    assert restarted.status()['running'] is False

    unpaired = await service.unpair()
    assert unpaired['paired'] is False and unpaired['enabled'] is False and unpaired['agent'] is None
    assert json.loads(settings_path(tmp_path).read_text()) == {
        'enabled': False, 'paired': None, 'halted': None, 'approvals': False}
    await service.stop()


async def test_start_does_not_run_loop_when_disabled(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.start()
    assert service.status()['running'] is False
    await service.stop()


async def test_unreadable_settings_fail_closed(tmp_path, registry):
    config = tmp_path / 'config'
    config.mkdir()
    settings_path(tmp_path).write_text('{"enabled": true, "paired": {"chat_id": 1, "agent_id": "helper"}}')
    settings_path(tmp_path).chmod(0o644)
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry)
    status = service.status()
    assert status['paired'] is False and status['enabled'] is False
    assert status['error'] == svc.ERR_UNREADABLE


async def test_settings_symlink_is_refused(tmp_path, registry):
    config = tmp_path / 'config'
    config.mkdir()
    target = tmp_path / 'elsewhere.json'
    target.write_text('{"enabled": true, "paired": {"chat_id": 1, "agent_id": "helper"}}')
    target.chmod(0o600)
    os.symlink(target, settings_path(tmp_path))
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry)
    assert service.status()['paired'] is False
    assert service.status()['error'] == svc.ERR_UNREADABLE


def test_a_pipe_in_place_of_a_file_does_not_hang_the_start(tmp_path):
    from broker.imessage_settings import read_settings
    from broker.imessage_state import MessageLedgerError, _load_or_create_key
    from broker.imessage_style import TextingStyle
    pipe = tmp_path / 'pipe'
    os.mkfifo(pipe, 0o600)

    def hung(*_):
        raise AssertionError('opening a pipe waited for a writer')
    before = signal.signal(signal.SIGALRM, hung)
    signal.alarm(5)
    try:
        assert read_settings(pipe)[1] == svc.ERR_UNREADABLE
        with pytest.raises(MessageLedgerError):
            _load_or_create_key(pipe)
        TextingStyle(pipe)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


async def test_corrupt_settings_fail_closed(tmp_path, registry):
    (tmp_path / 'config').mkdir()
    settings_path(tmp_path).write_text('not json')
    settings_path(tmp_path).chmod(0o600)
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry)
    assert service.status()['paired'] is False
    assert service.status()['error'] == svc.ERR_UNREADABLE


def write_settings(tmp_path, value):
    (tmp_path / 'config').mkdir(exist_ok=True)
    settings_path(tmp_path).write_text(json.dumps(value))
    settings_path(tmp_path).chmod(0o600)


async def halt_by_stale_database(tmp_path, world, clock, registry):
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    world.database = 'db-2'
    world.crash_messages = 1
    await wait_until(lambda: service.status()['error'] == svc.ERR_STALE and service.status()['running'] is False)
    await service.stop()


async def test_halt_reason_survives_restart(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    await halt_by_stale_database(tmp_path, world, clock, registry)
    restarted = make_service(tmp_path, world, clock, registry=registry)
    await restarted.start()
    status = restarted.status()
    assert status['enabled'] is False and status['running'] is False
    assert status['error'] == svc.ERR_STALE
    assert json.loads(settings_path(tmp_path).read_text())['halted'] == svc.ERR_STALE


async def test_enable_clears_halt_reason(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    await halt_by_stale_database(tmp_path, world, clock, registry)
    world.database = 'db-1'
    restarted = make_service(tmp_path, world, clock, registry=registry)
    status = await restarted.enable()
    assert status['enabled'] is True and status['error'] is None
    assert json.loads(settings_path(tmp_path).read_text())['halted'] is None
    await restarted.stop()


async def test_unpair_clears_halt_reason(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    await halt_by_stale_database(tmp_path, world, clock, registry)
    restarted = make_service(tmp_path, world, clock, registry=registry)
    status = await restarted.unpair()
    assert status['paired'] is False and status['error'] is None
    assert json.loads(settings_path(tmp_path).read_text())['halted'] is None


async def test_completing_a_new_pairing_clears_halt_reason(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    await halt_by_stale_database(tmp_path, world, clock, registry)
    restarted = make_service(tmp_path, world, clock, registry=registry)
    code = (await restarted.start_pairing('helper'))['pairing']['code']
    world.history[SELF_CHAT] = [history_row(501, f'/agent pair {code}')]
    await wait_until(lambda: restarted.status()['pairing'] is None)
    assert restarted.status()['error'] is None
    assert json.loads(settings_path(tmp_path).read_text())['halted'] is None


async def test_settings_without_halted_key_load_as_not_halted(tmp_path, registry):
    write_settings(tmp_path, {'enabled': False, 'paired': {'chat_id': SELF_CHAT, 'agent_id': 'helper'}})
    status = make_service(tmp_path, FakeWorld(), Clock(), registry=registry).status()
    assert status['paired'] is True and status['error'] is None


@pytest.mark.parametrize('halted', ['bogus', '', 7, ['messages_database_changed'], {'code': 'agent_revoked'}])
async def test_invalid_halted_value_is_ignored(tmp_path, registry, halted):
    write_settings(tmp_path, {'enabled': False, 'paired': {'chat_id': SELF_CHAT, 'agent_id': 'helper'},
                              'halted': halted})
    status = make_service(tmp_path, FakeWorld(), Clock(), registry=registry).status()
    assert status['paired'] is True and status['error'] is None


# --- command loop ----------------------------------------------------------

async def test_command_is_answered_once_in_paired_chat_and_marked_before_send(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    model = FakeModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    observed = []
    world.on_send = lambda: observed.append(service.status()['recent'][0]['status'])
    await service.enable()
    world.queue.put_nowait(event(clock, 900, '/agent hello there', guid='cmd-1'))
    world.queue.put_nowait(event(clock, 900, '/agent hello there', guid='cmd-1'))
    await wait_until(lambda: len(world.sent) == 2)
    await asyncio.sleep(0.05)
    assert world.sent[-1] == (SELF_CHAT, 'Summary')
    assert len(world.sent) == 2
    assert model.prompts == ['hello there']
    assert observed == ['attempted']
    assert service.status()['recent'][0]['status'] == 'sent'
    await service.stop()


async def test_ignored_events_never_reach_the_agent(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    model = FakeModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    world.queue.put_nowait(event(clock, 901, '/agent sneaky', from_me=False))
    world.queue.put_nowait(event(clock, 902, 'hello without marker'))
    world.queue.put_nowait(event(clock, 903, '/agentx nope'))
    world.queue.put_nowait(event(clock, 904, '/agent group', is_group=True))
    world.queue.put_nowait(event(clock, 905, '/agent elsewhere', chat_id=OTHER_CHAT))
    world.queue.put_nowait(event(clock, 906, '/agent   '))
    world.queue.put_nowait(event(clock, 907, '/agent real request', guid='real'))
    await wait_until(lambda: len(world.sent) == 2)
    assert model.prompts == ['real request']
    await service.stop()


async def test_uncertain_send_is_marked_failed_and_never_resent(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    world.send_error = MessagesBridgeError('send_uncertain')
    world.send_attempts = 0  # Count only the command's send, not the pairing confirmation.
    world.queue.put_nowait(event(clock, 900, '/agent check', guid='cmd-1'))
    await wait_until(lambda: service.status()['recent'][:1] and service.status()['recent'][0]['status'] == 'failed')
    await asyncio.sleep(0.05)
    assert world.send_attempts == 1
    assert [text for _chat, text in world.sent] == ['AgentGate paired.']
    await service.stop()


async def test_failed_send_is_marked_failed(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    world.send_error = MessagesBridgeError('send_failed')
    world.send_attempts = 0  # Count only the command's send, not the pairing confirmation.
    world.queue.put_nowait(event(clock, 900, '/agent check', guid='cmd-1'))
    await wait_until(lambda: service.status()['recent'][:1] and service.status()['recent'][0]['status'] == 'failed')
    assert world.send_attempts == 1
    await service.stop()


async def test_rate_limit_drops_excess_with_at_most_one_notice(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    service._limiter = svc.CommandLimiter(1)
    await service.enable()

    world.queue.put_nowait(event(clock, 900, '/agent one', guid='c1'))
    await wait_until(lambda: len(world.sent) == 2)
    world.queue.put_nowait(event(clock, 901, '/agent two', guid='c2'))
    world.queue.put_nowait(event(clock, 902, '/agent three', guid='c3'))
    await wait_until(lambda: [r['status'] for r in service.status()['recent']][:2] == ['skipped', 'skipped'])
    texts = [text for _chat, text in world.sent]
    assert texts.count(svc.RATE_NOTICE) == 1
    assert len(texts) == 3

    clock.advance(3601)
    world.queue.put_nowait(event(clock, 903, '/agent four', guid='c4'))
    await wait_until(lambda: len(world.sent) == 4)
    assert world.sent[-1] == (SELF_CHAT, 'Summary')
    await service.stop()


async def test_identity_revocation_disables_and_stops_without_replying(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    model = FakeModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    registry.revoke('helper')
    world.queue.put_nowait(event(clock, 900, '/agent check', guid='c1'))
    await wait_until(lambda: service.status()['running'] is False)
    status = service.status()
    assert status['enabled'] is False
    assert status['error'] == svc.ERR_REVOKED
    assert json.loads(settings_path(tmp_path).read_text())['enabled'] is False
    assert [text for _chat, text in world.sent] == ['AgentGate paired.']
    assert model.prompts == []
    await service.stop()


async def test_stale_messages_database_disables_loop(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    world.database = 'db-2'
    await service.enable()
    await wait_until(lambda: service.status()['enabled'] is False and service.status()['running'] is False)
    assert service.status()['error'] == svc.ERR_STALE
    await service.stop()


async def test_loop_crash_sets_safe_error_and_backs_off(tmp_path, registry, monkeypatch):
    monkeypatch.setattr(svc, 'RETRY_BASE_SECONDS', 30)
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    world.opened.clear()  # Ignore the pairing confirmation's bridge; count only the command loop's opens.
    world.crash_messages = 1
    await service.enable()
    await wait_until(lambda: service.status()['error'] == svc.ERR_LOOP)
    await asyncio.sleep(0.1)
    status = service.status()
    assert status['running'] is True
    assert world.opened.count(SELF_CHAT) == 1
    await service.stop()


async def enabled_with_failing_start(service, world, monkeypatch, code):
    await pair(service, world)
    failing = {'code': code}

    async def start(bridge):
        if failing['code']:
            raise MessagesBridgeError(failing['code'])
    monkeypatch.setattr(FakeBridge, 'start', start)
    await service.enable()
    return failing


async def test_blocked_messages_access_is_named_at_once_and_clears_on_recovery(tmp_path, registry, monkeypatch, capsys):
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    failing = await enabled_with_failing_start(service, world, monkeypatch, 'access_denied')
    await wait_until(lambda: service.problem() == svc.ERR_ACCESS)
    status = service.status()
    assert status['error'] == svc.ERR_ACCESS and status['enabled'] is True and status['connected'] is False
    assert status['grant_path'] == os.path.realpath(sys.executable)
    await asyncio.sleep(0.1)  # Several retries, one log line.
    assert capsys.readouterr().err == '[AgentGate] iMessage is not working: access_denied.\n'
    failing['code'] = None
    await wait_until(lambda: service.status()['connected'])
    status = service.status()
    assert service.problem() is None and status['error'] is None and status['grant_path'] is None
    assert capsys.readouterr().err == '[AgentGate] iMessage is connected again.\n'
    await service.stop()
    assert service.status()['connected'] is False


@pytest.mark.parametrize('code, shown', [('startup_failed', 'startup_failed'), ('chat_mismatch', 'chat_mismatch'),
                                         ('bridge_closed', svc.ERR_LOOP), ('rpc_error', svc.ERR_LOOP)])
async def test_other_connection_failures_are_a_problem_only_when_they_last(tmp_path, registry, monkeypatch, code, shown):
    monkeypatch.setattr(svc, 'RETRY_BASE_SECONDS', 30)
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    await enabled_with_failing_start(service, world, monkeypatch, code)
    await wait_until(lambda: service.status()['error'] == shown)
    assert service.problem() is None
    monkeypatch.setattr(svc, 'RETRY_BASE_SECONDS', 0.001)
    await service.enable()
    await wait_until(lambda: service.problem() == shown)
    # The owner turned it off, so there is nothing to warn about.
    status = await service.disable()
    assert service.problem() is None and status['error'] is None and status['grant_path'] is None


async def test_retries_continue_when_the_reason_cannot_be_logged(tmp_path, registry, monkeypatch):
    class FullDisk:
        def write(self, text):
            raise OSError(errno.ENOSPC, 'No space left on device')

        def flush(self):
            pass

    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    monkeypatch.setattr(svc, 'RETRY_BASE_SECONDS', 0.01)
    monkeypatch.setattr(sys, 'stderr', FullDisk())
    failing = await enabled_with_failing_start(service, world, monkeypatch, svc.ERR_ACCESS)
    await wait_until(lambda: service.problem() == svc.ERR_ACCESS)
    failing['code'] = None
    await wait_until(lambda: service.status()['connected'])
    assert service.problem() is None
    await service.stop()


async def test_disabling_clears_blocked_access_and_its_fix(tmp_path, registry, monkeypatch):
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    await enabled_with_failing_start(service, world, monkeypatch, 'access_denied')
    await wait_until(lambda: service.status()['grant_path'] is not None)
    status = await service.disable()
    assert status['error'] is None and status['grant_path'] is None and service.problem() is None


@pytest.mark.parametrize('action', ['disable', 'unpair'])
async def test_failed_disable_or_unpair_stays_a_problem(tmp_path, registry, monkeypatch, action):
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    await pair(service, world)
    await service.enable()
    await wait_until(lambda: service.status()['connected'])
    with monkeypatch.context() as patched:
        def refuse(*args):
            raise OSError('disk full')
        patched.setattr(svc, 'write_settings', refuse)
        status = await getattr(service, action)()
    assert status['enabled'] is True and status['running'] is False
    assert status['error'] == service.problem() == svc.ERR_SAVE
    assert (await getattr(service, action)())['error'] is None and service.problem() is None


async def test_problem_clears_only_after_the_connection_holds(tmp_path, registry, monkeypatch, capsys):
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    await pair(service, world)
    world.crash_messages = 8  # Connects each time, then drops.
    monkeypatch.setattr(svc, 'STABLE_AFTER', dt.timedelta(seconds=0.4))
    monkeypatch.setattr(svc, 'RETRY_BASE_SECONDS', 0.0001)
    await service.enable()
    await wait_until(lambda: world.crash_messages == 0 and service.status()['connected'])
    assert service.problem() == svc.ERR_LOOP
    await wait_until(lambda: service.problem() is None)
    assert capsys.readouterr().err == ('[AgentGate] iMessage is not working: loop_failed.\n'
                                       '[AgentGate] iMessage is connected again.\n')
    await service.stop()


async def test_restart_that_cannot_resume_says_why(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    await service.stop()
    restarted = make_service(tmp_path, world, clock, registry=registry, model=FakeModel(available=False))
    await restarted.start()
    assert restarted.status()['error'] == restarted.problem() == svc.ERR_MODEL
    (tmp_path / 'bin' / 'imsg').unlink()
    restarted = make_service(tmp_path, world, clock, registry=registry, helpers=False)
    await restarted.start()
    assert restarted.status()['error'] == restarted.problem() == svc.ERR_UNAVAILABLE


async def test_a_halt_stays_a_problem_until_unpaired(tmp_path, registry, capsys):
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    await pair(service, world)
    world.database = 'db-1'
    await service.enable()
    await service.stop()
    world.database = 'db-2'
    await service.start()
    await wait_until(lambda: service.problem() == svc.ERR_STALE)
    assert capsys.readouterr().err == '[AgentGate] iMessage is not working: messages_database_changed.\n'
    assert (await service.disable())['error'] == service.problem() == svc.ERR_STALE
    await service.unpair()
    assert service.problem() is None


def live_tasks(name):
    return [t for t in asyncio.all_tasks() if not t.done() and t.get_coro().__name__ == name]


async def test_concurrent_enable_and_disable_never_orphan_a_command_loop(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    await asyncio.gather(service.enable(), service.enable(), service.disable(), service.enable())
    assert len(live_tasks('_run_loop')) == 1
    assert service.status()['enabled'] is True
    await service.stop()
    assert live_tasks('_run_loop') == []


async def test_concurrent_pairing_starts_never_orphan_a_pairing_task(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await service.start_pairing('helper')
    await asyncio.gather(service.start_pairing('helper'), service.start_pairing('helper'),
                         service.enable())
    assert len(live_tasks('_pair')) <= 1
    assert len(live_tasks('_run_loop')) <= 1
    await service.stop()
    assert live_tasks('_pair') == [] and live_tasks('_run_loop') == []


class HistoryModel(FakeModel):
    def __init__(self):
        super().__init__()
        self.histories = []
        self.count = 0

    async def plan(self, prompt, history=''):
        self.histories.append(history)
        return await super().plan(prompt, history)

    async def answer(self, prompt, context, history='', style=''):
        self.count += 1
        return f'reply {self.count}'


async def command(world, clock, rowid, text):
    before = len(world.sent)
    world.queue.put_nowait(event(clock, rowid, text, guid=f'h{rowid}'))
    await wait_until(lambda: len(world.sent) == before + 1)
    clock.advance(6)


async def test_replies_see_recent_conversation_in_memory_only(tmp_path, registry):
    world, clock, model = FakeWorld(), Clock(), HistoryModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    await command(world, clock, 900, '/agent hi there')
    await command(world, clock, 901, '/agent what did I just say?')
    assert model.histories[0] == ''
    assert model.histories[1] == 'User: hi there\nAgentGate: reply 1'
    assert 'hi there' not in json.dumps(service.status())
    for path in (tmp_path / 'config').rglob('*'):
        if path.is_file():
            assert b'hi there' not in path.read_bytes()

    await service.disable()
    await service.enable()
    await command(world, clock, 902, '/agent fresh start')
    assert model.histories[2] == ''
    await service.stop()


async def test_calendar_events_are_left_out_of_what_later_turns_see(tmp_path, registry):
    class Calendar:
        async def execute(self, *args, **kwargs):
            day = clock().date()
            return {'ok': True, 'data': {'next_page_token': None, 'events': [
                {'summary': 'Oncology consult', 'start': {'date': str(day - dt.timedelta(days=1))},
                 'end': {'date': str(day + dt.timedelta(days=2))}}]}}

    world, clock, model = FakeWorld(), Clock(), HistoryModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model, calendar=Calendar())
    await pair(service, world)
    await service.enable()
    await command(world, clock, 900, '/agent my calendar today')
    assert 'Oncology consult' in str(world.sent[-1])
    await command(world, clock, 901, '/agent hi there')
    assert model.histories == ['User: my calendar today\nAgentGate: I listed your calendar events.']
    await service.stop()


class StyleModel(FakeModel):
    def __init__(self):
        super().__init__()
        self.styles = []

    async def answer(self, prompt, context, history='', style=''):
        self.styles.append(style)
        return 'ok'


async def test_learns_texting_style_from_commands_and_can_reset(tmp_path, registry):
    world, clock, model = FakeWorld(), Clock(), StyleModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    assert service.status()['style'] == {'messages': 0, 'learning': True, 'needed': svc.MIN_MESSAGES}
    for n in range(6):
        await command(world, clock, 900 + n, '/agent lol whats up ' + str(n))
    assert model.styles[0] == ''
    assert 'all lowercase' in model.styles[-1] and 'lol' in model.styles[-1]
    status = service.status()
    assert status['style'] == {'messages': 6, 'learning': False, 'needed': svc.MIN_MESSAGES}
    assert 'lowercase' not in json.dumps(status)
    status = await service.reset_style()
    assert status['style'] == {'messages': 0, 'learning': True, 'needed': svc.MIN_MESSAGES}
    assert status['error'] is None
    await command(world, clock, 920, '/agent hi')
    assert model.styles[-1] == ''
    await service.stop()


async def test_failed_style_reset_is_reported(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    service._style.reset = lambda: False
    status = await service.reset_style()
    assert status['error'] == svc.ERR_STYLE_RESET
    service._error = svc.ERR_REVOKED
    status = await service.reset_style()
    assert status['error'] == svc.ERR_REVOKED


async def test_rate_limited_commands_do_not_teach_style(tmp_path, registry):
    world, clock, model = FakeWorld(), Clock(), StyleModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    service._limiter = svc.CommandLimiter(1)
    await service.enable()
    world.queue.put_nowait(event(clock, 900, '/agent one', guid='s1'))
    await wait_until(lambda: len(world.sent) == 2)
    world.queue.put_nowait(event(clock, 901, '/agent two', guid='s2'))
    await wait_until(lambda: any(r['status'] == 'skipped' for r in service.status()['recent']))
    assert service.status()['style']['messages'] == 1
    await service.stop()


async def test_revocation_clears_conversation_memory(tmp_path, registry):
    world, clock, model = FakeWorld(), Clock(), HistoryModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    await command(world, clock, 900, '/agent remember this')
    registry.revoke('helper')
    world.queue.put_nowait(event(clock, 901, '/agent hi', guid='h901'))
    await wait_until(lambda: service.status()['error'] == svc.ERR_REVOKED)
    assert service._conversation.text(clock()) == ''
    await service.stop()


async def test_draft_request_continues_across_texts_and_is_forgotten_on_disable(tmp_path, registry):
    from tests.test_imessage_drafts import DraftModel, DraftTools
    class Model(DraftModel):
        def availability(self):
            return {'available': True, 'reason': 'Available on this Mac.'}
    world, clock, model, gmail = FakeWorld(), Clock(), Model(), DraftTools()
    service = make_service(tmp_path, world, clock, registry=registry, model=model, gmail=gmail)
    await pair(service, world)
    await service.enable()
    await command(world, clock, 900, '/agent Draft a reply to Taylor')
    assert 'What should the reply say?' in world.sent[-1][1]
    await command(world, clock, 901, '/agent tell them Friday works')
    assert 'Draft saved' in world.sent[-1][1]
    assert gmail.created == [('helper', 'email-1', 'Friday works for me.')]

    await command(world, clock, 902, '/agent Draft a reply to Taylor')
    assert 'What should the reply say?' in world.sent[-1][1]
    await service.disable()
    await service.enable()
    await command(world, clock, 903, '/agent tell them Friday works')
    assert len(gmail.created) == 1
    await service.stop()


async def test_conversation_memory_is_bounded_and_expires(tmp_path, registry, monkeypatch):
    world, clock, model = FakeWorld(), Clock(), HistoryModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    for n in range(12):
        await command(world, clock, 900 + n, '/agent ' + 'x' * 500 + str(n))
    history = model.histories[-1]
    assert len(history) <= commands.CONVERSATION_LIMIT
    assert history.endswith('AgentGate: reply 11')
    assert history.startswith('User: ')
    clock.advance(commands.CONVERSATION_TTL.total_seconds() + 1)
    await command(world, clock, 950, '/agent later')
    assert model.histories[-1] == ''
    await service.stop()


async def test_disable_stops_pairing_as_well_as_the_loop(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await service.start_pairing('helper')
    status = await service.disable()
    assert live_tasks('_pair') == []
    assert status['pairing'] is None


async def test_enable_refuses_a_revoked_agent(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    registry.revoke('helper')
    status = await service.enable()
    assert status['enabled'] is False and status['running'] is False
    assert status['error'] == svc.ERR_REVOKED
    assert live_tasks('_run_loop') == []


async def test_pairing_view_reads_a_consistent_pairing_snapshot(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)

    class PairingThatFinishesOnRead(dict):
        def __getitem__(self, key):
            value = super().__getitem__(key)
            service._pairing = None  # Pairing completes on another task between two reads.
            return value

    service._pairing = PairingThatFinishesOnRead(code='AG-ABCDEF', expires_at=T0 + dt.timedelta(minutes=10))
    assert service._pairing_view()['code'] == 'AG-ABCDEF'


def test_backoff_resets_only_after_a_stream_stayed_healthy():
    connected = T0
    assert svc._next_failures(3, None, T0) == 4
    assert svc._next_failures(3, connected, connected + dt.timedelta(seconds=59)) == 4
    assert svc._next_failures(3, connected, connected + dt.timedelta(seconds=60)) == 1


@pytest.mark.parametrize('text', ['\n/agent hi', ' /agent hi', '\t/agent hi', '/agent\thi', '/agent\nhi',
                                  '/agent', '/agent   ', 'x/agent hi'])
def test_command_requires_exact_agent_prefix(text):
    event = {'chat_id': SELF_CHAT, 'is_group': False, 'is_from_me': True, 'text': text, 'guid': 'g', 'rowid': 1}
    assert svc.parse_command(event, SELF_CHAT) is None


def test_command_request_is_the_trimmed_remainder():
    event = {'chat_id': SELF_CHAT, 'is_group': False, 'is_from_me': True,
             'text': '/agent   check mail  ', 'guid': 'g', 'rowid': 1, 'date': T0}
    assert svc.parse_command(event, SELF_CHAT)[3] == 'check mail'


def test_prefix_repeated_on_each_line_of_one_text_is_not_part_of_the_request():
    text = '/agent Draft a reply\n/agent the AWS email from yesterday\n /agent tell them I sent the /agent form'
    event = {'chat_id': SELF_CHAT, 'is_group': False, 'is_from_me': True, 'text': text, 'guid': 'g', 'rowid': 1, 'date': T0}
    assert svc.parse_command(event, SELF_CHAT)[3] == (
        'Draft a reply\nthe AWS email from yesterday\ntell them I sent the /agent form')
    event['text'] = '/agent /agent help'
    assert svc.parse_command(event, SELF_CHAT)[3] == '/agent help'


@pytest.mark.parametrize('error_code', ['send_blocked', 'send_uncertain'])
async def test_poisoned_send_marks_failed_then_restarts_loop_at_tail(tmp_path, registry, error_code):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    world.send_error = MessagesBridgeError(error_code)
    world.send_attempts = 0
    world.queue.put_nowait(event(clock, 900, '/agent first', guid='cmd-1'))
    await wait_until(lambda: service.status()['recent'][:1] and service.status()['recent'][0]['status'] == 'failed')
    world.send_error = None
    await wait_until(lambda: world.subscriptions == [0, 900])
    world.queue.put_nowait(event(clock, 901, '/agent second', guid='cmd-2'))
    await wait_until(lambda: len(world.sent) == 2)
    assert world.send_attempts == 2
    assert world.sent[-1] == (SELF_CHAT, 'Summary')
    assert world.subscriptions == [0, 900]
    await service.stop()


async def test_stop_cancels_loop_and_pairing(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry)
    await pair(service, world)
    await service.enable()
    await service.start_pairing('helper')
    await service.stop()
    status = service.status()
    assert status['running'] is False and status['pairing'] is None


# --- rate limiter ----------------------------------------------------------

def test_command_limiter_hourly_cap_and_notice_once():
    limiter = svc.CommandLimiter()
    times = [T0 + dt.timedelta(milliseconds=i) for i in range(30)]
    assert all(limiter.admit(t) == 'accept' for t in times)
    assert limiter.admit(times[-1] + dt.timedelta(seconds=1)) == 'notify'
    assert limiter.admit(times[-1] + dt.timedelta(seconds=2)) == 'drop'
    assert limiter.admit(T0 + dt.timedelta(seconds=3601)) == 'accept'


def test_command_limiter_says_so_again_after_it_has_accepted_one():
    limiter = svc.CommandLimiter(1)
    assert limiter.admit(T0) == 'accept'
    assert limiter.admit(T0 + dt.timedelta(seconds=1)) == 'notify'
    assert limiter.admit(T0 + dt.timedelta(seconds=2)) == 'drop'
    assert limiter.admit(T0 + dt.timedelta(seconds=3600)) == 'accept'
    assert limiter.admit(T0 + dt.timedelta(seconds=3601)) == 'notify'


# --- model adapter ---------------------------------------------------------

class FakeApple:
    def __init__(self, plan=None, answer=None, availability=None):
        self._plan = plan
        self._answer = answer
        self._availability = availability

    def plan(self, prompt, history=''):
        return self._plan

    def answer(self, prompt, context, history='', style=''):
        return self._answer

    def availability(self):
        return self._availability


async def test_async_apple_model_unwraps_success_envelopes():
    data = {'action': 'chat', 'query': '', 'message_id': '', 'owner': '', 'repo': '', 'path': '', 'ref': ''}
    model = AsyncAppleModel(FakeApple(plan={'ok': True, 'data': data},
                                      answer={'ok': True, 'data': {'text': 'hi'}},
                                      availability={'ok': True, 'data': {'available': True, 'reason': 'ok'}}))
    assert await model.plan('p') == data
    assert await model.answer('p', 'ctx') == 'hi'
    assert model.availability() == {'available': True, 'reason': 'ok'}


async def test_async_apple_model_raises_on_failure_envelopes():
    model = AsyncAppleModel(FakeApple(plan={'ok': False, 'code': 'model_timeout', 'reason': 'slow'},
                                      answer={'ok': False, 'code': 'model_failed', 'reason': 'no'},
                                      availability={'ok': False, 'code': 'unsafe_helper', 'reason': 'missing'}))
    with pytest.raises(ModelError):
        await model.plan('p')
    with pytest.raises(ModelError):
        await model.answer('p', 'ctx')
    assert model.availability() == {'available': False, 'reason': 'missing'}


# --- approvals from iMessage -----------------------------------------------

GMAIL_RECEIVED = 'from 747284055721\tnamed unknown\tby gmailapi.google.com\twith HTTPREST;\tWed, 14 Oct 2026 10:00:01 -0700'
MIME_HEADERS = [['mime-version', '1.0'], ['content-type', 'text/plain; charset="utf-8"'],
                ['content-transfer-encoding', '7bit']]


def email_details(*, extra_headers=(), mime_headers=MIME_HEADERS, **changes):
    """A Gmail preview whose raw headers match its fields, as describe_message reports it."""
    value = {'draft_id': 'd1', 'from': [], 'to': ['bob@example.com'],
             'cc': ['carol@example.com'], 'bcc': [], 'subject': 'Quarterly numbers', 'date': '',
             'reply_to': [], 'content_type': 'text/plain',
             'parts': [{'type': 'text/plain', 'content': 'Hello team'}], 'attachments': [], 'sha256': 'abc',
             'strict_encoding': True}
    value.update(changes)
    if 'headers' not in changes:
        headers = [[key, address] for key in ('from', 'to', 'cc', 'bcc')
                   if isinstance(value[key], list) for address in value[key]]
        if value['subject']:
            headers.append(['subject', value['subject']])
        value['headers'] = headers + [list(h) for h in mime_headers] + [list(h) for h in extra_headers]
    return json.dumps(value)


EMAIL = email_details()
GITHUB = json.dumps({'owner': 'octo', 'repo': 'widgets', 'title': 'Crash on start', 'body': 'Steps follow'})
DASHBOARD_TEXT = 'AgentGate approval needed from helper: open the AgentGate dashboard to review it.'
TOO_LONG_TEXT = ('AgentGate approval needed from helper: too long to review by text '
                 '\u2014 open the AgentGate dashboard.')


def approval_texts(world):
    return [text for _chat, text in world.sent if text.startswith('AgentGate approval:')]


async def approvals_on(tmp_path, world, clock, registry, **kwargs):
    queue = ApprovalQueue()
    service = make_service(tmp_path, world, clock, registry=registry, approvals=queue, **kwargs)
    await pair(service, world)
    await service.enable_approvals()
    await service.enable()
    return service, queue


async def submit(queue, credential='gmail:send', details=EMAIL, agent='helper'):
    task = asyncio.create_task(queue.submit(agent, credential, details=details))
    await asyncio.sleep(0)  # Let the request reach the queue.
    return task


async def test_pending_email_is_announced_once_with_recipients_subject_and_body_preview(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    await asyncio.sleep(0.05)
    code = queue.get_pending().approval_code
    assert re.fullmatch(r'[0-9a-f]{6}', code)
    assert approval_texts(world) == [
        'AgentGate approval: helper wants gmail:send.\nCc: carol@example.com\nTo: bob@example.com\n'
        'Subject: "Quarterly numbers"\nBody:\n> Hello team\n'
        f'Reply "approve {code}" or "deny {code}".']
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


HIDDEN_EMAIL_CONTENT = {
    'long body': {'parts': [{'type': 'text/plain', 'content': 'a' * 300 + 'TAILMARK'}]},
    'html alternative': {'parts': [{'type': 'text/plain', 'content': 'Hello team'},
                                   {'type': 'text/html', 'content': '<p>TAILMARK</p>'}]},
    'html only': {'parts': [{'type': 'text/html', 'content': '<p>TAILMARK</p>'}]},
    'second plain part': {'parts': [{'type': 'text/plain', 'content': 'Hello team'},
                                    {'type': 'text/plain', 'content': 'TAILMARK'}]},
    'attachment': {'attachments': [{'filename': 'TAILMARK.pdf', 'type': 'application/pdf'}]},
    'reply-to': {'reply_to': ['TAILMARK@evil.example'], 'extra_headers': [('reply-to', 'TAILMARK@evil.example')]},
    'reply-to unknown': {'reply_to': None},
    'loose transfer encoding': {'strict_encoding': False, 'subject': 'Hi TAILMARK'},
    'transfer encoding unchecked': {'strict_encoding': None, 'subject': 'Hi TAILMARK'},
    'multipart message': {'content_type': 'multipart/mixed'},
    'structure unknown': {'content_type': None},
    'unlisted header': {'extra_headers': [('mail-followup-to', 'TAILMARK@evil.example')]},
    'headers unknown': {'headers': None},
    'header pair malformed': {'headers': [['to']]},
    'duplicate subject': {'extra_headers': [('subject', 'TAILMARK')]},
    'duplicate content type': {'extra_headers': [('content-type', 'text/html')]},
    'from display name': {'from': ['"TAILMARK" <me@example.com>'],
                          'extra_headers': [('from', '"TAILMARK" <me@example.com>')]},
    'date payload': {'extra_headers': [('date', 'TAILMARK')]},
    'address-like from name': {'from': ['bob@bank.example <TAILMARK@evil.example>']},
    'from name with comma': {'from': ['Doe, TAILMARK <me@example.com>']},
    'from name with comment': {'from': ['Me (TAILMARK) <me@example.com>']},
    'from name double space': {'from': ['Me  TAILMARK <me@example.com>']},
    'non-ascii from name': {'from': ['M\u0435 TAILMARK <me@example.com>']},
    'two from addresses': {'from': ['Me <me@example.com>, TAILMARK <x@evil.example>']},
    'two addresses in one from bracket': {'from': ['Me <me@example.com,TAILMARK@evil.example>']},
    'tab inside from bracket': {'from': ['Me <me@example.com\t>'], 'subject': 'Hi TAILMARK'},
    'custom message id': {'extra_headers': [('message-id', '<TAILMARK@evil.example>')]},
    'received from elsewhere': {'extra_headers': [('received', 'from TAILMARK.evil.example\tby mx.example.com;'
                                                               '\tWed, 14 Oct 2026 10:00:01 -0700')]},
    'received with a comment': {'extra_headers': [('received', 'from 747284055721 (TAILMARK)\tnamed unknown'
                                                               '\tby gmailapi.google.com\twith HTTPREST;'
                                                               '\tWed, 14 Oct 2026 10:00:01 -0700')]},
    'received date payload': {'extra_headers': [('received', 'from 747284055721\tnamed unknown'
                                                             '\tby gmailapi.google.com\twith HTTPREST;\tTAILMARK')]},
    'second received': {'extra_headers': [('received', GMAIL_RECEIVED), ('received', GMAIL_RECEIVED)]},
    'mime version comment': {'mime_headers': [['mime-version', '1.0 (TAILMARK)']] + MIME_HEADERS[1:]},
    'content type parameter': {'mime_headers': [MIME_HEADERS[0], ['content-type', 'text/plain; x-leak=TAILMARK'],
                                                MIME_HEADERS[2]]},
    'latin-1 charset': {'mime_headers': [MIME_HEADERS[0], ['content-type', 'text/plain; charset="iso-8859-1"'],
                                         MIME_HEADERS[2]], 'subject': 'Hi TAILMARK'},
    'odd transfer encoding': {'mime_headers': MIME_HEADERS[:2] + [['content-transfer-encoding', 'x-TAILMARK']]},
    'comment in raw to': {'headers': [['to', 'bob@example.com (TAILMARK)'], ['subject', 'Hi']] + MIME_HEADERS},
    'comment in raw date': {'extra_headers': [('date', 'Tue, 14 Oct 2026 10:00:00 -0700 (TAILMARK)')]},
    'encoded subject': {'headers': [['to', 'bob@example.com'], ['subject', '=?utf-8?q?TAILMARK?=']]
                        + MIME_HEADERS},
    'non-ascii address': {'to': ['b\u043eb@example.com'], 'subject': 'Hi TAILMARK'},
    'replacement characters': {'parts': [{'type': 'text/plain', 'content': 'Hi \ufffd\ufffd TAILMARK'}]},
    'right-to-left text': {'parts': [{'type': 'text/plain', 'content': 'Pay \u05d0 100.5 TAILMARK'}]},
    'display name': {'to': ['TAILMARK Builder <bob@example.com>']},
    'invisible in body': {'parts': [{'type': 'text/plain', 'content': 'Hi\u200bTAILMARK'}]},
    'grapheme joiner in body': {'parts': [{'type': 'text/plain', 'content': 'Hi\u034fTAILMARK'}]},
    'khitan filler in body': {'parts': [{'type': 'text/plain', 'content': 'Hi\U00016fe4TAILMARK'}]},
    'mongolian selector in body': {'parts': [{'type': 'text/plain', 'content': 'Hi\u180bTAILMARK'}]},
    'control in body': {'parts': [{'type': 'text/plain', 'content': 'Hi\x1bTAILMARK'}]},
    'lone carriage return': {'parts': [{'type': 'text/plain', 'content': 'Hi\rTAILMARK'}]},
    'tab in body': {'parts': [{'type': 'text/plain', 'content': 'Hi\tTAILMARK'}]},
    'trailing space': {'parts': [{'type': 'text/plain', 'content': 'Hi \nTAILMARK'}]},
    'double space': {'parts': [{'type': 'text/plain', 'content': 'Hi  TAILMARK'}]},
    'leading space': {'parts': [{'type': 'text/plain', 'content': ' Hi TAILMARK'}]},
    'no-break space': {'parts': [{'type': 'text/plain', 'content': 'Hi\u00a0TAILMARK'}]},
    'en space': {'parts': [{'type': 'text/plain', 'content': 'Hi\u2002TAILMARK'}]},
    'line separator': {'parts': [{'type': 'text/plain', 'content': 'Hi\u2028TAILMARK'}]},
    'many blank lines': {'parts': [{'type': 'text/plain', 'content': 'Hi\n\n\nTAILMARK'}]},
    'invisible in subject': {'subject': 'Hi\u2066TAILMARK'},
    'newline in subject': {'subject': 'Hi\nBody: TAILMARK'},
    'double space in subject': {'subject': 'Hi  TAILMARK'},
}


@pytest.mark.parametrize('case', sorted(HIDDEN_EMAIL_CONTENT))
async def test_email_with_content_the_text_cannot_show_gets_no_code(tmp_path, registry, case):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    changes = dict(HIDDEN_EMAIL_CONTENT[case])
    details = json.loads(email_details(**changes))
    for key in ('reply_to', 'content_type', 'headers', 'strict_encoding'):
        if key in changes and changes[key] is None:
            del details[key]
    task = await submit(queue, details=json.dumps(details))
    expected = TOO_LONG_TEXT if case == 'long body' else DASHBOARD_TEXT
    await wait_until(lambda: (SELF_CHAT, expected) in world.sent)
    assert approval_texts(world) == []
    assert all('TAILMARK' not in text for _chat, text in world.sent)
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 905, f'approve {code}', guid='hidden-1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_long_issue_body_gets_too_long_text_and_no_code(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    github = json.dumps({'owner': 'octo', 'repo': 'widgets', 'title': 'Crash', 'body': 'a' * 300 + 'TAILMARK'})
    task = await submit(queue, 'github:write', github)
    await wait_until(lambda: (SELF_CHAT, TOO_LONG_TEXT) in world.sent)
    assert approval_texts(world) == []
    assert all('TAILMARK' not in text for _chat, text in world.sent)
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_bcc_is_listed_first_even_with_many_to_addresses(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    to = [f'user{n}@example.com' for n in range(8)]
    task = await submit(queue, details=email_details(to=to, bcc=['hidden@example.com'], cc=[]))
    await wait_until(lambda: approval_texts(world))
    text = approval_texts(world)[0]
    assert text.index('Bcc: hidden@example.com') < text.index('To: user0@example.com')
    assert 'user7@example.com' in text
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_over_bound_email_gets_dashboard_text_and_no_code(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    to = [f'user{n:02}@example.com' for n in range(30)]
    task = await submit(queue, details=email_details(to=to, bcc=['hidden@example.com']))
    await wait_until(lambda: approval_texts(world) == [] and (SELF_CHAT, TOO_LONG_TEXT) in world.sent)
    assert approval_texts(world) == []
    assert 'approve' not in world.sent[-1][1] and 'hidden@example.com' not in world.sent[-1][1]
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='big-1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_email_body_is_shown_as_written_with_its_line_breaks(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    details = email_details(parts=[{'type': 'text/plain', 'content': 'Hi\r\n\r\nTo: boss@corp.com thanks\r\n'}])
    task = await submit(queue, details=details)
    await wait_until(lambda: approval_texts(world))
    assert 'Body:\n> Hi\n>\n> To: boss@corp.com thanks\nReply' in approval_texts(world)[0]
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('field', ['title', 'body'])
async def test_issue_with_invisible_characters_gets_dashboard_text(tmp_path, registry, field):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    issue = {'owner': 'octo', 'repo': 'widgets', 'title': 'Crash', 'body': 'Steps'}
    issue[field] += '\u200bTAILMARK'
    task = await submit(queue, 'github:write', json.dumps(issue))
    await wait_until(lambda: (SELF_CHAT, DASHBOARD_TEXT) in world.sent)
    assert approval_texts(world) == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('header', ['Alice <a@x.com> (c) <evil@z.com>', 'a@x.com" <evil@z.com>', 'a b@x.com', '', 'ali\u200bce@x.com', 'b\u202e@x.com'])
async def test_unverifiable_recipient_header_gets_dashboard_text_and_no_code(tmp_path, registry, header):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=email_details(to=[header]))
    await wait_until(lambda: (SELF_CHAT, DASHBOARD_TEXT) in world.sent)
    assert approval_texts(world) == []
    assert 'approve' not in world.sent[-1][1] and 'evil' not in world.sent[-1][1]
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 910, f'approve {code}', guid='hdr-1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_email_with_no_recipients_gets_dashboard_text_and_no_code(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=email_details(to=[], cc=[], bcc=[]))
    await wait_until(lambda: (SELF_CHAT, DASHBOARD_TEXT) in world.sent)
    assert approval_texts(world) == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_subject_is_quoted_so_it_cannot_forge_a_recipient_label(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=email_details(subject='x. To: boss@corp.com"'))
    await wait_until(lambda: approval_texts(world))
    text = approval_texts(world)[0]
    assert 'To: bob@example.com\nSubject: "x. To: boss@corp.com"\nBody:\n> Hello team\n' in text
    assert 'boss@corp.com' not in text.split('Subject:')[0]
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_github_title_is_quoted_and_inner_quotes_removed(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    github = json.dumps({'owner': 'octo', 'repo': 'widgets', 'title': 'Crash "on" start', 'body': 'Steps follow'})
    task = await submit(queue, 'github:write', github)
    await wait_until(lambda: approval_texts(world))
    assert 'Repo: octo/widgets\nTitle: "Crash on start"\nBody:\n> Steps follow\n' in approval_texts(world)[0]
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('owner, repo', [('octo cat', 'widgets'), ('octo', 'widgets: To: boss@corp.com'),
                                         ('octo', 'x' * 101), ('', 'widgets')])
async def test_github_names_outside_the_plain_pattern_get_dashboard_text_and_no_code(tmp_path, registry, owner, repo):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    details = json.dumps({'owner': owner, 'repo': repo, 'title': 'Crash on start', 'body': 'Steps follow'})
    task = await submit(queue, 'github:write', details)
    await wait_until(lambda: (SELF_CHAT, DASHBOARD_TEXT) in world.sent)
    assert approval_texts(world) == []
    assert 'approve' not in world.sent[-1][1] and 'boss' not in world.sent[-1][1]
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 920, f'approve {code}', guid='gh-name-1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_pending_github_issue_is_announced_with_repo_title_and_body_preview(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, 'github:write', GITHUB)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    assert approval_texts(world) == [
        'AgentGate approval: helper wants github:write.\nRepo: octo/widgets\nTitle: "Crash on start"\n'
        f'Body:\n> Steps follow\nReply "approve {code}" or "deny {code}".']
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_read_permission_is_announced_in_plain_words(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, 'gmail:read', None)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    assert approval_texts(world) == [
        f'AgentGate approval: helper wants to read Gmail.\nReply "approve {code}" or "deny {code}".']
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('credential,details', [
    ('policy.add:widgets', json.dumps({'rules': ['TOPSECRET']})),
    ('gmail:send', None),
    ('mystery:thing', None),
])
async def test_unsummarized_requests_get_dashboard_text_and_no_code(tmp_path, registry, credential, details):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, credential, details)
    await wait_until(lambda: (SELF_CHAT, DASHBOARD_TEXT) in world.sent)
    assert 'TOPSECRET' not in json.dumps(world.sent) and 'approve' not in world.sent[-1][1]
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='dash-1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_operator_requests_are_not_announced(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, agent='operator')
    await asyncio.sleep(0.05)
    assert approval_texts(world) == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('error_code,restarts', [('send_uncertain', True), ('send_blocked', True),
                                                 ('send_failed', False)])
async def test_announcement_send_errors_restart_only_on_restart_codes(tmp_path, registry, error_code, restarts):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    world.send_error = MessagesBridgeError(error_code)
    task = await submit(queue)
    if restarts:
        await wait_until(lambda: len(world.subscriptions) >= 2)
        assert service.status()['running'] is True
    else:
        await asyncio.sleep(0.05)
        assert world.subscriptions == [0]
    assert world.send_attempts >= 1 and service.status()['error'] in (None, svc.ERR_LOOP)
    world.send_error = None
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_failed_announcement_does_not_crash_loop_and_is_not_approvable(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    world.send_error = MessagesBridgeError('send_failed')
    task = await submit(queue)
    await asyncio.sleep(0.05)
    assert service.status()['running'] is True
    assert approval_texts(world) == []
    world.send_error = None
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='f1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('word,expected,reply', [('approve', True, 'Approved.'), ('deny', False, 'Denied.')])
async def test_approve_and_deny_resolve_the_notified_request(tmp_path, registry, word, expected, reply):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'{word} {code}', guid='r1'))
    assert await asyncio.wait_for(task, 2) is expected
    await wait_until(lambda: (SELF_CHAT, reply) in world.sent)
    await service.stop()


@pytest.mark.parametrize('word,expected,reply', [('approve', True, 'Approved.'), ('deny', False, 'Denied.')])
async def test_agent_prefixed_approval_reply_decides_and_is_not_chat(tmp_path, registry, word, expected, reply):
    world, clock, model = FakeWorld(), Clock(), FakeModel()
    service, queue = await approvals_on(tmp_path, world, clock, registry, model=model)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'/agent {word} {code}', guid='p1'))
    assert await asyncio.wait_for(task, 2) is expected
    await wait_until(lambda: (SELF_CHAT, reply) in world.sent)
    assert model.prompts == []
    await service.stop()


async def test_approval_reply_ignores_case_and_surrounding_whitespace(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'  APPROVE {code.upper()}  ', guid='r2'))
    assert await asyncio.wait_for(task, 2) is True
    await service.stop()


@pytest.mark.parametrize('text', ['approve {code} please', 'approve {code}x', 'approve', 'approve 12345',
                                  'maybe {code}', 'approve {code}\n{code}'])
async def test_malformed_approval_text_is_ignored(tmp_path, registry, text):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, text.format(code=code), guid='m1'))
    await asyncio.sleep(0.05)
    assert not task.done()
    assert [t for _chat, t in world.sent if t.startswith(('Approved', 'Denied', 'No pending'))] == []
    assert service.status()['recent'] == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_wrong_code_is_rejected_and_request_stays_pending(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    wrong = '000000' if code != '000000' else '111111'
    world.queue.put_nowait(event(clock, 900, f'approve {wrong}', guid='w1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_request_that_was_never_announced_cannot_be_approved(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, agent='operator')
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='u1'))
    await wait_until(lambda: (SELF_CHAT, svc.NO_MATCH_REPLY) in world.sent)
    assert not task.done()
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_duplicate_echo_resolves_and_replies_once(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='e1'))
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='e1'))
    assert await asyncio.wait_for(task, 2) is True
    await asyncio.sleep(0.05)
    assert [t for _chat, t in world.sent].count('Approved.') == 1
    await service.stop()


async def test_questions_never_use_up_an_approval_and_too_many_approvals_are_not_applied(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    service._limiter, service._approval_limiter = svc.CommandLimiter(1), svc.CommandLimiter(2)
    world.queue.put_nowait(event(clock, 898, '/agent first', guid='c0'))
    world.queue.put_nowait(event(clock, 899, '/agent second', guid='c1'))
    await wait_until(lambda: (SELF_CHAT, svc.RATE_NOTICE) in world.sent)
    tasks = [await submit(queue) for _ in range(3)]
    await wait_until(lambda: len(approval_texts(world)) == 3)
    for number, request in enumerate(queue.waiting()):  # all at once, as quick replies are
        world.queue.put_nowait(event(clock, 900 + number, f'approve {request.approval_code}', guid=f'rl{number}'))
    assert await asyncio.wait_for(asyncio.gather(*tasks[:2]), 2) == [True, True]
    await wait_until(lambda: [text for _chat, text in world.sent].count(svc.RATE_NOTICE) == 2)
    assert not tasks[2].done()
    queue.reject_agent_requests()
    assert await tasks[2] is False
    await service.stop()


async def test_turning_approvals_off_stops_the_texts_still_to_come(tmp_path, registry, monkeypatch):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    sending, release, send = asyncio.Event(), asyncio.Event(), FakeBridge.send_text

    async def slow_send(bridge, text):
        sending.set()
        await release.wait()
        return await send(bridge, text)
    monkeypatch.setattr(FakeBridge, 'send_text', slow_send)
    first = await submit(queue)
    await asyncio.wait_for(sending.wait(), 2)
    second = await submit(queue)
    await service.disable_approvals()
    release.set()
    await wait_until(lambda: approval_texts(world))
    await asyncio.sleep(0.1)
    assert len(approval_texts(world)) == 1
    await service.stop()
    for task in (first, second):
        task.cancel()
    await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.parametrize('turns', [0, 1, 2])
async def test_a_stop_as_a_request_arrives_still_stops(tmp_path, registry, monkeypatch, turns):
    monkeypatch.setattr(svc, 'APPROVAL_POLL_SECONDS', 5)
    # Python 3.11's asyncio.wait_for drops a cancellation that arrives as its wait ends.
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    announcing = asyncio.create_task(service._announce(FakeBridge(world, SELF_CHAT)))
    await asyncio.sleep(0.05)
    queue.arrived.set()
    for _ in range(turns):
        await asyncio.sleep(0)
    announcing.cancel()
    done, _ = await asyncio.wait({announcing}, timeout=1)
    await service.stop()
    assert done and announcing.cancelled()


async def test_a_new_request_is_texted_at_once(tmp_path, registry, monkeypatch):
    monkeypatch.setattr(svc, 'APPROVAL_POLL_SECONDS', 30)
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    await wait_until(lambda: service.status()['connected'])
    tasks = []
    for count in (1, 2, 4):
        while len(tasks) < count:
            tasks.append(await submit(queue))
        await wait_until(lambda: len(approval_texts(world)) == count)
    queue.reject_agent_requests()
    await asyncio.gather(*tasks)
    await service.stop()


async def test_an_answer_waits_for_the_text_that_says_it_is_coming(tmp_path, registry, monkeypatch):
    monkeypatch.setattr(svc, 'WORKING_AFTER_SECONDS', 0.02)
    sending = asyncio.Event()

    async def slow_send(bridge, text):
        sending.set()
        await asyncio.sleep(0.1)
        await bridge.send_text(text)
    world, clock, model = FakeWorld(), Clock(), SlowModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    monkeypatch.setattr(service, '_notify', slow_send)
    before = len(world.sent)
    world.queue.put_nowait(event(clock, 900, '/agent tell me a joke', guid='slow'))
    await asyncio.wait_for(sending.wait(), 2)
    model.release.set()
    await wait_until(lambda: len(world.sent) == before + 2)
    assert [text for _chat, text in world.sent[before:]] == ['Working on it…', 'Summary']
    await service.stop()


class SlowModel(FakeModel):
    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()

    async def answer(self, prompt, context, history='', style=''):
        await self.release.wait()
        return 'Summary'


async def test_a_restart_skips_the_commands_still_waiting(tmp_path, registry):
    world, clock, model = FakeWorld(), Clock(), SlowModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    world.send_error = MessagesBridgeError('send_blocked')
    for rowid in (900, 901, 902):
        world.queue.put_nowait(event(clock, rowid, '/agent tell me a joke', guid=f'cmd-{rowid}'))
    await wait_until(lambda: len(service.status()['recent']) == 3)
    model.release.set()
    await wait_until(lambda: world.subscriptions == [0, 902])
    assert sorted(item['status'] for item in service.status()['recent']) == ['failed', 'skipped', 'skipped']
    await service.stop()


@pytest.mark.parametrize('request_text,words', [('any unread email?', 'Checking your email…'), ('tell me a joke', 'Working on it…')])
async def test_a_slow_answer_is_announced_once_and_comes_after(tmp_path, registry, monkeypatch, request_text, words):
    monkeypatch.setattr(svc, 'WORKING_AFTER_SECONDS', 0.05)
    world, clock, model = FakeWorld(), Clock(), SlowModel()
    service = make_service(tmp_path, world, clock, registry=registry, model=model)
    await pair(service, world)
    await service.enable()
    before = len(world.sent)
    world.queue.put_nowait(event(clock, 900, f'/agent {request_text}', guid='slow'))
    await wait_until(lambda: len(world.sent) > before)
    await asyncio.sleep(0.15)
    model.release.set()
    await wait_until(lambda: len(world.sent) == before + 2)
    assert [text for _chat, text in world.sent[before:]] == [words, 'Summary']
    world.queue.put_nowait(event(clock, 901, '/agent and again', guid='quick'))
    await wait_until(lambda: len(world.sent) == before + 3)
    await asyncio.sleep(0.15)
    assert len(world.sent) == before + 3
    await service.stop()


async def test_disabled_approvals_send_nothing_and_ignore_replies(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    await service.disable_approvals()
    assert service.status()['running'] is True
    task = await submit(queue)
    await asyncio.sleep(0.05)
    assert approval_texts(world) == []
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='d1'))
    await asyncio.sleep(0.05)
    assert not task.done()
    assert [t for _chat, t in world.sent] == ['AgentGate paired.']
    assert service.status()['recent'] == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('how', ['stop', 'disable', 'unpair'])
async def test_stopping_the_loop_or_unpairing_stops_notifications(tmp_path, registry, how):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    await getattr(service, how)()
    task = await submit(queue)
    await asyncio.sleep(0.05)
    assert approval_texts(world) == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_halting_stops_notifications(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    world.database = 'db-2'
    world.crash_messages = 1
    await wait_until(lambda: service.status()['error'] == svc.ERR_STALE)
    task = await submit(queue)
    await asyncio.sleep(0.05)
    assert approval_texts(world) == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


class ApprovalGmail:
    """Gmail stand-in whose read waits on an approval, as an 'ask'-level read does."""

    def __init__(self, approvals):
        self._approvals = approvals

    async def execute(self, agent, resource, operation, *, identity_guard, **args):
        await self._approvals.submit(agent, resource)
        return {'ok': True, 'data': {'messages': []}}


class UnreadModel(FakeModel):
    async def plan(self, prompt, history=''):
        return {'action': 'gmail_unread'}


async def test_command_awaiting_approval_does_not_block_the_approve_reply(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    queue = ApprovalQueue()
    service = make_service(tmp_path, world, clock, registry=registry, approvals=queue,
                           gmail=ApprovalGmail(queue), model=UnreadModel())
    await pair(service, world)
    await service.enable_approvals()
    await service.enable()
    world.queue.put_nowait(event(clock, 900, '/agent check my mail', guid='cmd-1'))
    await wait_until(lambda: approval_texts(world))
    assert [t for _chat, t in world.sent if not t.startswith('AgentGate approval')] == ['AgentGate paired.']
    clock.advance(6)  # The command was accepted a moment ago; clear the reply's rate-limit spacing.
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 901, f'approve {code}', guid='ap-1'))
    await wait_until(lambda: (SELF_CHAT, 'Approved.') in world.sent and (SELF_CHAT, 'Summary') in world.sent)
    assert world.sent.index((SELF_CHAT, 'Approved.')) < world.sent.index((SELF_CHAT, 'Summary'))
    await service.stop()


async def test_approvals_setting_defaults_off_and_persists(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry, approvals=ApprovalQueue())
    assert service.status()['approvals'] is False
    await pair(service, world)
    assert json.loads(settings_path(tmp_path).read_text())['approvals'] is False
    assert (await service.enable_approvals())['approvals'] is True
    assert json.loads(settings_path(tmp_path).read_text()) == {
        'enabled': False, 'paired': {'chat_id': SELF_CHAT, 'agent_id': 'helper'}, 'halted': None,
        'approvals': True}
    restarted = make_service(tmp_path, world, clock, registry=registry, approvals=ApprovalQueue())
    assert restarted.status()['approvals'] is True
    await restarted.enable()
    assert json.loads(settings_path(tmp_path).read_text())['approvals'] is True
    await restarted.disable()
    assert json.loads(settings_path(tmp_path).read_text())['approvals'] is True
    assert (await restarted.disable_approvals())['approvals'] is False
    assert json.loads(settings_path(tmp_path).read_text())['approvals'] is False
    await service.stop()
    await restarted.stop()


async def test_enable_approvals_requires_pairing(tmp_path, registry):
    service = make_service(tmp_path, FakeWorld(), Clock(), registry=registry, approvals=ApprovalQueue())
    status = await service.enable_approvals()
    assert status['approvals'] is False and status['error'] == svc.ERR_NOT_PAIRED
    assert not settings_path(tmp_path).exists()


async def test_unpair_and_new_pairing_reset_approvals(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry, approvals=ApprovalQueue())
    await pair(service, world)
    await service.enable_approvals()
    code = (await service.start_pairing('helper'))['pairing']['code']
    world.history[SELF_CHAT] = [history_row(502, f'/agent pair {code}')]
    await wait_until(lambda: service.status()['paired'] and service.status()['pairing'] is None)
    assert json.loads(settings_path(tmp_path).read_text())['approvals'] is False
    await service.enable_approvals()
    assert (await service.unpair())['approvals'] is False
    assert json.loads(settings_path(tmp_path).read_text())['approvals'] is False


async def test_settings_without_approvals_key_load_as_off(tmp_path, registry):
    write_settings(tmp_path, {'enabled': False, 'paired': {'chat_id': SELF_CHAT, 'agent_id': 'helper'},
                              'halted': None})
    status = make_service(tmp_path, FakeWorld(), Clock(), registry=registry, approvals=ApprovalQueue()).status()
    assert status['paired'] is True and status['error'] is None and status['approvals'] is False


@pytest.mark.parametrize('value', ['yes', 1, None, [True], {'on': True}, 'true'])
async def test_invalid_approvals_value_is_off_and_keeps_file_readable(tmp_path, registry, value):
    write_settings(tmp_path, {'enabled': False, 'paired': {'chat_id': SELF_CHAT, 'agent_id': 'helper'},
                              'halted': None, 'approvals': value})
    status = make_service(tmp_path, FakeWorld(), Clock(), registry=registry, approvals=ApprovalQueue()).status()
    assert status['paired'] is True and status['error'] is None and status['approvals'] is False


async def test_approval_decisions_are_audited_as_operator_actions(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    audited = []

    class RecordingAudit:
        def log(self, **entry):
            audited.append(entry)

    service._audit = RecordingAudit()
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    world.queue.put_nowait(event(clock, 900, f'deny {code}', guid='a1'))
    assert await asyncio.wait_for(task, 2) is False
    await wait_until(lambda: audited)
    assert audited[0]['agent'] == 'operator'
    assert audited[0]['credential_requested'] == 'gmail:send'
    assert audited[0]['policy_matched'] == 'imessage-approval'
    assert audited[0]['decision'] == 'denied'
    await service.stop()


async def test_approval_reply_halts_when_the_agent_was_revoked(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    code = queue.get_pending().approval_code
    registry.revoke('helper')
    world.queue.put_nowait(event(clock, 900, f'approve {code}', guid='rv-1'))
    await wait_until(lambda: service.status()['error'] == svc.ERR_REVOKED)
    assert not task.done() and service.status()['running'] is False
    assert (SELF_CHAT, 'Approved.') not in world.sent
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_unpair_forgets_announced_requests(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    request_id = queue.get_pending().request_id
    assert request_id in service._delivered_requests
    await service.unpair()
    assert request_id not in service._delivered_requests and request_id not in service._attempted_requests
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_pairing_completion_forgets_announced_requests(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue)
    await wait_until(lambda: approval_texts(world))
    request_id = queue.get_pending().request_id
    service._delivered_requests.add('stale')
    service._complete_pairing(SELF_CHAT, 'helper', 'identity-2')
    assert request_id not in service._delivered_requests and 'stale' not in service._delivered_requests
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_approval_setting_changes_are_audited(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry, approvals=ApprovalQueue())
    audited = []

    class RecordingAudit:
        def log(self, **entry):
            audited.append(entry)

    service._audit = RecordingAudit()
    await pair(service, world)
    await service.enable_approvals()
    await service.disable_approvals()
    assert [(e['agent'], e['credential_requested'], e['decision']) for e in audited] == [
        ('operator', 'imessage:approvals-enable', 'completed'),
        ('operator', 'imessage:approvals-disable', 'completed')]
    await service.stop()


async def test_non_list_recipient_fields_do_not_crash_the_announcement(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=email_details(to='bob@example.com', cc={'x': 1}, bcc=None))
    await wait_until(lambda: (SELF_CHAT, DASHBOARD_TEXT) in world.sent)
    assert approval_texts(world) == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_draft_built_like_the_draft_tool_gets_a_code(tmp_path, registry):
    import base64
    from email.message import EmailMessage
    from broker.integrations.gmail import describe_message
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message['Subject'] = 'Quarterly numbers'
    message['Cc'] = 'carol@example.com'
    message['Date'] = 'Tue, 14 Oct 2026 10:00:00 -0700'
    message['Message-ID'] = '<CAB1x2y3_z-4=w@mail.gmail.com>'
    message.set_content('Hello team\nSee you Monday')
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=json.dumps({'draft_id': 'd1', **describe_message(raw)}))
    await wait_until(lambda: approval_texts(world))
    assert ('Cc: carol@example.com\nTo: bob@example.com\nSubject: "Quarterly numbers"\n'
            'Body:\n> Hello team\n> See you Monday\nReply') in approval_texts(world)[0]
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_draft_as_gmail_stores_it_gets_a_code(tmp_path, registry):
    # Gmail adds its own folded Received trace header to every draft created through the API.
    import base64
    from email.message import EmailMessage
    from broker.integrations.gmail import describe_message
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message['Subject'] = 'Quarterly numbers'
    message['Date'] = 'Tue, 14 Oct 2026 10:00:00 -0700'
    message['Message-ID'] = '<CAB1x2y3_z-4=w@mail.gmail.com>'
    message.set_content('Hello team')
    stored = (b'Received: from 747284055721\r\n\tnamed unknown\r\n\tby gmailapi.google.com\r\n'
              b'\twith HTTPREST;\r\n\tWed, 14 Oct 2026 10:00:01 -0700\r\n' + message.as_bytes())
    raw = base64.urlsafe_b64encode(stored).decode('ascii')
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=json.dumps({'draft_id': 'd1', **describe_message(raw)}))
    await wait_until(lambda: approval_texts(world))
    assert 'To: bob@example.com\nSubject: "Quarterly numbers"\nBody:\n> Hello team\nReply' in approval_texts(world)[0]
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_plain_from_display_name_is_shown_as_written(tmp_path, registry):
    # Gmail writes the account's display name into From on every draft.
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=email_details(**{'from': ["Jo O'Neil-Smith Jr. <me@example.com>"]}))
    await wait_until(lambda: approval_texts(world))
    assert "wants gmail:send.\nFrom: Jo O'Neil-Smith Jr. <me@example.com>\nCc:" in approval_texts(world)[0]
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_bare_from_address_is_shown(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    task = await submit(queue, details=email_details(**{'from': ['alias@example.com']}))
    await wait_until(lambda: approval_texts(world))
    assert 'wants gmail:send.\nFrom: alias@example.com\nCc:' in approval_texts(world)[0]
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('field', ['title', 'body'])
async def test_issue_text_must_be_plainly_laid_out(tmp_path, registry, field):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    issue = {'owner': 'octo', 'repo': 'widgets', 'title': 'Crash', 'body': 'Steps'}
    issue[field] += '\t\nTAILMARK' if field == 'body' else '\nBody: TAILMARK'
    task = await submit(queue, 'github:write', json.dumps(issue))
    await wait_until(lambda: (SELF_CHAT, DASHBOARD_TEXT) in world.sent)
    assert approval_texts(world) == []
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


async def test_disabling_assistant_invalidates_draft_guard_in_provider_worker(tmp_path, registry):
    from tests.test_imessage_drafts import DraftTools
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    writes = []
    class DraftingModel(FakeModel):
        async def plan(self, prompt, history=''):
            return {'action': 'gmail_reply_draft', 'query': 'from:taylor@example.test'}
        async def draft_reply(self, prompt, context):
            return {'body': 'Friday works.', 'clarification': ''}
    class WaitingDraftTools(DraftTools):
        async def create_reply_draft(self, agent, message_id, body, *, identity_guard):
            def dispatch():
                started.set()
                try:
                    assert release.wait(3)
                    if identity_guard():
                        writes.append(body)
                    return {'ok': True, 'data': {'id': 'draft-1', 'to': 'taylor@example.test', 'subject': 'Interview'}}
                finally:
                    done.set()
            return await asyncio.to_thread(dispatch)
    world, clock = FakeWorld(), Clock()
    service = make_service(tmp_path, world, clock, registry=registry, model=DraftingModel(), gmail=WaitingDraftTools())
    try:
        await pair(service, world)
        await service.enable()
        world.queue.put_nowait(event(clock, 900, '/agent Draft a reply to Taylor saying Friday works', guid='draft-cancel'))
        await wait_until(started.is_set)
        await service.disable()
        release.set()
        await wait_until(done.is_set)
        assert not writes
    finally:
        release.set()
        await service.stop()


async def test_a_later_request_can_be_approved_by_its_own_code(tmp_path, registry):
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    first = await submit(queue, 'gmail:read', None)
    second = await submit(queue, 'github:read', None)
    await wait_until(lambda: len(approval_texts(world)) == 2)
    code = queue.waiting()[1].approval_code
    world.queue.put_nowait(event(clock, 920, f'approve {code}', guid='later-1'))
    assert await second is True
    assert not first.done()
    queue.resolve(queue.get_pending(), False)
    await first
    await service.stop()


async def test_a_busy_agent_cannot_flood_the_phone(tmp_path, registry, monkeypatch):
    monkeypatch.setattr(svc, 'APPROVAL_ANNOUNCE_LIMIT', 2)
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    tasks = [await submit(queue, 'gmail:read', None) for _ in range(4)]
    await wait_until(lambda: len(approval_texts(world)) == 2)
    await asyncio.sleep(svc.APPROVAL_POLL_SECONDS * 4)
    assert len(approval_texts(world)) == 2
    queue.resolve(queue.get_pending(), False)
    await wait_until(lambda: len(approval_texts(world)) == 3)
    queue.reject_agent_requests()
    await asyncio.gather(*tasks)
    await service.stop()


# --- job summaries -------------------------------------------------------------------

def finish_job(jobs, title):
    jobs.finish('helper', jobs.start('helper', title, '')['job_id'], 'done', [], '')


def texts_any_time(monkeypatch):
    monkeypatch.setattr(svc, 'SUMMARY_SECONDS', 0.01)
    monkeypatch.setattr('broker.jobs.FIRST_HOUR', 0)
    monkeypatch.setattr('broker.jobs.LAST_HOUR', 24)


@pytest.mark.parametrize('error', [None, 'send_failed', 'send_uncertain'])
async def test_job_summaries_are_off_until_turned_on_and_each_is_sent_at_most_once(tmp_path, registry, monkeypatch, error):
    from broker.jobs import Jobs
    texts_any_time(monkeypatch)
    world, clock = FakeWorld(), Clock()
    jobs = Jobs(registry, clock)
    service = make_service(tmp_path, world, clock, registry=registry, jobs=jobs)
    assert (await service.enable_summaries())['error'] == svc.ERR_NOT_PAIRED
    await pair(service, world)
    await service.enable()
    finish_job(jobs, 'Before')
    await asyncio.sleep(0.05)
    texts = lambda: [text for _, text in world.sent if text.startswith('AgentGate: ')]
    assert texts() == []
    assert (await service.enable_summaries())['summaries'] is True
    await asyncio.sleep(0.05)
    assert texts() == []  # it finished before this was on
    if error:
        attempts, world.send_error = world.send_attempts, MessagesBridgeError(error)
    finish_job(jobs, 'After')
    if error:
        await wait_until(lambda: world.send_attempts > attempts)
        world.send_error = None
        await asyncio.sleep(0.1)
        assert texts() == [] and world.send_attempts == attempts + 1
    else:
        await wait_until(texts)
        await asyncio.sleep(0.05)
        assert len(texts()) == 1 and 'After' in texts()[0] and 'Before' not in texts()[0]
    assert (await service.disable_summaries())['summaries'] is False
    finish_job(jobs, 'Later')
    await asyncio.sleep(0.05)
    assert not any('Later' in text for text in texts())
    await service.unpair()
    assert service.status()['summaries'] is False
    await service.stop()


async def test_a_new_pairing_starts_without_job_summaries(tmp_path, registry):
    from broker.jobs import Jobs
    world, clock, jobs = FakeWorld(), Clock(), Jobs(registry)
    service = make_service(tmp_path, world, clock, registry=registry, jobs=jobs)
    await pair(service, world)
    assert (await service.enable_summaries())['summaries'] is True
    assert Jobs(registry).text_chat == SELF_CHAT  # a restart keeps it
    await service.unpair()
    assert Jobs(registry).text_chat is None
    await pair(service, world)
    assert service.status()['summaries'] is False
    # An older AgentGate refuses a settings file with a key it does not know.
    await service.enable_summaries()
    assert set(json.loads(settings_path(tmp_path).read_text())) == {'enabled', 'paired', 'halted', 'approvals'}
    await service.stop()


async def test_a_summary_and_a_request_never_hold_each_other_up_or_cut_each_other_off(tmp_path, registry, monkeypatch):
    from broker.jobs import Jobs
    texts_any_time(monkeypatch)
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    service._jobs = jobs = Jobs(registry, clock)
    await service.enable_summaries()
    sending, slow_summary, slow_request, bridge_send = asyncio.Event(), asyncio.Event(), asyncio.Event(), FakeBridge.send_text
    requests = []

    async def send_text(self, text):
        if text.startswith('AgentGate: '):
            sending.set()
            await slow_summary.wait()
            raise MessagesBridgeError('send_uncertain')
        requests.append(text)
        await slow_request.wait()
        return await bridge_send(self, text)
    monkeypatch.setattr(FakeBridge, 'send_text', send_text)
    finish_job(jobs, 'Night work')
    await asyncio.wait_for(sending.wait(), 3)
    task = await submit(queue, details=email_details())
    await wait_until(lambda: requests)  # while the summary is still being sent
    slow_summary.set()
    await asyncio.sleep(0.05)
    assert service.status()['connected'] is True  # the failed summary waits for the request before it restarts the helper
    slow_request.set()
    await wait_until(lambda: approval_texts(world))
    assert len(requests) == 1
    queue.resolve(queue.get_pending(), False)
    await task
    await service.stop()


@pytest.mark.parametrize('news', [True, False])
async def test_the_morning_brief_is_texted_once_and_only_with_news(tmp_path, registry, monkeypatch, news):
    from broker.jobs import Jobs
    texts_any_time(monkeypatch)
    monkeypatch.setattr('broker.jobs.BRIEF_UNTIL', 24)
    monkeypatch.setattr('broker.jobs.LAST_HOUR', 23)
    world, clock = FakeWorld(), Clock()
    jobs, queue = Jobs(registry, clock), ApprovalQueue()
    service = make_service(tmp_path, world, clock, registry=registry, approvals=queue, jobs=jobs)
    await pair(service, world)
    await service.enable_summaries()
    clock.now += dt.timedelta(days=1)
    waiting = [await submit(queue, agent='operator'), *([await submit(queue)] if news else [])]
    sent = []

    class Bridge:
        async def send_text(self, text):
            sent.append(text)
    for _ in range(2):
        await service._send_summary(Bridge())
    assert len(sent) == int(news) and all('Waiting for your approval: 1 request.' in text for text in sent)
    assert jobs.brief_day() is None
    for task in waiting:
        task.cancel()
    await service.stop()


async def summary_being_marked(tmp_path, registry, monkeypatch):
    """A service whose summary is stopped just while its jobs are being marked, and what lets it go on."""
    from broker.jobs import Jobs
    texts_any_time(monkeypatch)
    jobs, world = Jobs(registry, Clock()), FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry, jobs=jobs)
    await pair(service, world)
    await service.enable_summaries()
    finish_job(jobs, 'Night work')
    started, go_on, mark = threading.Event(), threading.Event(), jobs.mark_told

    def slow_mark(job_ids):
        started.set()
        go_on.wait(3)
        mark(job_ids)
    jobs.mark_told = slow_mark
    sent = []

    class Bridge:
        async def send_text(self, text):
            sent.append(text)
    sending = asyncio.create_task(service._send_summary(Bridge()))
    await wait_until(started.is_set)
    return service, jobs, sending, go_on, sent


@pytest.mark.parametrize('busy', [False, True])
async def test_a_summary_stopped_before_it_was_sent_is_still_to_come(tmp_path, registry, monkeypatch, busy):
    service, jobs, sending, go_on, sent = await summary_being_marked(tmp_path, registry, monkeypatch)
    open_file = jobs._open

    def locked(write=True):
        if write and go_on.is_set():
            raise sqlite3.OperationalError('database is locked')
        return open_file(write)
    if busy:
        taking_back = jobs.not_told

        def not_told(*arguments):
            jobs._open = locked
            taking_back(*arguments)
            jobs._open = open_file
        jobs.not_told = not_told
    sending.cancel()
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await sending
    assert sent == [] and jobs.next_summary() is not None
    await service.enable_summaries()  # on already, so it changes nothing
    assert jobs.next_summary() is not None
    await service.stop()


@pytest.mark.parametrize('on_again', [False, True])
async def test_a_summary_turned_off_at_the_last_moment_is_not_sent(tmp_path, registry, monkeypatch, on_again):
    service, jobs, sending, go_on, sent = await summary_being_marked(tmp_path, registry, monkeypatch)
    changing = asyncio.create_task(service.disable_summaries())
    await asyncio.sleep(0.02)
    go_on.set()
    await sending
    await changing
    if on_again:
        await service.enable_summaries()
    assert sent == [] and service.status()['summaries'] is on_again
    if on_again:
        assert jobs.next_summary() is None  # it finished before they were turned on
    await service.stop()


async def test_no_pairing_is_made_while_the_old_choice_cannot_be_cleared(tmp_path, registry, monkeypatch):
    from broker.jobs import Jobs
    world, jobs = FakeWorld(), Jobs(registry)
    service = make_service(tmp_path, world, Clock(), registry=registry, jobs=jobs)
    await pair(service, world)
    await service.enable_summaries()
    save = jobs.send_texts_to

    def locked(_chat_id):
        raise sqlite3.OperationalError('database is locked')
    jobs.send_texts_to = locked
    assert (await service.unpair())['paired'] is False
    with pytest.raises(AssertionError):
        await pair(service, world)
    assert service.status()['paired'] is False
    jobs.send_texts_to = save
    await service.cancel_pairing()
    await pair(service, world)
    assert service.status()['summaries'] is False and Jobs(registry).text_chat is None
    await service.stop()


@pytest.mark.parametrize('pause', ['next_summary', 'mark_told'])
async def test_a_job_that_finishes_after_summaries_are_on_again_keeps_its_text(tmp_path, registry, monkeypatch, pause):
    from broker.jobs import Jobs
    texts_any_time(monkeypatch)
    jobs, world = Jobs(registry, Clock()), FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry, jobs=jobs)
    await pair(service, world)
    await service.enable_summaries()
    finish_job(jobs, 'Before')
    started, go_on, real = threading.Event(), threading.Event(), getattr(jobs, pause)

    def paused(*arguments):
        started.set()
        go_on.wait(3)
        return real(*arguments)
    setattr(jobs, pause, paused)
    sent = []

    class Bridge:
        async def send_text(self, text):
            sent.append(text)
    sending = asyncio.create_task(service._send_summary(Bridge()))
    await wait_until(started.is_set)
    off = asyncio.create_task(service.disable_summaries())
    on = asyncio.create_task(service.enable_summaries())
    await asyncio.sleep(0.02)
    go_on.set()
    await asyncio.gather(sending, off, on)
    finish_job(jobs, 'After')
    assert sent == []
    await service._send_summary(Bridge())
    assert len(sent) == 1 and 'After' in sent[0] and 'Before' not in sent[0]
    await service._send_summary(Bridge())
    assert len(sent) == 1
    await service.stop()


async def test_turning_summaries_on_twice_loses_no_text(tmp_path, registry, monkeypatch):
    service, jobs, sending, go_on, sent = await summary_being_marked(tmp_path, registry, monkeypatch)
    again = asyncio.create_task(service.enable_summaries())  # from a second tab
    await asyncio.sleep(0.02)
    go_on.set()
    await asyncio.gather(sending, again)
    assert len(sent) == 1
    await service.stop()


async def test_a_switch_that_cannot_be_turned_off_loses_no_text(tmp_path, registry, monkeypatch):
    service, jobs, sending, go_on, sent = await summary_being_marked(tmp_path, registry, monkeypatch)

    def locked(_chat_id):
        raise sqlite3.OperationalError('database is locked')
    jobs.send_texts_to = locked
    off = asyncio.create_task(service.disable_summaries())
    await asyncio.sleep(0.02)
    go_on.set()
    await sending
    status = await off
    assert sent == [] and status['summaries'] is True and status['error'] == svc.ERR_SAVE
    assert jobs.next_summary() is not None
    await service.stop()


async def test_a_cancelled_pairing_cannot_turn_summaries_off_later(tmp_path, registry):
    from broker.jobs import Jobs
    world, jobs = FakeWorld(), Jobs(registry)
    service = make_service(tmp_path, world, Clock(), registry=registry, jobs=jobs)
    await pair(service, world)
    started, go_on, real, order = threading.Event(), threading.Event(), jobs.send_texts_to, []

    def slow(chat_id):
        if chat_id is None:
            started.set()
            go_on.wait(3)
        real(chat_id)
        order.append(chat_id)
    jobs.send_texts_to = slow
    clearing = asyncio.create_task(service._choose_text_chat(None))
    await wait_until(started.is_set)
    clearing.cancel()
    on = asyncio.create_task(service.enable_summaries())
    await asyncio.sleep(0.02)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await clearing
    assert (await on)['summaries'] is True
    assert order == [None, SELF_CHAT] and Jobs(registry).text_chat == SELF_CHAT
    await service.stop()


async def test_summaries_say_so_when_there_are_no_jobs_to_text(tmp_path, registry):
    world = FakeWorld()
    service = make_service(tmp_path, world, Clock(), registry=registry)
    await pair(service, world)
    status = await service.enable_summaries()
    assert status['summaries'] is False and status['error'] == 'jobs_unavailable'
    await service.stop()


async def test_a_choice_for_the_old_pairing_is_not_saved_for_the_new_one(tmp_path, registry):
    from broker.jobs import Jobs
    world, jobs = FakeWorld(), Jobs(registry)
    service = make_service(tmp_path, world, Clock(), registry=registry, jobs=jobs)
    await pair(service, world)
    started, go_on, real = threading.Event(), threading.Event(), jobs.send_texts_to

    def slow(chat_id):
        if chat_id is None:
            started.set()
            go_on.wait(3)
        real(chat_id)
    jobs.send_texts_to = slow
    pairing = asyncio.create_task(pair(service, world))
    await wait_until(started.is_set)
    late = asyncio.create_task(service.enable_summaries())
    await asyncio.sleep(0.02)
    go_on.set()
    await pairing
    assert (await late)['error'] == svc.ERR_SAVE
    assert service.status()['summaries'] is False and Jobs(registry).text_chat is None
    assert (await service.enable_summaries())['summaries'] is True
    await service.stop()


async def test_a_summary_that_night_overtakes_waits_for_the_morning(tmp_path, registry, monkeypatch):
    service, jobs, sending, go_on, sent = await summary_being_marked(tmp_path, registry, monkeypatch)
    jobs.daytime = lambda zone=None: False
    go_on.set()
    await sending
    assert sent == [] and jobs.next_summary() is None
    jobs.daytime = lambda zone=None: True
    assert jobs.next_summary() is not None
    await service.stop()


async def test_a_request_that_can_wait_is_not_texted_at_night(tmp_path, registry, monkeypatch):
    from broker.approval import Hold, holding
    world, clock = FakeWorld(), Clock()
    service, queue = await approvals_on(tmp_path, world, clock, registry)
    day = [False]
    monkeypatch.setattr(svc, 'daytime', lambda _now: day[0])

    async def held():
        holding.set(Hold('helper', 'job', clock() + dt.timedelta(days=36500)))
        return await queue.submit('helper', 'gmail:send', details=email_details())
    waiting = asyncio.create_task(held())
    await asyncio.sleep(0.05)
    assert queue.pending_count() == 1 and service._unannounced() is None
    other = await submit(queue, 'gmail:read', None)  # one that cannot wait still comes
    await wait_until(lambda: len(approval_texts(world)) == 1)
    queue.resolve(queue.get_pending(), False)
    await other
    day[0] = True
    queue.arrived.set()
    await wait_until(lambda: len(approval_texts(world)) == 2)
    queue.resolve(queue.get_pending(), False)
    assert await waiting is False
    await service.stop()


async def asked_by_text(tmp_path, registry, monkeypatch):
    from broker.jobs import Jobs, answer_code
    texts_any_time(monkeypatch)
    world, clock = FakeWorld(), Clock()
    jobs = Jobs(registry, clock)
    service = make_service(tmp_path, world, clock, registry=registry, jobs=jobs)
    await pair(service, world)
    await service.enable()
    await service.enable_summaries()
    job_id = jobs.start('helper', 'Paint it', '')['job_id']
    code = answer_code(jobs.ask('helper', job_id, 'Blue or red?', 'Blue')['question_id'])
    jobs.finish('helper', job_id, 'done', [], '')
    await wait_until(lambda: any(code in text for _, text in world.sent))
    return service, world, clock, jobs, code


async def test_a_question_is_answered_by_text(tmp_path, registry, monkeypatch):
    service, world, clock, jobs, code = await asked_by_text(tmp_path, registry, monkeypatch)
    answer = lambda: jobs.all()[0]['questions'][0]['answer']
    last = lambda: world.sent[-1][1]
    for rowid, text, reply in ((900, f'answer {code}', svc.NO_ANSWER_REPLY), (901, 'answer 000000 Red', 'No open question'),
                               (902, f'answer {code} ' + 'x' * 1001, 'The answer must be')):
        world.queue.put_nowait(event(clock, rowid, text, guid=f'answer-{rowid}'))
        await wait_until(lambda: last().startswith(reply))
    assert answer() is None
    world.queue.put_nowait(event(clock, 903, f'/agent Answer {code.upper()} Red,\nplease', guid='answer-903'))
    await wait_until(lambda: last() == 'Saved your answer for “Paint it”.')
    assert answer() == 'Red,\nplease'
    world.queue.put_nowait(event(clock, 904, f'answer {code} Blue', guid='answer-904'))
    await wait_until(lambda: last().startswith('No open question'))
    assert answer() == 'Red,\nplease'
    await service.stop()


async def test_answers_by_text_are_read_only_from_the_owner_while_job_texts_are_on(tmp_path, registry, monkeypatch):
    service, world, clock, jobs, code = await asked_by_text(tmp_path, registry, monkeypatch)
    sent = len(world.sent)
    world.queue.put_nowait({**event(clock, 900, f'answer {code} Red', guid='other'), 'is_from_me': False})
    await service.disable_summaries()
    world.queue.put_nowait(event(clock, 901, f'answer {code} Red', guid='off'))
    await asyncio.sleep(0.1)
    assert jobs.open_questions == 1 and len(world.sent) == sent
    await service.stop()


async def test_a_busy_jobs_file_holds_up_no_approval_and_the_owner_hears_of_it(tmp_path, registry, monkeypatch):
    import sqlite3
    import threading
    service, world, clock, jobs, code = await asked_by_text(tmp_path, registry, monkeypatch)
    queue = service._approvals = ApprovalQueue()
    await service.enable_approvals()
    entered, go_on = threading.Event(), threading.Event()

    def busy(*_):
        entered.set()
        go_on.wait(5)
        raise sqlite3.OperationalError('locked')
    monkeypatch.setattr(jobs, 'answer_by_code', busy)
    world.queue.put_nowait(event(clock, 900, f'answer {code} Red', guid='busy'))
    await asyncio.to_thread(entered.wait, 5)
    waiting = await submit(queue, 'github:read', None)
    queue.arrived.set()
    service._delivered_requests.add(queue.get_pending().request_id)
    world.queue.put_nowait(event(clock, 901, f'approve {queue.get_pending().approval_code}', guid='yes'))
    assert await asyncio.wait_for(waiting, 3) is True
    go_on.set()
    await wait_until(lambda: world.sent[-1][1] == svc.NOT_SAVED_REPLY)
    await service.stop()


async def test_an_answer_that_waited_is_not_saved_once_job_texts_are_off(tmp_path, registry, monkeypatch):
    import threading
    service, world, clock, jobs, code = await asked_by_text(tmp_path, registry, monkeypatch)
    entered, go_on, save = threading.Event(), threading.Event(), jobs.answer_by_code

    def slow(given, words):
        entered.set()
        go_on.wait(5)
        return save(given, words)
    monkeypatch.setattr(jobs, 'answer_by_code', slow)
    world.queue.put_nowait(event(clock, 900, 'answer 000000 Red', guid='first'))
    await asyncio.to_thread(entered.wait, 5)
    world.queue.put_nowait(event(clock, 901, f'answer {code} Red', guid='second'))
    await asyncio.sleep(0.05)
    off = asyncio.create_task(service.disable_summaries())
    await asyncio.sleep(0.05)
    go_on.set()
    assert (await off)['summaries'] is False
    await asyncio.sleep(0.1)
    assert jobs.open_questions == 1
    await service.stop()


@pytest.mark.parametrize('said', ['answer 3fa9c1 Red', ' Answer 3FA9C1: Red\nplease', 'answer 3fa9c1', 'approve 3fa9c1'])
def test_no_reply_of_its_own_can_read_back_as_the_owners_words(said):
    from broker.imessage_agent import FALLBACK_MESSAGE, _clean_reply
    assert _clean_reply(said) == FALLBACK_MESSAGE


@pytest.mark.parametrize('text, words', [
    ('answer 3fa9c1 Red', 'Red'), ('answer 3fa9c1: Red', 'Red'), ('Answer 3FA9C1,Red', 'Red'), ('answer 3fa9c1\nRed\nplease', 'Red\nplease'),
    ('answer 3fa9c1 ::1', '::1'), ('answer 3fa9c1 , or not', ', or not'), ('answer 3fa9c1', ''), ('answer 3fa9c1:', ''),
    ('/agent answer 3fa9c1 Red', 'Red'), ('answer 3fa9c12 Red', None), ('answer 3fa9c Red', None), ('answer me', None), ('please answer 3fa9c1 Red', None)])
def test_an_answer_keeps_its_own_words(text, words):
    from broker.imessage_commands import parse_answer, parse_command
    parsed = parse_answer(event(Clock(), 1, text, guid='g'), SELF_CHAT)
    assert (parsed and parsed[3:]) == (None if words is None else ('3fa9c1', words))
    assert parse_command(event(Clock(), 1, text, guid='g'), SELF_CHAT) is None


async def test_a_damaged_jobs_file_does_not_end_the_connection(tmp_path, registry, monkeypatch):
    service, world, clock, jobs, code = await asked_by_text(tmp_path, registry, monkeypatch)
    job_id = jobs.start('helper', 'Other', '')['job_id']
    jobs.ask('helper', job_id, 'Third?', '')
    with jobs._open() as conn:
        conn.execute("UPDATE job_questions SET id=x'00ff' WHERE job_id=?", (job_id,))
    world.queue.put_nowait(event(clock, 900, f'answer {code} Red', guid='damaged'))
    await wait_until(lambda: world.sent[-1][1] == svc.NOT_SAVED_REPLY)
    connection = service._announcing  # each connection makes its own
    jobs.finish('helper', job_id, 'done', [], '')  # a summary that cannot be written
    await asyncio.sleep(0.2)
    assert service.status()['connected'] is True and service.status()['error'] is None and service._announcing is connection
    await service.stop()


async def test_an_answer_sent_while_job_texts_were_off_does_not_count_when_it_comes_late(tmp_path, registry, monkeypatch):
    from broker.jobs import Jobs
    service, world, clock, jobs, code = await asked_by_text(tmp_path, registry, monkeypatch)
    await service.disable_summaries()
    clock.now += dt.timedelta(seconds=10)
    late = event(clock, 900, f'answer {code} Red', guid='late')
    clock.now += dt.timedelta(seconds=10)
    await service.enable_summaries()
    sent = len(world.sent)
    world.queue.put_nowait(late)
    await asyncio.sleep(0.1)
    assert jobs.open_questions == 1 and len(world.sent) == sent
    assert Jobs(registry, clock).texts_since == jobs.texts_since == clock.now  # a restart keeps it
    world.queue.put_nowait(event(clock, 901, f'answer {code} Blue', guid='now'))
    await wait_until(lambda: jobs.open_questions == 0)
    assert jobs.all()[0]['questions'][0]['answer'] == 'Blue'
    await service.stop()


async def test_a_busy_jobs_file_does_not_hold_up_the_next_connection(tmp_path, registry, monkeypatch):
    import threading
    service, world, clock, jobs, code = await asked_by_text(tmp_path, registry, monkeypatch)
    entered, go_on, save = threading.Event(), threading.Event(), jobs.answer_by_code

    def slow(given, words):
        entered.set()
        go_on.wait(5)
        return save(given, words)
    monkeypatch.setattr(jobs, 'answer_by_code', slow)
    monkeypatch.setattr(svc, 'RETRY_BASE_SECONDS', 0.01)
    world.queue.put_nowait(event(clock, 900, f'answer {code} Red', guid='slow'))
    await asyncio.to_thread(entered.wait, 5)
    connection = service._announcing
    world.queue.put_nowait(None)  # ends the connection
    await wait_until(lambda: service._announcing is not connection and service.status()['connected'])
    off = asyncio.create_task(service.disable_summaries())
    await asyncio.sleep(0.05)
    assert not off.done() and jobs.open_questions == 1  # the switch does wait for it
    go_on.set()
    await off
    assert jobs.open_questions == 0 and service._saving == set()
    await service.stop()
