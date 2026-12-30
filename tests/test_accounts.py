"""More than one account of a service: each has its own sign-in, permissions and record of what was sent."""
import asyncio
import json
import os
import subprocess
import sys
import threading
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace

import httpx2 as httpx
import pytest
from fastmcp import Client

from broker.accounts import MOST_ADDED, NAMES, AccountError
from broker.agent_registry import AgentRegistry
from broker.approval import ApprovalQueue
from broker.dashboard import create_dashboard
from broker.grants import TemporaryGrants
from broker.imessage_approval_text import announcement
from broker.integrations import gmail as gmail_module
from broker.integrations.gmail import INTERNAL_PREFIX
from broker.integrations.github import GitHub
from broker.main import build_broker
from broker.mcp_server import build_mcp
from broker.notifier import describe
from broker.operator_api import OperatorApi, Refused
from broker.policy_engine import PolicyEngine, PolicyError
from broker.services import base_and_account, choices, for_account, is_resource, is_write, reserved_for_actions, valid_account
from cli import agent as agent_cli, commands
from tests.test_gmail import FakeService, make_tools, pending

AGENT = 'agent-a'


def rule(credential, *, allow=False, ask=False, agent=AGENT):
    return {'name': f'{agent}-{credential}', 'agent': agent, 'credential': credential, 'auto_approve': allow, 'escalate': ask}


def setup(tmp_path, *rules):
    """A broker with a main Gmail account and one called work, each with a mailbox of its own."""
    broker, main, _, tools = make_tools(tmp_path)
    broker.engine = PolicyEngine(list(rules))
    mcp = build_mcp(broker, gmail_tools=tools, trusted_agent=AGENT)
    broker.accounts.add('gmail', 'work')
    work = FakeService()
    broker.accounts.tools('gmail', 'work').provider._factory = lambda: work
    return broker, mcp, main, work


def remove_work(broker):
    return {'service': 'gmail', 'account': 'work', 'account_id': broker.accounts.identity('gmail', 'work')}


def decisions(broker):
    with open(broker.config.logs_path) as log:
        return [(row['credential_requested'], row['decision']) for row in map(json.loads, log)]


def test_an_added_account_has_permission_names_of_its_own():
    assert for_account('gmail:send', '') == 'gmail:send' and for_account('gmail:send', 'work') == 'gmail.work:send'
    assert for_account('gmail.work:send', 'work') == 'gmail.work:send'  # naming twice changes nothing
    assert for_account('stored-key', 'work') == 'stored-key'
    assert base_and_account('calendar.my-team:write') == ('calendar:write', 'my-team')
    assert is_write('gmail.work:send') and choices('gmail.work:send') == ('ask',) and not is_write('gmail.work:read')
    assert is_resource('github.work:read') and reserved_for_actions('gmail.work:send')
    for name in ('gmail.work:delete', 'gmail.Work:read', 'gmail.main:read', 'gmail.:read', 'gmail.a.b:read', 'slack.work:read', 'gmail.work:read\n'):
        assert not is_resource(name) and base_and_account(name) == (name, '')
    assert all(valid_account(name) for name in ('w', 'work-2', 'a' * 30))
    assert not any(valid_account(name) for name in ('', 'main', '-a', 'a-', 'A', 'a b', 'a' * 31, 'ü', None, 'work\n'))


async def test_a_rule_for_the_main_account_never_covers_another(tmp_path):
    broker, mcp, main, work = setup(tmp_path, rule('gmail:read', allow=True))
    async with Client(mcp) as client:
        assert (await client.call_tool('gmail.search', {'query': 'x'})).data['ok'] and len(main.calls) == 1
        call = asyncio.create_task(client.call_tool('gmail.search', {'query': 'x', 'account': 'work'}))
        request = await pending(broker)
        assert request.credential == 'gmail.work:read' and request.connected and not work.calls
        broker.approvals.resolve(request, True)
        assert (await call).data['ok']
    assert len(main.calls) == 1 and len(work.calls) == 1
    assert decisions(broker)[-3:] == [('gmail.work:read', 'escalated'), ('gmail.work:read', 'approved'), ('gmail.work:read', 'completed')]


async def test_a_rule_for_an_added_account_never_covers_the_main_one(tmp_path):
    broker, mcp, main, work = setup(tmp_path, rule('gmail.work:read', allow=True), rule('gmail:read'))
    async with Client(mcp) as client:
        assert (await client.call_tool('gmail.search', {'query': 'x', 'account': 'work'})).data['ok']
        for name in ('', 'main'):
            assert not (await client.call_tool('gmail.search', {'query': 'x', 'account': name})).data['ok']
    assert not main.calls and len(work.calls) == 1


async def test_sending_always_asks_and_uses_the_chosen_mailbox_once(tmp_path):
    broker, mcp, main, work = setup(tmp_path, rule('*', allow=True))
    async with Client(mcp) as client:
        async def send(**account):
            call = asyncio.create_task(client.call_tool('gmail.send_draft', {'draft_id': 'draft-1', **account}))
            request = await pending(broker)
            broker.approvals.resolve(request, True)
            return request.credential, (await call).data
        credential, result = await send(account='work')
        assert credential == 'gmail.work:send' and result['ok']
        assert [call[1] for call in work.calls].count('send') == 1 and not main.calls
        again = (await client.call_tool('gmail.send_draft', {'draft_id': 'draft-1', 'account': 'work'})).data
        assert 'already has a send attempt' in again['reason']
        # Draft ids belong to one mailbox, so the same id in the main one is another draft.
        assert (await send())[1]['ok'] and [call[1] for call in main.calls].count('send') == 1


async def test_every_service_tool_refuses_an_account_that_does_not_exist(tmp_path):
    broker, mcp, main, _ = setup(tmp_path, rule('*', allow=True))
    samples = {'string': 'x', 'integer': 1}
    async with Client(mcp) as client:
        tools = [tool for tool in await client.list_tools() if tool.name.partition('.')[0] in ('gmail', 'github', 'calendar')]
        assert len(tools) > 20
        for tool in tools:
            needed = {name: samples[tool.input_schema['properties'][name]['type']] for name in tool.input_schema.get('required', [])}
            for account in ('nope', 'WORK', 'work ', '../work'):
                result = (await client.call_tool(tool.name, {**needed, 'account': account})).data
                assert result['ok'] is False and 'account with that name' in result['reason'], tool.name
    assert not main.calls and broker.approvals.get_pending() is None


async def test_agents_see_only_accounts_they_may_ask_for_and_no_addresses(tmp_path):
    broker, mcp, _, _ = setup(tmp_path, *(rule(f'gmail:{name}') for name in ('read', 'draft', 'send')))
    broker.store.store(broker.accounts.tools('gmail', 'work').provider.account_name, json.dumps({'email': 'private@example.test'}))
    async with Client(mcp) as client:
        shown = (await client.call_tool('accounts.list', {})).data
        assert shown == {'ok': True, 'data': [
            {'service': 'calendar', 'account': 'main', 'connected': False},
            {'service': 'github', 'account': 'main', 'connected': False},
            {'service': 'gmail', 'account': 'work', 'connected': True}]}
        assert (await client.call_tool('accounts.list', {'agent': 'someone-else'})).data['ok'] is False
        asked = (await client.call_tool('credential.request', {'credential': 'gmail.work:send'})).data
        assert not asked['granted'] and 'AgentGate action' in asked['reason']


async def test_removing_an_account_stops_a_request_that_waits_for_it(tmp_path):
    broker, mcp, _, work = setup(tmp_path)
    async with app(broker, mcp) as (http, _):
        async with Client(mcp) as client:
            call = asyncio.create_task(client.call_tool('gmail.search', {'query': 'x', 'account': 'work'}))
            await pending(broker)
            assert (await http.post('/api/account-remove', json=remove_work(broker))).json()['ok']
            assert not (await call).data['ok'] and not work.calls


@asynccontextmanager
async def app(broker, mcp):
    registry = AgentRegistry(broker.config.logs_path + '-agents.sqlite3')
    agent = registry.register('helper')['agent']['id']
    dashboard = create_dashboard(mcp.http_app(path='/mcp'), broker, broker.accounts.tools('gmail', ''), 'operator-private')
    async with dashboard.router.lifespan_context(dashboard):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dashboard), base_url='http://127.0.0.1:8765',
                                     headers={'Authorization': 'Bearer operator-private'}) as client:
            yield client, (registry, agent)


async def test_the_owner_sets_permissions_for_each_account(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    async with app(broker, mcp) as (http, (registry, agent)):
        broker.agent_registry, broker.temporary_grants = registry, TemporaryGrants(registry)
        view = (await http.get('/api/permissions', params={'agent_id': agent, 'service': 'gmail', 'account': 'work'})).json()['data']
        assert set(view['permissions']) == {'gmail.work:read', 'gmail.work:draft', 'gmail.work:send'}
        choice = {'gmail.work:read': 'allow', 'gmail.work:draft': 'deny', 'gmail.work:send': 'ask'}
        body = {'agent_id': agent, 'service': 'gmail', 'account': 'work', 'permissions': choice, 'revision': view['revision']}
        assert (await http.post('/api/permissions', json={**body, 'permissions': {**choice, 'gmail.work:send': 'allow'}})).status_code == 400
        assert (await http.post('/api/permissions', json={**body, 'account': ''})).status_code == 400
        assert (await http.post('/api/permissions', json=body)).json()['data']['permissions'] == choice
        main = (await http.get('/api/permissions', params={'agent_id': agent})).json()['data']['permissions']
        assert main['gmail:read'] != 'allow'  # nothing changed for the main account
        access = (await http.get('/api/access')).json()['data']
        assert access['accounts'] == [{'service': 'gmail', 'name': 'work', 'id': broker.accounts.identity('gmail', 'work'), 'connected': False}]
        # A draft that is denied also stops sending, for this account only.
        assert access['agents'][0]['access']['gmail.work:send'] == 'deny' != access['agents'][0]['access']['gmail:send']
        cards = (await http.get('/api/connections')).json()['data']['services']
        assert [(card['service'], card.get('name', '')) for card in cards] == [('gmail', ''), ('gmail', 'work'), ('github', ''), ('calendar', '')]
        assert cards[1]['agents'][0]['permissions'] == choice
        assert (await http.get('/api/permissions', params={'agent_id': agent, 'account': 'gone'})).status_code == 404


async def test_a_name_used_again_starts_without_the_old_access(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    async with app(broker, mcp) as (http, (registry, agent)):
        broker.agent_registry, broker.temporary_grants = registry, TemporaryGrants(registry)
        view = (await http.get('/api/permissions', params={'agent_id': agent, 'account': 'work'})).json()['data']
        await http.post('/api/permissions', json={'agent_id': agent, 'account': 'work', 'revision': view['revision'], 'permissions': {
            'gmail.work:read': 'allow', 'gmail.work:draft': 'allow', 'gmail.work:send': 'ask'}})
        grant = {'agent_id': agent, 'resource': 'gmail.work:read', 'permission': 'allow', 'minutes': 60, 'account_id': broker.accounts.identity('gmail', 'work')}
        assert (await http.post('/api/grant-create', json=grant)).json()['ok']
        provider = broker.accounts.tools('gmail', 'work').provider
        broker.store.store(provider.token_name, '{"refresh_token":"hidden"}')
        broker.store.store(provider.account_name, '{"email":"work@example.test"}')
        assert (await http.post('/api/account-remove', json=remove_work(broker))).json()['ok']
        assert not {provider.token_name, provider.account_name} & set(broker.store.list_names())
        # No grant can wait for an account that does not exist.
        refused = await http.post('/api/grant-create', json=grant)
        assert refused.status_code == 400
        # A rule can: the owner or an earlier version may have written it.
        broker.engine = None
        path = broker.config.policies_path
        with open(path, 'w') as file:
            json.dump({'policies': [rule('gmail.work:read', allow=True, agent='*'), rule('gmail:read', allow=True, agent='*')]}, file)
        broker.engine = PolicyEngine.from_file(path)
        assert (await http.post('/api/account-add', json={'service': 'gmail', 'name': 'work'})).json()['ok']
        assert broker.engine.evaluate(agent, 'gmail.work:read').auto_approve is False
        assert broker.engine.evaluate(agent, 'gmail:read').auto_approve is True
        assert broker.temporary_grants.active_grant(agent, 'gmail.work:read') is None


async def test_adding_refuses_bad_names_and_too_many_and_the_main_account_stays(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    async with app(broker, mcp) as (http, _):
        for name in ('main', 'Work', '', 'a b', None, 'work'):
            reply = await http.post('/api/account-add', json={'service': 'gmail', 'name': name})
            assert reply.status_code == 400, name
        assert (await http.post('/api/account-add', json={'service': 'slack', 'name': 'team'})).status_code == 400
        for number in range(MOST_ADDED - 1):
            assert (await http.post('/api/account-add', json={'service': 'gmail', 'name': f'more-{number}'})).json()['ok']
        assert 'up to' in (await http.post('/api/account-add', json={'service': 'gmail', 'name': 'last'})).json()['reason']
        assert (await http.post('/api/account-add', json={'service': 'github', 'name': 'work'})).json()['ok']
        for name in ('', 'main'):
            assert (await http.post('/api/account-remove', json={'service': 'gmail', 'account': name})).status_code == 400
        assert (await http.post('/api/account-remove', json={'service': 'gmail', 'account': 'gone'})).status_code == 404


async def sign_in(http, broker, monkeypatch, email, account):
    def connect(client_file, capture):
        capture.store(gmail_module.TOKEN_NAME, json.dumps({'refresh_token': f'token-of-{email}'}))
        return email
    monkeypatch.setattr(gmail_module, 'connect', connect)
    assert (await http.post('/api/gmail-reconnect', json={'account': account, 'account_id': broker.accounts.identity('gmail', account)})).json()['ok']
    async with asyncio.timeout(5):
        while (job := (await http.get('/api/reconnect-status', params={'account': account, 'account_id': broker.accounts.identity('gmail', account)})).json()['data'])['active']:
            await asyncio.sleep(0.01)
    return job


async def test_each_sign_in_is_saved_apart_and_one_mailbox_cannot_have_two_names(tmp_path, monkeypatch):
    broker, mcp, _, _ = setup(tmp_path)
    async with app(broker, mcp) as (http, _):
        assert (await sign_in(http, broker, monkeypatch, 'me@example.test', ''))['state'] == 'completed'
        taken = await sign_in(http, broker, monkeypatch, 'Me@Example.test', 'work')
        assert taken['state'] == 'failed' and 'the main Gmail account already uses' in taken['error']
        provider = broker.accounts.tools('gmail', 'work').provider
        assert provider.token_name not in broker.store.list_names()
        assert (await sign_in(http, broker, monkeypatch, 'work@example.test', 'work'))['state'] == 'completed'
        assert 'token-of-me' in broker.store.retrieve(gmail_module.TOKEN_NAME)
        assert 'token-of-work' in broker.store.retrieve(provider.token_name)
        assert provider.token_name == gmail_module.TOKEN_NAME + ':work'
        # The owner may sign in to the same account again, and sees whose request waits.
        async with Client(mcp) as client:
            call = asyncio.create_task(client.call_tool('gmail.search', {'query': 'x', 'account': 'work'}))
            request = await pending(broker)
            shown = (await http.get('/api/status')).json()['data']['pending']
            assert shown['account'] == {'name': 'work', 'address': 'work@example.test'}
            broker.approvals.resolve(request, False)
            await call
        assert (await http.post('/api/connection-disconnect', json=remove_work(broker))).json()['ok']
        assert broker.accounts.exists('gmail', 'work') and provider.token_name not in broker.store.list_names()
        assert gmail_module.TOKEN_NAME in broker.store.list_names()


def test_added_accounts_and_their_send_records_survive_a_restart(tmp_path):
    broker, _, _, _ = setup(tmp_path)
    broker.accounts.add('github', 'work')
    broker.accounts.tools('gmail', 'work')._sent_drafts.add('draft-1')
    again = build_broker(broker.config, 'pw')
    build_mcp(again, trusted_agent=AGENT)
    assert again.accounts.added() == [('gmail', 'work'), ('github', 'work')]
    assert 'draft-1' in again.accounts.tools('gmail', 'work')._sent_drafts
    assert 'draft-1' not in again.accounts.tools('gmail', '')._sent_drafts
    # The record outlives the account, so a draft is not sent twice if its mailbox is added again.
    again.accounts.remove('gmail', 'work')
    again.accounts.add('gmail', 'work')
    assert 'draft-1' in again.accounts.tools('gmail', 'work')._sent_drafts
    with pytest.raises(AccountError):
        again.accounts.remove('gmail', '')
    again.store.store(NAMES, '[["gmail", "Not Valid"]]')
    with pytest.raises(ValueError, match='list of accounts'):
        build_mcp(again, trusted_agent=AGENT)


def test_each_github_account_sends_its_own_token(tmp_path):
    broker, _, _, _ = setup(tmp_path)
    broker.accounts.add('github', 'work')
    sent = []

    class Session:
        def request(self, method, url, headers, **_):
            sent.append(headers['Authorization'])
            return SimpleNamespace(status_code=200, json=lambda: {'login': headers['Authorization'][-4:], 'id': 1})
    main, work = GitHub(broker.store, Session()), GitHub(broker.store, Session(), account='work')
    main.connect('token-main')
    work.connect('token-work')
    sent.clear()
    assert main.call('account')['login'] == 'main' and work.call('account')['login'] == 'work'
    assert sent == ['Bearer token-main', 'Bearer token-work']
    work.disconnect()
    assert main.info()['status'] == 'connected' and work.info()['status'] == 'disconnected'


async def test_notifications_and_texts_name_the_account(tmp_path):
    queue = ApprovalQueue()
    tasks = [asyncio.create_task(queue.submit('helper', name, 30, connected=True, details='{"owner":"o","repo":"r","title":"t","body":""}'))
             for name in ('gmail.work:read', 'github.work:write')]
    await asyncio.sleep(0)
    read, write = queue.waiting()
    assert 'helper wants to read Gmail (work).' in describe([read])
    text, by_text = announcement(read, 'helper')
    assert 'to read Gmail (work)' in text and by_text
    # A write on an added account is only decided on the page, which names the account.
    text, by_text = announcement(write, 'helper')
    assert 'dashboard' in text and not by_text
    for task in tasks:
        task.cancel()


async def test_the_command_line_passes_the_account_on(tmp_path, monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, *_, **__): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass

        async def call_tool(self, tool, values):
            calls.append((tool, values))
            return SimpleNamespace(data={'ok': True})
    monkeypatch.setattr(agent_cli, 'Client', FakeClient)
    monkeypatch.setattr(agent_cli, 'read_token_file', lambda _: 'x')
    for words in (['search', 'x'], ['--account', 'work', 'search', 'x'], ['--account', 'work', 'github', 'account'], ['accounts']):
        await agent_cli.execute(agent_cli.build_parser().parse_args(words))
    assert ['account' in values for _, values in calls] == [False, True, True, False]
    assert calls[1][1]['account'] == 'work' and calls[3] == ('accounts.list', {})
    with pytest.raises(SystemExit):
        agent_cli.run(['--account', 'work', 'status'])


async def test_a_main_account_without_a_saved_address_is_never_taken_for_another_one(tmp_path, monkeypatch):
    broker, mcp, _, _ = setup(tmp_path)
    broker.store.store(gmail_module.TOKEN_NAME, json.dumps({'refresh_token': 'older'}))  # as older versions of the command saved it
    async with app(broker, mcp) as (http, _):
        job = await sign_in(http, broker, monkeypatch, 'me@example.test', 'work')
        assert job['state'] == 'failed' and 'does not know yet which address the main Gmail account uses' in job['error']
        assert broker.accounts.tools('gmail', 'work').provider.token_name not in broker.store.list_names()


async def test_the_mail_pages_refuse_another_account_instead_of_using_the_main_one(tmp_path):
    broker, mcp, main, work = setup(tmp_path)
    async with app(broker, mcp) as (http, _):
        for action in ('inbox', 'drafts', 'read'):
            assert (await http.get('/api/' + action, params={'account': 'work', 'id': 'message-1'})).status_code == 400
        draft = {'to': 'a@example.test', 'subject': 'x', 'body': 'y', 'account': 'work'}
        assert (await http.post('/api/draft', json=draft)).status_code == 400
        assert (await http.post('/api/send', json={'draft_id': 'draft-1', 'account': 'work'})).status_code == 400
        assert not main.calls and not work.calls and not broker.approvals.waiting()


async def test_a_change_to_the_accounts_finishes_when_the_page_goes_away(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    api = OperatorApi(broker, broker.accounts.tools('gmail', ''))

    async def interrupted(change, name):
        started, go = threading.Event(), threading.Event()
        real = getattr(broker.accounts, change)
        def slow(*args):
            real(*args); started.set(); go.wait(5)
        setattr(broker.accounts, change, slow)
        payload = {'service': 'gmail', 'name': name} if change == 'add' else {
            'service': 'gmail', 'account': name, 'account_id': broker.accounts.identity('gmail', name)}
        request = asyncio.create_task(getattr(api, f'{change}_account')(payload))
        await asyncio.to_thread(started.wait, 5)
        request.cancel()
        await asyncio.sleep(0)
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await request

    await interrupted('add', 'home')
    assert ('gmail', 'home') in api.connected and broker.accounts.exists('gmail', 'home')
    await interrupted('remove', 'home')
    assert ('gmail', 'home') not in api.connected and not broker.accounts.exists('gmail', 'home')


def test_the_offline_command_saves_the_address_and_refuses_a_mailbox_in_use(tmp_path, monkeypatch, capsys):
    broker, _, _, _ = setup(tmp_path)
    work = broker.accounts.tools('gmail', 'work').provider
    broker.store.update({work.token_name: '{}', work.account_name: json.dumps({'email': 'work@example.test'})})
    address = 'Work@example.test'
    def connect(client_file, store):
        store.store(gmail_module.TOKEN_NAME, '{"refresh_token": "new"}')
        return address
    monkeypatch.setattr(gmail_module, 'connect', connect)
    arguments = {'config': broker.config, 'master_password': 'pw'}
    monkeypatch.setattr(commands, '_editable_store', lambda *_: nullcontext(broker.store))
    assert commands.run(['gmail-connect', '--client-file', 'x.json'], **arguments) == 1
    assert 'Gmail (work) already uses' in capsys.readouterr().err and gmail_module.TOKEN_NAME not in broker.store.list_names()
    address = 'me@example.test'
    assert commands.run(['gmail-connect', '--client-file', 'x.json'], **arguments) == 0
    assert broker.accounts.address('gmail', '') == 'me@example.test'


async def test_a_page_opened_before_an_account_was_replaced_cannot_give_access_to_the_new_one(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    async with app(broker, mcp) as (http, (registry, agent)):
        broker.agent_registry, broker.temporary_grants = registry, TemporaryGrants(registry)
        # No rule names the account yet, so replacing it leaves the policy file as it was.
        view = (await http.get('/api/permissions', params={'agent_id': agent, 'account': 'work'})).json()['data']
        save = {'agent_id': agent, 'account': 'work', 'revision': view['revision'],
                'permissions': {'gmail.work:read': 'allow', 'gmail.work:draft': 'allow', 'gmail.work:send': 'ask'}}
        grant = {'agent_id': agent, 'resource': 'gmail.work:read', 'permission': 'allow', 'minutes': 60,
                 'account_id': (await http.get('/api/access')).json()['data']['accounts'][0]['id']}
        assert (await http.post('/api/account-remove', json=remove_work(broker))).json()['ok']
        assert (await http.post('/api/account-add', json={'service': 'gmail', 'name': 'work'})).json()['ok']
        # Nor may its old card on Connections remove the new account or change its sign-in.
        for action, more in (('account-remove', {}), ('connection-disconnect', {}), ('gmail-reconnect', {'replace': True})):
            for which in ({'account_id': grant['account_id']}, {}):
                assert (await http.post('/api/' + action, json={'service': 'gmail', 'account': 'work', **which, **more})).status_code == 409
        # Nor does its tab report how the new account's sign-in went.
        assert (await http.get('/api/reconnect-status', params={'account': 'work', 'account_id': grant['account_id']})).status_code == 409
        assert broker.accounts.exists('gmail', 'work')
        assert (await http.post('/api/permissions', json=save)).status_code == 409
        assert (await http.post('/api/grant-create', json=grant)).status_code == 400
        assert not broker.engine.evaluate(agent, 'gmail.work:read').auto_approve and not broker.temporary_grants.list_grants()


async def test_a_refresh_during_a_replacement_never_shows_the_old_sign_in_as_the_new_account(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    api = OperatorApi(broker, broker.accounts.tools('gmail', ''))
    started, go = threading.Event(), threading.Event()
    def slow():
        started.set(); go.wait(5)
        return {'service': 'gmail', 'status': 'connected', 'account': {'email': 'old@example.test'}}
    api.connected['gmail', 'work'].google.info = slow
    refresh = asyncio.create_task(api.connections({}))
    await asyncio.to_thread(started.wait, 5)
    await api.remove_account(remove_work(broker))
    await api.add_account({'service': 'gmail', 'name': 'work'})
    go.set()
    assert 'old@example.test' not in json.dumps(await refresh)
    assert next(card for card in (await api.connections({}))['services'] if card.get('name'))['id'] == broker.accounts.identity('gmail', 'work')


async def test_changes_to_one_name_that_overlap_never_touch_the_later_account(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    api = OperatorApi(broker, broker.accounts.tools('gmail', ''))
    old, started, go, real = api.connected['gmail', 'work'], threading.Event(), threading.Event(), broker.accounts.remove
    def slow(*args):
        real(*args); started.set(); go.wait(5)
    broker.accounts.remove = slow
    removal = asyncio.create_task(api.remove_account(remove_work(broker)))
    await asyncio.to_thread(started.wait, 5)
    # Both arrive while the removal is not finished: the first is for the old account, the second makes a new one.
    disconnect = asyncio.create_task(api.disconnect(remove_work(broker)))
    addition = asyncio.create_task(api.add_account({'service': 'gmail', 'name': 'work'}))
    await asyncio.sleep(0.05)
    waited = not addition.done()
    go.set()
    async with asyncio.timeout(5):
        results = await asyncio.gather(removal, addition, disconnect, return_exceptions=True)
    assert waited and isinstance(results[2], Refused) and not any(isinstance(result, Exception) for result in results[:2])
    new = api.connected['gmail', 'work']
    assert new is not old and new.id == broker.accounts.identity('gmail', 'work') and not new.provider._suspended


async def test_a_removal_that_could_not_clear_the_rules_can_be_tried_again(tmp_path):
    broker, mcp, _, _ = setup(tmp_path)
    api = OperatorApi(broker, broker.accounts.tools('gmail', ''))
    with open(broker.config.policies_path) as file:
        good = file.read()
    with open(broker.config.policies_path, 'w') as file:
        file.write('policies: [')
    with pytest.raises(PolicyError):
        await api.remove_account(remove_work(broker))
    assert broker.accounts.exists('gmail', 'work') and not os.path.exists(broker.config.logs_path)  # nothing is called done
    with open(broker.config.policies_path, 'w') as file:
        file.write(good)
    await api.remove_account(remove_work(broker))
    assert not broker.accounts.exists('gmail', 'work') and ('connection:gmail.work', 'completed') in decisions(broker)


def test_a_new_account_can_never_be_found_under_the_id_of_the_one_before(tmp_path):
    broker, _, _, _ = setup(tmp_path)
    accounts = broker.accounts
    before, seen = accounts.identity('gmail', 'work'), []
    accounts.remove('gmail', 'work')

    class Watched(dict):
        def __setitem__(self, key, value):
            seen.append(accounts.exists(*key)); super().__setitem__(key, value)
    accounts._ids = Watched(accounts._ids)
    accounts.add('gmail', 'work')
    assert seen == [False] and accounts.identity('gmail', 'work') != before


def test_a_name_whose_send_record_cannot_be_read_is_not_added_and_never_stops_a_start(tmp_path):
    broker, _, _, _ = setup(tmp_path)
    broker.accounts.remove('gmail', 'work')
    broker.store.store(INTERNAL_PREFIX + 'gmail-send-attempts:work', '{"from": "a newer version"}')
    with pytest.raises(ValueError, match='not readable'):
        broker.accounts.add('gmail', 'work')
    assert not broker.accounts.exists('gmail', 'work') and json.loads(broker.store.retrieve(NAMES)) == []


def test_agents_can_list_accounts_while_one_is_removed(tmp_path):
    broker, _, _, _ = setup(tmp_path, rule('gmail.work:read', allow=True), rule('gmail:read', allow=True))
    accounts = broker.accounts
    main = accounts.tools('gmail', '').access
    real = main.hard_denied
    def removing(*args):
        if accounts.exists('gmail', 'work'):
            accounts.remove('gmail', 'work')
        return real(*args)
    main.hard_denied = removing
    assert {'service': 'gmail', 'account': 'main', 'connected': True} in accounts.for_agent(AGENT)


def test_a_change_that_is_running_does_not_keep_the_broker_from_stopping():
    # In a process of its own: without the fix it never ends.
    code = """
import asyncio
from broker.operator_api import _settled
async def main():
    asyncio.create_task(_settled(asyncio.sleep(60)))
    await asyncio.sleep(0.05)
asyncio.run(main())
"""
    assert subprocess.run([sys.executable, '-c', code], timeout=20, cwd=Path(__file__).parents[1]).returncode == 0
