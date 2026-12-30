"""Regression tests for the hardening pass: fail-safe parsing, vault safety, retries, and operator records."""
from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from broker import state
from broker.approval import MAX_PENDING_PER_AGENT, ApprovalQueue, ApprovalQueueFull
from broker.attempts import AttemptLedger
from broker.audit import AuditLogger
from broker.calendar_tools import CalendarTools
from broker.connections import ACCOUNT_NAME, CalendarConnection, GmailConnection
from broker.credential_store import CredentialStore
from broker.github_tools import GitHubTools
from broker.gmail_tools import GmailTools
from broker.imessage_approval_text import announcement
from broker.integrations.calendar import event_body, http_error
from broker.integrations.gmail import INTERNAL_PREFIX, TOKEN_NAME, Gmail, GmailError, GmailSetupError
from broker.main import build_broker
from broker.policy_engine import PolicyEngine, PolicyError
from broker.process_lock import CredentialProcessLock
from cli import commands
from tests.test_dashboard import dashboard
from tests.test_gmail import make_tools, pending
from tests.test_main import _cfg


def rows(broker):
    return [json.loads(line) for line in Path(broker.config.logs_path).read_text().splitlines()]


# --- configuration mistakes never widen access ------------------------------

@pytest.mark.parametrize('field,value', [('auto_approve', '"false"'), ('auto_approve', '1'), ('escalate', '"no"'),
                                         ('agent', '[a]'), ('credential', '""'), ('name', '7')])
def test_policy_values_of_the_wrong_type_are_rejected(tmp_path, field, value):
    rule = {'name': 'r', 'agent': '"*"', 'credential': '"*"', 'auto_approve': 'false', field: value}
    path = tmp_path / 'p.yaml'
    path.write_text('policies:\n  - ' + '\n    '.join(f'{key}: {text}' for key, text in rule.items()) + '\n')
    with pytest.raises(PolicyError, match=field):
        PolicyEngine.from_file(str(path))


@pytest.mark.parametrize('content', ['{"mo', '{}', '[]', '{"mode": "MANUAL"}', '{"mode": "off"}', '{"mode": []}'])
def test_damaged_mode_file_asks_instead_of_granting(tmp_path, content):
    path = tmp_path / 'mode.json'
    path.write_text(content)
    assert state.read_mode(str(path)) == 'manual'
    assert state.toggle_mode(str(path)) == 'auto'  # the operator can still recover from the app


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['', 'x' * 257, 'key\u202etxt', 'key\napproved'])
async def test_unprintable_or_oversized_credential_names_never_reach_the_operator(tmp_path, name):
    broker = build_broker(_cfg(tmp_path), 'pw')
    result = await asyncio.wait_for(broker.request_credential('agent', name), 1)
    assert result['granted'] is False
    assert rows(broker)[-1]['credential_requested'] == 'invalid-name'


# --- vault ------------------------------------------------------------------

def test_cli_refuses_a_wrong_password_instead_of_corrupting_the_vault(tmp_path, monkeypatch, capsys):
    config = _cfg(tmp_path)
    monkeypatch.setenv('AGENTGATE_CRED_VALUE', 'value')
    assert commands.run(['cred-store', 'first'], config=config, master_password='right') == 0
    before = Path(config.credentials_path).read_bytes()
    for command in (['cred-store', 'second'], ['cred-delete', 'first'], ['gmail-disconnect'], ['cred-list']):
        assert commands.run(command, config=config, master_password='typo') == 1
    assert 'master password' in capsys.readouterr().err
    assert Path(config.credentials_path).read_bytes() == before
    assert CredentialStore(config.credentials_path, 'right').list_names() == ['first']


def test_cli_does_not_edit_the_vault_of_a_running_broker(tmp_path, monkeypatch, capsys):
    config = _cfg(tmp_path)
    monkeypatch.setenv('AGENTGATE_CRED_VALUE', 'value')
    with CredentialProcessLock(str(Path(config.credentials_path).resolve()) + '.broker.lock'):
        assert commands.run(['cred-store', 'key'], config=config, master_password='pw') == 1
        assert 'Stop the broker' in capsys.readouterr().err
    assert commands.run(['cred-store', 'key'], config=config, master_password='pw') == 0


def test_cred_store_rejects_empty_values_and_reserved_names(tmp_path, monkeypatch):
    config = _cfg(tmp_path)
    monkeypatch.delenv('AGENTGATE_CRED_VALUE', raising=False)
    monkeypatch.setattr('sys.stdin', SimpleNamespace(isatty=lambda: False, readline=lambda: '\n'))
    assert commands.run(['cred-store', 'key'], config=config, master_password='pw') == 1
    monkeypatch.setenv('AGENTGATE_CRED_VALUE', 'value')
    for name in (TOKEN_NAME, 'gmail:send', 'policy.add:x'):
        assert commands.run(['cred-store', name], config=config, master_password='pw') == 1
    assert CredentialStore(config.credentials_path, 'pw').list_names() == []


def test_cred_store_does_not_echo_a_typed_value(tmp_path, monkeypatch):
    config = _cfg(tmp_path)
    monkeypatch.delenv('AGENTGATE_CRED_VALUE', raising=False)
    monkeypatch.setattr('sys.stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(commands.getpass, 'getpass', lambda prompt: 'typed-secret')
    assert commands.run(['cred-store', 'key'], config=config, master_password='pw') == 0
    assert CredentialStore(config.credentials_path, 'pw').retrieve('key') == 'typed-secret'


def test_gmail_disconnect_also_forgets_the_account(tmp_path):
    config = _cfg(tmp_path)
    CredentialStore(config.credentials_path, 'pw').update({TOKEN_NAME: 't', ACCOUNT_NAME: '{}'})
    assert commands.run(['gmail-disconnect'], config=config, master_password='pw') == 0
    assert CredentialStore(config.credentials_path, 'pw').list_names() == []


def test_process_lock_creates_a_missing_private_directory(tmp_path):
    with CredentialProcessLock(tmp_path / 'new' / 'store.lock'):
        assert stat.S_IMODE((tmp_path / 'new').stat().st_mode) == 0o700


def test_audit_log_is_created_private(tmp_path):
    path = tmp_path / 'audit.log'
    AuditLogger(str(path)).log(agent='a', credential_requested='k', policy_matched='p', decision='denied',
                               mode='auto', token_expiry=None)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# --- attempts ---------------------------------------------------------------

class FlakyStore:
    def __init__(self):
        self.values, self.broken = {}, False

    def retrieve(self, name):
        return self.values[name]

    def store(self, name, value):
        if self.broken:
            raise OSError('disk full')
        self.values[name] = value


def test_attempt_ledger_publishes_only_after_persisting():
    store = FlakyStore()
    ledger = AttemptLedger(store, 'attempts')
    store.broken = True
    with pytest.raises(OSError):
        ledger.add('one')
    assert 'one' not in ledger
    store.broken = False
    assert ledger.add('one') is True
    assert ledger.add('one') is False
    assert 'one' in AttemptLedger(store, 'attempts')
    ledger.discard('one')
    assert list(AttemptLedger(store, 'attempts')) == []


def test_unreadable_attempt_record_is_refused_not_reset():
    store = FlakyStore()
    store.values['attempts'] = '{"not": "a list"}'
    with pytest.raises(ValueError, match='not readable'):
        AttemptLedger(store, 'attempts')


class WriteProvider:
    """Stands in for GitHub or Calendar and dispatches once its guard passes."""
    _connection_generation = 0

    def __init__(self):
        self.posts = 0

    def call(self, operation, *, before_dispatch, **arguments):
        before_dispatch()
        self.posts += 1
        return {'id': 'created'}


@pytest.mark.asyncio
@pytest.mark.parametrize('service', ['github', 'calendar'])
async def test_storage_failure_before_dispatch_does_not_burn_the_request_id(tmp_path, monkeypatch, service):
    broker = build_broker(_cfg(tmp_path), 'pw')
    provider = WriteProvider()
    if service == 'github':
        tools = GitHubTools(broker, provider)

        def create():
            return tools.create_issue('agent', owner='o', repo='r', title='T', request_id='request-1234567890')
    else:
        broker.store.store(INTERNAL_PREFIX + 'calendar-account', '{"email":"me@example.test"}')
        tools = CalendarTools(broker, provider)

        def create():
            return tools.create_event('agent', summary='S', start='2026-01-01', end='2026-01-02',
                                      request_id='request-1234567890')
    working = broker.store.store

    def fail(name, value):
        raise OSError('disk full')

    async def approved():
        task = asyncio.create_task(create())
        broker.approvals.resolve(await pending(broker), True)
        return await task
    monkeypatch.setattr(broker.store, 'store', fail)
    first = await approved()
    assert first['ok'] is False and 'uncertain' not in first['reason'] and provider.posts == 0
    monkeypatch.setattr(broker.store, 'store', working)
    assert (await approved())['ok'] is True
    assert (await create())['ok'] is False
    assert provider.posts == 1


@pytest.mark.asyncio
async def test_gmail_failure_before_dispatch_leaves_the_draft_sendable(tmp_path, monkeypatch):
    from broker.integrations import gmail as module
    broker, service, _, _ = make_tools(tmp_path)
    gmail = Gmail(broker.store)
    gmail._credentials, gmail._service = SimpleNamespace(token='t', valid=True), service
    tools, posts, offline = GmailTools(broker, gmail), [], True

    def refresh():
        if offline:
            raise OSError('offline')
    gmail._refresh = refresh
    monkeypatch.setattr(module.requests, 'post', lambda *a, **k: posts.append(a) or SimpleNamespace(
        status_code=200, json=lambda: {'id': 'sent'}))

    async def approved():
        task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
        broker.approvals.resolve(await pending(broker), True)
        return await task
    first = await approved()
    assert first['ok'] is False and 'Nothing was sent' in first['reason'] and not posts
    offline = False
    assert (await approved())['ok'] is True
    assert (await tools.send_draft('local-agent', 'draft-1'))['ok'] is False
    assert len(posts) == 1


@pytest.mark.asyncio
async def test_a_waiting_agent_send_does_not_block_another_send(tmp_path):
    broker, service, _, tools = make_tools(tmp_path)
    agent = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    await pending(broker)
    owner = asyncio.create_task(tools.send_draft('operator', 'draft-2', trusted_operator=True))
    async with asyncio.timeout(3):
        while broker.approvals.pending_count() < 2:
            await asyncio.sleep(0.01)
    repeat = await tools.send_draft('operator', 'draft-1', trusted_operator=True)
    assert 'in progress' in repeat['reason']
    for _ in range(2):
        broker.approvals.resolve(broker.approvals.get_pending(), True)
    assert (await agent)['ok'] and (await owner)['ok']
    assert len([call for call in service.calls if call[1] == 'send']) == 2


@pytest.mark.asyncio
async def test_unexpected_gmail_failure_is_audited_without_details(tmp_path):
    broker, _, gmail, tools = make_tools(tmp_path)

    def broken(*args, **kwargs):
        raise KeyError('secret-detail')
    gmail.call = broken
    result = await tools.execute('local-agent', 'gmail:read', 'read', message_id='m')
    assert result == {'ok': False, 'reason': 'Gmail operation failed.'}
    assert rows(broker)[-1]['decision'] == 'failed'


@pytest.mark.asyncio
@pytest.mark.parametrize('fields', [{'title': 'two\nlines'}, {'owner': '../x'}, {'title': ' '}])
async def test_impossible_issue_is_refused_before_asking_the_operator(tmp_path, fields):
    broker = build_broker(_cfg(tmp_path), 'pw')
    issue = {'owner': 'o', 'repo': 'r', 'title': 'T', 'request_id': 'request-1234567890', **fields}
    result = await asyncio.wait_for(GitHubTools(broker, WriteProvider()).create_issue('agent', **issue), 1)
    assert result['ok'] is False
    assert broker.escalated_requests == 0


# --- approvals --------------------------------------------------------------

@pytest.mark.asyncio
async def test_one_agent_cannot_flood_the_queue():
    queue = ApprovalQueue()
    tasks = [asyncio.create_task(queue.submit('noisy', 'k')) for _ in range(MAX_PENDING_PER_AGENT)]
    await asyncio.sleep(0)
    with pytest.raises(ApprovalQueueFull):
        await queue.submit('noisy', 'k')
    other = asyncio.create_task(queue.submit('quiet', 'k', timeout=60))
    await asyncio.sleep(0)
    assert queue.pending_count() == MAX_PENDING_PER_AGENT + 1
    queue.reject_agent_requests('noisy')
    assert await asyncio.gather(*tasks) == [False] * MAX_PENDING_PER_AGENT
    assert queue.get_pending().agent == 'quiet' and queue.get_pending().expires_at
    queue.resolve(queue.get_pending(), True)
    assert await other is True


@pytest.mark.asyncio
async def test_every_request_path_reports_a_full_queue(tmp_path, monkeypatch):
    broker, _, _, tools = make_tools(tmp_path)

    async def full(*args, **kwargs):
        raise ApprovalQueueFull()
    monkeypatch.setattr(broker.approvals, 'submit', full)
    state.write_mode(broker.config.state_path, 'manual')
    assert 'too many requests' in (await broker.request_credential('local-agent', 'k'))['reason']
    assert 'too many requests' in (await broker.add_policy({'name': 'p'}))['reason']
    assert (await tools.execute('local-agent', 'gmail:read', 'search', query='q'))['ok'] is False
    assert [row['decision'] for row in rows(broker)][-1] == 'denied'


def test_calendar_reads_can_be_approved_by_text_like_other_reads():
    request = SimpleNamespace(credential='calendar:read', details=None, approval_code='a1b2c3')
    text, approvable = announcement(request, 'agent')
    assert approvable and 'read Google Calendar' in text


# --- operator app -----------------------------------------------------------

@pytest.mark.asyncio
async def test_mode_change_is_explicit_audited_and_cancels_waiting_requests(tmp_path):
    async with dashboard(tmp_path) as (client, broker, *_):
        for _ in range(2):  # a repeated click keeps the chosen mode
            response = await client.post('/api/mode', json={'mode': 'manual'})
            assert response.json()['data'] == {'mode': 'manual'}
        waiting = asyncio.create_task(broker.approvals.submit('agent', 'k'))
        await asyncio.sleep(0)
        assert (await client.post('/api/mode', json={})).json()['data'] == {'mode': 'auto'}
        assert await waiting is False
        assert (await client.post('/api/mode', json={'mode': 'off'})).status_code == 400
        assert [row['credential_requested'] for row in rows(broker)] == ['mode:manual', 'mode:manual', 'mode:auto']


@pytest.mark.asyncio
async def test_status_shows_when_a_request_expires_and_disconnect_is_audited(tmp_path):
    async with dashboard(tmp_path) as (client, broker, *_):
        waiting = asyncio.create_task(broker.approvals.submit('agent', 'k', timeout=60))
        await asyncio.sleep(0)
        assert (await client.get('/api/status')).json()['data']['pending']['expires_at'].endswith('+00:00')
        assert (await client.post('/api/connection-disconnect', json={'service': 'github'})).json()['ok']
        assert await waiting is False
        assert rows(broker)[-1]['credential_requested'] == 'connection:github'


async def finish_reconnect(connection):
    connection.begin_reconnect()
    async with asyncio.timeout(3):
        while connection.reconnect_status()['active']:
            await asyncio.sleep(0.01)
    return connection.reconnect_status()['error']


@pytest.mark.asyncio
async def test_reconnect_explains_setup_mistakes_only(tmp_path, monkeypatch):
    from broker.integrations import calendar as calendar_module, gmail as gmail_module
    broker, _, gmail, _ = make_tools(tmp_path)
    missing = str(tmp_path / 'oauth-client.json')
    calendar = calendar_module.Calendar(broker.store)
    assert missing in await finish_reconnect(CalendarConnection(broker, calendar, missing))
    for error, shown in ((GmailSetupError('Enable the API.'), True), (GmailError('private-detail'), False)):
        def fail(*args, error=error):
            raise error
        monkeypatch.setattr(gmail_module, 'connect', fail)
        assert (str(error) in await finish_reconnect(GmailConnection(broker, gmail, missing))) is shown
    assert rows(broker)[-1]['credential_requested'] == 'connection:gmail'


def test_calendar_text_errors_and_line_endings():
    body = event_body(summary='S', start='2026-01-01', end='2026-01-02', description='a\r\nb')
    assert body['description'] == 'a\nb'
    with pytest.raises(Exception, match='control characters'):
        event_body(summary='S\x07', start='2026-01-01', end='2026-01-02')
    assert 'enabled' in http_error(403) and 'enabled' not in http_error(500)


@pytest.mark.asyncio
async def test_failed_reconnect_restores_the_service_even_if_auditing_fails(tmp_path, monkeypatch):
    from broker.integrations import gmail as gmail_module
    broker, _, gmail, _ = make_tools(tmp_path)

    def connect(client_file, capture):
        capture.store(TOKEN_NAME, 'token')
        return 'me@example.test'

    def full(*args, **kwargs):
        raise OSError('disk full')
    monkeypatch.setattr(gmail_module, 'connect', connect)
    monkeypatch.setattr(broker.store, 'update', full)
    monkeypatch.setattr(broker.audit, 'log_applied', full)
    connection = GmailConnection(broker, gmail, 'client.json')
    connection.begin_reconnect()
    task = connection._task
    await asyncio.gather(task, return_exceptions=True)
    assert connection.reconnect_status()['state'] == 'failed' and gmail._suspended is False


@pytest.mark.asyncio
async def test_applied_changes_are_reported_truthfully_when_the_audit_log_is_unwritable(tmp_path, monkeypatch, capsys):
    async with dashboard(tmp_path) as (client, broker, *_):
        def full(**entry):
            raise OSError('disk full')
        monkeypatch.setattr(broker.audit, 'log', full)
        assert (await client.post('/api/mode', json={'mode': 'manual'})).json()['data'] == {'mode': 'manual'}
        assert (await client.post('/api/connection-disconnect', json={'service': 'github'})).json()['ok']
        shown = capsys.readouterr().err
        assert 'mode:manual' in shown and 'connection:github' in shown
        # Agents still get nothing that cannot be recorded.
        with pytest.raises(OSError):
            await broker.request_credential('agent', 'key')
