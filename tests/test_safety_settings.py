"""Misspelled policy settings, keys that are never released, and a log that stays bounded."""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

import pytest
from fastmcp import Client

from broker import audit
from broker.audit import AuditLogger
from broker.integrations.api_proxy import WITHHOLD_NAME
from broker.main import build_broker
from broker.mcp_server import KEYS_WITHHELD, USE_API_REQUEST
from broker.policy_engine import PolicyEngine
from cli import commands
from tests.test_api_proxy import KEY, make
from tests.test_dashboard import dashboard
from tests.test_gmail import pending
from tests.test_main import _cfg

TYPO = '''policies:
  - name: work-hours
    agent: "*"
    credential: "*"
    access: read
    auto_approve: true
    time_windw: {start: "09:00", end: "17:00"}
  - name: weekdays
    agent: "*"
    credential: "*"
    managed_by: someone
    auto_approve: false
    time_window: {start: "09:00", end: "17:00", days: mon}
'''


def write(logger, name='key', decision='denied'):
    logger.log(agent='a', credential_requested=name, policy_matched='p', decision=decision, mode='auto', token_expiry=None)


def test_unknown_policy_settings_are_named(tmp_path):
    path = tmp_path / 'p.yaml'
    path.write_text(TYPO)
    first, second = PolicyEngine.from_file(str(path)).warnings()
    assert "'work-hours'" in first and "'time_windw'" in first and "did you mean 'time_window'?" in first
    assert "'weekdays'" in second and "'time_window.days'" in second


def test_shipped_policy_file_has_no_warnings():
    assert PolicyEngine.from_file('policies/policies.yaml').warnings() == []


def test_policy_validate_warns_but_accepts(tmp_path, capsys):
    config = _cfg(tmp_path)
    Path(config.policies_path).write_text(TYPO)
    assert commands.run(['policy-validate'], config=config) == 0
    shown = capsys.readouterr()
    assert 'policy file is valid' in shown.out and shown.err.count('WARNING:') == 2


@pytest.mark.asyncio
async def test_agent_cannot_propose_a_policy_with_an_ignored_setting(tmp_path):
    broker, _ = make(tmp_path)
    before = Path(broker.config.policies_path).read_text()
    result = await broker.add_policy({'name': 'n', 'agent': 'a', 'credential': 'c', 'auto_approve': True,
                                      'time_windows': {'start': '09:00', 'end': '10:00'}})
    assert not result['added'] and 'time_windows' in result['reason']
    assert not broker.approvals.waiting() and Path(broker.config.policies_path).read_text() == before


@pytest.mark.asyncio
async def test_app_and_agents_see_policy_warnings(tmp_path):
    async with dashboard(tmp_path) as (client, broker, service, tools, mcp, agent_token):
        assert (await client.get('/api/status')).json()['data']['policy_warnings'] == []
        Path(broker.config.policies_path).write_text(TYPO)
        broker.engine = PolicyEngine.from_file(broker.config.policies_path)
        assert len((await client.get('/api/status')).json()['data']['policy_warnings']) == 2
        async with Client(mcp) as agent:
            checked = (await agent.call_tool('policy.validate', {})).data
        assert checked['valid'] and len(checked['warnings']) == 2


@pytest.mark.asyncio
async def test_no_key_is_released_when_the_operator_withholds_them(tmp_path):
    broker, _ = make(tmp_path)
    broker.store.store('other-key', KEY)
    assert (await broker.request_credential('agent', 'other-key'))['value'] == KEY
    broker.api_links.set_withhold_all(True)
    assert (await broker.request_credential('agent', 'other-key'))['reason'] == KEYS_WITHHELD
    assert (await broker.request_credential('agent', 'my-key'))['reason'] == USE_API_REQUEST
    broker.set_mode('manual')
    refused = await broker.request_credential('agent', 'other-key')
    assert not refused['granted'] and refused['value'] is None
    # It survives a restart, and turning it off restores the policies' decision.
    reopened = build_broker(broker.config, 'pw')
    assert reopened.api_links.withhold_all
    reopened.api_links.set_withhold_all(False)
    reopened.api_links.set_withhold_all(False)
    assert WITHHOLD_NAME not in reopened.store.list_names()
    reopened.set_mode('auto')
    assert (await reopened.request_credential('agent', 'other-key'))['value'] == KEY


@pytest.mark.asyncio
async def test_operator_switches_key_release_in_the_app(tmp_path):
    async with dashboard(tmp_path) as (client, broker, service, tools, mcp, agent_token):
        broker.store.store('other-key', KEY)
        assert (await client.get('/api/api-keys')).json()['data']['withhold_all'] is False
        waiting = asyncio.create_task(broker.request_credential('agent', 'other-key'))
        await pending(broker)
        assert (await client.post('/api/api-keys-withhold', json={'withhold': True})).json()['ok']
        assert not (await waiting)['granted']
        assert (await client.get('/api/api-keys')).json()['data']['withhold_all'] is True
        assert (await client.post('/api/api-keys-withhold', json={'withhold': 'no'})).status_code == 400
        assert (await client.post('/api/api-keys-withhold', json={'withhold': False},
                                  headers={'Authorization': f'Bearer {agent_token}'})).status_code == 401
        assert broker.api_links.withhold_all
        newest = (await client.get('/api/activity')).json()['data']['activity'][0]
        assert (newest['credential_requested'], newest['policy_matched']) == ('api-key:all', 'withhold')


@pytest.mark.asyncio
async def test_key_approved_after_the_setting_changed_is_not_released(tmp_path):
    broker, _ = make(tmp_path)
    broker.store.store('other-key', KEY)
    broker.set_mode('manual')
    task = asyncio.create_task(broker.request_credential('agent', 'other-key'))
    request = await pending(broker)
    broker.api_links.set_withhold_all(True)
    broker.approvals.resolve(request, True)
    assert (await task)['reason'] == KEYS_WITHHELD


def test_log_rotates_and_keeps_a_fixed_number_of_files(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'MAX_BYTES', 300)
    monkeypatch.setattr(audit, 'KEEP', 3)
    logger = AuditLogger(str(tmp_path / 'audit.log'))
    for number in range(40):
        write(logger, f'key-{number}')
    assert sorted(path.name for path in tmp_path.iterdir()) == ['audit.log', 'audit.log.1', 'audit.log.2', 'audit.log.3', 'audit.log.lock']
    kept = [json.loads(line)['credential_requested'] for name in ('audit.log.3', 'audit.log.2', 'audit.log.1', 'audit.log')
            for line in (tmp_path / name).read_text().splitlines()]
    assert kept == [f'key-{number}' for number in range(40 - len(kept), 40)]
    assert all((path.stat().st_mode & 0o777) == 0o600 for path in tmp_path.iterdir())


def test_recent_entries_continue_into_the_previous_file(tmp_path, monkeypatch):
    logger = AuditLogger(str(tmp_path / 'audit.log'))
    assert logger.recent(5) == []
    for number in range(4):
        write(logger, f'key-{number}')
    monkeypatch.setattr(audit, 'MAX_BYTES', 1)
    write(logger, 'key-4')
    monkeypatch.undo()
    with open(tmp_path / 'audit.log', 'a') as stream:
        stream.write('half a rec')
    assert [row['credential_requested'] for row in logger.recent(3)] == ['key-4', 'key-3', 'key-2']


def test_failed_rotation_keeps_logging_and_discards_nothing(tmp_path, monkeypatch):
    logger = AuditLogger(str(tmp_path / 'audit.log'))
    (tmp_path / 'audit.log.1').write_text('older')
    write(logger, 'first')
    monkeypatch.setattr(audit, 'MAX_BYTES', 1)
    real = os.replace

    def replace(source, target):
        if source.endswith('audit.log'):
            raise OSError('busy')
        real(source, target)
    monkeypatch.setattr(audit.os, 'replace', replace)
    for number in range(15):
        write(logger, f'key-{number}')
    assert len((tmp_path / 'audit.log').read_text().splitlines()) == 16
    assert (tmp_path / 'audit.log.2').read_text() == 'older'


def test_times_are_utc(tmp_path):
    logger = AuditLogger(str(tmp_path / 'audit.log'))
    write(logger)
    assert re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', logger.recent(1)[0]['timestamp'])


def test_docker_requirements_are_exact_and_have_no_test_tools():
    lines = [line for line in Path('requirements.txt').read_text().splitlines() if re.match('[A-Za-z]', line)]
    assert lines and all('==' in line for line in lines)
    assert not any(line.startswith('pytest') for line in lines)


def test_two_brokers_sharing_a_log_lose_nothing(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(audit, 'MAX_BYTES', 2000)
    monkeypatch.setattr(audit, 'KEEP', 100)
    # Separate loggers share no thread lock, as in separate processes.
    loggers = [AuditLogger(str(tmp_path / 'audit.log')) for _ in range(4)]
    threads = [threading.Thread(target=lambda logger=logger, n=n: [write(logger, f'{n}-{i}') for i in range(100)])
               for n, logger in enumerate(loggers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    names = [json.loads(line)['credential_requested'] for path in tmp_path.iterdir() for line in path.read_text().splitlines()]
    assert len(names) == len(set(names)) == 400


def test_withholding_cannot_slip_between_the_check_and_the_read(tmp_path, monkeypatch):
    import threading
    broker, _ = make(tmp_path)
    broker.store.store('other-key', KEY)
    real, reading, order = broker.store.retrieve, threading.Event(), []

    def retrieve(name):
        reading.set()
        switch.join(0.3)
        order.append('read')
        return real(name)

    def withhold():
        reading.wait()
        broker.api_links.set_withhold_all(True)
        order.append('withheld')
    switch = threading.Thread(target=withhold)
    switch.start()
    monkeypatch.setattr(broker.store, 'retrieve', retrieve)
    assert broker._grant('agent', 'other-key', 'auto', 'p')['value'] == KEY
    switch.join()
    assert order == ['read', 'withheld']  # the switch did not take effect until the key was out
    assert broker._grant('agent', 'other-key', 'auto', 'p')['reason'] == KEYS_WITHHELD
