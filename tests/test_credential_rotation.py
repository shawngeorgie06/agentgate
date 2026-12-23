"""Replacing agent credentials and the master password without losing access or data."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from broker import agent_credentials
from broker.agent_registry import AgentRegistry, AgentRegistryError
from broker.config import ConfigError
from broker.credential_store import CredentialDecryptionError, CredentialStore
from broker.http_auth import create_token_file, read_token_file
from broker.main import build_broker, run as run_broker
from cli import commands
from tests.test_dashboard import dashboard
from tests.test_main import _cfg


def test_reissue_swaps_the_token_and_keeps_the_identity(tmp_path):
    registry = AgentRegistry(tmp_path / 'agents.sqlite3')
    old = registry.register('helper', ttl_hours=1)
    issued = []
    agent = registry.reissue('helper', 48, issued.append)
    assert registry.authenticate(old['token']) is None
    assert registry.authenticate(issued[0])['id'] == agent['id'] == 'helper'
    assert agent['created_at'] == old['agent']['created_at'] and agent['expires_at'] > old['agent']['expires_at']


def test_reissue_that_cannot_be_saved_changes_nothing(tmp_path):
    registry = AgentRegistry(tmp_path / 'agents.sqlite3')
    old = registry.register('helper')

    def fail(token):
        raise OSError('disk full')
    with pytest.raises(OSError):
        registry.reissue('helper', 48, fail)
    assert registry.authenticate(old['token'])['expires_at'] == old['agent']['expires_at']


def test_reissue_renews_expired_agents_but_never_revoked_or_unknown_ones(tmp_path):
    registry = AgentRegistry(tmp_path / 'agents.sqlite3')
    registry.register('late')
    conn = registry._connect()
    conn.execute("UPDATE agents SET expires_at='2020-01-01T00:00:00Z'")
    conn.close()
    assert registry.reissue('late', 1, lambda token: None)['status'] == 'active'
    registry.revoke('late')
    for name in ('late', 'missing'):
        with pytest.raises(AgentRegistryError):
            registry.reissue(name, 1, lambda token: pytest.fail('must not be saved'))


@pytest.mark.asyncio
async def test_app_replaces_a_credential_and_cancels_only_that_agents_requests(tmp_path):
    async with dashboard(tmp_path) as (client, broker, *_):
        registry = broker.agent_registry = AgentRegistry(tmp_path / 'agents.sqlite3')
        path = Path((await client.post('/api/agent-register', json={'name': 'helper'})).json()['data']['credential_path'])
        old = read_token_file(str(path))
        mine = asyncio.create_task(broker.approvals.submit('helper', 'k'))
        other = asyncio.create_task(broker.approvals.submit('other', 'k'))
        await asyncio.sleep(0)
        response = await client.post('/api/agent-reissue', json={'id': 'helper', 'ttl_hours': 24})
        new = read_token_file(str(path))
        assert response.json()['data']['credential_path'] == str(path)
        assert new not in response.text and new not in Path(broker.config.logs_path).read_text()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert registry.authenticate(old) is None and registry.authenticate(new)
        assert await mine is False and not other.done()
        broker.approvals.reject_agent_requests()
        await other
        for body in ({'id': 'helper', 'ttl_hours': 0}, {'id': '../x'}, {'id': 'missing'}):
            assert (await client.post('/api/agent-reissue', json=body)).status_code == 400
        assert list(path.parent.iterdir()) == [path]


@pytest.mark.asyncio
async def test_failed_save_keeps_the_current_credential(tmp_path, monkeypatch):
    async with dashboard(tmp_path) as (client, broker, *_):
        registry = broker.agent_registry = AgentRegistry(tmp_path / 'agents.sqlite3')
        old = registry.register('helper')['token']

        def fail(*args, **kwargs):
            raise OSError('disk full')
        monkeypatch.setattr(agent_credentials, 'replace', fail)
        response = await client.post('/api/agent-reissue', json={'id': 'helper'})
        assert response.status_code == 400 and 'still works' in response.json()['reason']
        assert registry.authenticate(old)
        assert json.loads(Path(broker.config.logs_path).read_text().splitlines()[-1])['decision'] == 'failed'


@pytest.mark.asyncio
async def test_bootstrap_agent_keeps_its_token_file_so_the_broker_can_restart(tmp_path):
    token_file = tmp_path / 'elsewhere' / 'mcp-token'
    create_token_file(str(token_file))
    async with dashboard(tmp_path) as (client, broker, *_):
        registry = broker.agent_registry = AgentRegistry(tmp_path / 'agents.sqlite3')
        old = read_token_file(str(token_file))
        registry.import_token('agentgate-local', old)
        broker.bootstrap_credential = ('agentgate-local', token_file)
        assert (await client.post('/api/agent-reissue', json={'id': 'agentgate-local'})).json()['ok']
        new = read_token_file(str(token_file))
        assert new != old and registry.authenticate(new) and not registry.authenticate(old)
        # What startup does with the same file.
        assert registry.import_token('agentgate-local', new)['status'] == 'active'


@pytest.mark.asyncio
async def test_mismatched_bootstrap_token_is_a_clear_startup_error(tmp_path):
    token_file = tmp_path / 'mcp-token'
    create_token_file(str(token_file))
    config = _cfg(tmp_path)
    AgentRegistry(tmp_path / 'agents.sqlite3').register('agentgate-local')
    config = dataclasses.replace(config, agents_path=str(tmp_path / 'agents.sqlite3'), master_password='pw',
                                 escalation_timeout_seconds=1)
    with pytest.raises(ConfigError, match='Could not enroll'):
        await run_broker(config, http=True, token_file=str(token_file))


# --- master password --------------------------------------------------------

def test_password_change_reencrypts_everything_with_a_new_salt(tmp_path):
    path = tmp_path / 'credentials.json'
    store = CredentialStore(str(path), 'old password')
    store.update({'a': 'one', 'b': 'zwei \u00fc'})
    before = json.loads(path.read_text())
    store.change_password('new password')
    store.store('c', 'three')  # the open store keeps working
    after = json.loads(path.read_text())
    assert after['salt'] != before['salt']
    fresh = CredentialStore(str(path), 'new password')
    assert {name: fresh.retrieve(name) for name in fresh.list_names()} == {'a': 'one', 'b': 'zwei \u00fc', 'c': 'three'}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(CredentialDecryptionError):
        CredentialStore(str(path), 'old password').verify()


def test_unreadable_reencryption_leaves_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / 'credentials.json'
    store = CredentialStore(str(path), 'old password')
    store.store('a', 'one')
    before = path.read_bytes()
    original = CredentialStore.retrieve
    # Only the read-back store has a different path.
    monkeypatch.setattr(CredentialStore, 'retrieve',
                        lambda self, name: original(self, name) if self._path == str(path) else 'damaged')
    with pytest.raises(CredentialDecryptionError):
        store.change_password('new password')
    assert path.read_bytes() == before and store.retrieve('a') == 'one'
    assert list(tmp_path.iterdir()) == [path]


def answers(monkeypatch, *values, tty=True):
    remaining = iter(values)
    monkeypatch.setattr('sys.stdin', SimpleNamespace(isatty=lambda: tty, readline=lambda: next(remaining) + '\n'))
    monkeypatch.setattr(commands.getpass, 'getpass', lambda prompt: next(remaining))


def test_password_change_command(tmp_path, monkeypatch, capsys):
    config = _cfg(tmp_path)
    assert commands.run(['password-change'], config=config, master_password='first-secret') == 1
    CredentialStore(config.credentials_path, 'first-secret').store('a', 'one')
    before = Path(config.credentials_path).read_bytes()
    for current, typed in (('wrong', ()), ('first-secret', ('second-secret', 'typo')), ('first-secret', ('short', 'short'))):
        answers(monkeypatch, *typed)
        assert commands.run(['password-change'], config=config, master_password=current) == 1
    assert Path(config.credentials_path).read_bytes() == before
    answers(monkeypatch, 'second-secret', 'second-secret')
    assert commands.run(['password-change'], config=config, master_password='first-secret') == 0
    assert build_broker(config, 'second-secret').store.retrieve('a') == 'one'
    answers(monkeypatch, 'third-secret', tty=False)
    assert commands.run(['password-change'], config=config, master_password='second-secret') == 0
    assert build_broker(config, 'third-secret').store.retrieve('a') == 'one'
    shown = ''.join(capsys.readouterr())
    assert not any(secret in shown for secret in ('first-secret', 'second-secret', 'third-secret'))
