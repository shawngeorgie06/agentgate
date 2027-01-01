import asyncio
import json
import threading
from contextlib import asynccontextmanager

import httpx2 as httpx
import pytest

from broker.dashboard import create_dashboard
from broker.agent_registry import AgentRegistry
from broker.grants import TemporaryGrants
from broker.integrations.github import ACCOUNT_NAME as GITHUB_ACCOUNT, TOKEN_NAME as GITHUB_TOKEN
from broker.integrations.github import GitHubError
from broker.connections import ACCOUNT_NAME as GMAIL_ACCOUNT
from broker.integrations.gmail import TOKEN_NAME as GMAIL_TOKEN
from broker.mcp_server import build_mcp
from broker.policy_engine import PolicyEngine
from tests.test_gmail import make_tools


class FakeGitHub:
    def __init__(self, store):
        import threading
        self.store = store
        self._lock = threading.RLock()
        self._suspended = False

    def info(self):
        if self._suspended or GITHUB_TOKEN not in self.store.list_names():
            return {'service': 'github', 'status': 'disconnected', 'account': None}
        return {'service': 'github', 'status': 'connected',
                'account': json.loads(self.store.retrieve(GITHUB_ACCOUNT))}

    check = info

    def connect(self, token):
        if token == 'rejected-candidate':
            raise GitHubError('GitHub authorization needs renewal. Reconnect GitHub.')
        self.store.store(GITHUB_TOKEN, token)
        self.store.store(GITHUB_ACCOUNT, json.dumps({'login': 'safe-user', 'id': 42}))
        self._suspended = False
        return {'login': 'safe-user', 'id': 42, 'token': token}

    def disconnect(self):
        with self._lock:
            self._suspended = True
            for name in (GITHUB_TOKEN, GITHUB_ACCOUNT):
                if name in self.store.list_names():
                    self.store.delete(name)


@asynccontextmanager
async def dashboard(tmp_path):
    broker, _, _, tools = make_tools(tmp_path)
    github = FakeGitHub(broker.store)
    mcp = build_mcp(broker, gmail_tools=tools)
    app = create_dashboard(mcp.http_app(path='/mcp'), broker, tools,
                           'operator-private', github=github)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://127.0.0.1:8765',
            headers={'Authorization': 'Bearer operator-private'},
        ) as client:
            yield client, broker, github, tools


@pytest.mark.asyncio
async def test_connections_endpoints_require_operator_auth_and_return_safe_metadata(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        assert (await client.get('/api/connections', headers={'Authorization': ''})).status_code == 401
        assert (await client.get('/api/reconnect-status', headers={'Authorization': ''})).status_code == 401
        result = (await client.get('/api/connections')).json()
        assert result['ok']
        assert result['data']['services'] == [
            {'service': 'gmail', 'status': 'disconnected', 'account': None,
             'reconnecting': False, 'agents': []},
            {'service': 'github', 'status': 'disconnected', 'account': None, 'agents': []},
            {'service': 'calendar', 'status': 'disconnected', 'account': None,
             'reconnecting': False, 'agents': []},
        ]
        assert (await client.post('/api/connection-disconnect', json={'service':'github'},
                                  headers={'Authorization':''})).status_code == 401
        assert (await client.get('/app/connections.js')).status_code == 200
        assert (await client.get('/app/message.js')).status_code == 200


@pytest.mark.asyncio
async def test_connections_show_active_agents_baseline_permissions_and_temporary_grants(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        registry = AgentRegistry(tmp_path / 'connection-agents.sqlite3')
        active = registry.register('researcher')['agent']
        inactive = registry.register('former-helper')['agent']
        registry.revoke(inactive['id'])
        broker.agent_registry = registry
        broker.temporary_grants = TemporaryGrants(registry)
        grant = broker.temporary_grants.create(active['id'], 'gmail:read', 'allow', 20)

        result = (await client.get('/api/connections')).json()['data']['services']
        gmail, github_info, calendar_info = result
        assert len(gmail['agents']) == 1
        assert gmail['agents'][0]['id'] == active['id']
        assert gmail['agents'][0]['name'] == 'researcher'
        assert set(gmail['agents'][0]['permissions']) == {'gmail:read','gmail:draft','gmail:send'}
        assert gmail['agents'][0]['temporary_grants'] == [{
            'resource':'gmail:read','permission':'allow','expires_at':grant['expires_at'],
        }]
        assert github_info['agents'][0]['temporary_grants'] == []
        assert 'reason' not in json.dumps(result)


@pytest.mark.asyncio
async def test_disconnect_is_local_and_invalidates_requests(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        broker.store.store(GMAIL_TOKEN, '{"refresh_token":"gmail-private"}')
        broker.store.store(GMAIL_ACCOUNT, '{"email":"mail@example.test"}')
        broker.store.store(GITHUB_TOKEN, 'github-private-token')
        broker.store.store(GITHUB_ACCOUNT, '{"login":"safe-user","id":42}')
        start = broker.policy_revision

        gmail = await client.post('/api/connection-disconnect', json={'service':'gmail'})
        assert gmail.json()['data'] == {'service':'gmail','status':'disconnected'}
        assert GMAIL_TOKEN not in broker.store.list_names()
        assert GMAIL_ACCOUNT not in broker.store.list_names()

        github_response = await client.post('/api/connection-disconnect', json={'service':'github'})
        assert github_response.json()['data'] == {'service':'github','status':'disconnected'}
        assert GITHUB_TOKEN not in broker.store.list_names()
        assert GITHUB_ACCOUNT not in broker.store.list_names()
        assert broker.policy_revision == start + 4
        assert 'gmail-private' not in json.dumps((await client.get('/api/activity')).json())


@pytest.mark.asyncio
async def test_github_connect_token_is_transient_and_never_in_response_or_audit(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        token = 'github-super-private-token'
        response = await client.post('/api/github-connect', json={'token': token})
        assert response.status_code == 200
        assert response.json()['data'] == {
            'service':'github', 'status':'connected', 'account':{'login':'safe-user','id':42},
        }
        assert token not in response.text
        assert token not in json.dumps((await client.get('/api/activity')).json())
        info = (await client.get('/api/connections')).json()['data']['services'][1]
        assert info == {'service':'github','status':'connected','account':{'login':'safe-user','id':42},'agents':[]}


@pytest.mark.asyncio
async def test_reconnect_status_is_safe_and_github_token_payload_is_validated(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        assert (await client.get('/api/reconnect-status')).json()['data'] == {'active':False,'state':'idle'}
        bad = await client.post('/api/github-connect', json={'token': ['not-a-token']})
        assert bad.status_code == 400
        assert (await client.post('/api/connection-disconnect', json={'service':'other'})).status_code == 400


@pytest.mark.asyncio
async def test_failed_github_candidate_keeps_existing_connection_usable(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        broker.store.store(GITHUB_TOKEN, 'working-private-token')
        broker.store.store(GITHUB_ACCOUNT, '{"login":"old-user","id":7}')
        result = await client.post('/api/github-connect', json={'token':'rejected-candidate', 'replace': True})
        assert result.status_code == 400
        assert broker.store.retrieve(GITHUB_TOKEN) == 'working-private-token'
        assert github._suspended is False
        assert (await client.get('/api/connections')).json()['data']['services'][1]['account'] == {
            'login':'old-user','id':7,
        }


@pytest.mark.asyncio
async def test_a_page_that_is_out_of_date_cannot_replace_an_account(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        assert (await client.post('/api/github-connect', json={'token': 'first', 'replace': False})).status_code == 200
        broker.store.store(GMAIL_TOKEN, 'gmail-private')
        before = broker.policy_revision
        for action, body in (('github-connect', {'token': 'second'}), ('github-connect', {'token': 'second', 'replace': 'yes'}),
                             ('gmail-reconnect', {'replace': False})):
            refused = await client.post('/api/' + action, json=body)
            assert refused.status_code == 409 and 'already connected' in refused.json()['reason']
        assert broker.store.retrieve(GITHUB_TOKEN) == 'first' and broker.policy_revision == before
        assert (await client.get('/api/reconnect-status')).json()['data']['active'] is False
        assert (await client.post('/api/github-connect', json={'token': 'second', 'replace': True})).status_code == 200
        assert broker.store.retrieve(GITHUB_TOKEN) == 'second'


@pytest.mark.asyncio
async def test_github_connect_and_disconnect_are_serialized(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        entered = threading.Event()
        release = threading.Event()
        original_connect = github.connect

        def slow_connect(token):
            entered.set()
            assert release.wait(2)
            return original_connect(token)

        github.connect = slow_connect
        connect = asyncio.create_task(client.post('/api/github-connect', json={'token':'candidate'}))
        assert await asyncio.to_thread(entered.wait, 1)
        disconnect = asyncio.create_task(client.post('/api/connection-disconnect', json={'service':'github'}))
        await asyncio.sleep(0.02)
        assert not disconnect.done()
        release.set()
        assert (await connect).status_code == 200
        assert (await disconnect).status_code == 200
        assert GITHUB_TOKEN not in broker.store.list_names()


@pytest.mark.asyncio
async def test_canceled_github_connect_keeps_mutation_lock_until_worker_finishes(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        entered = threading.Event()
        release = threading.Event()
        original_connect = github.connect

        def slow_connect(token):
            entered.set()
            assert release.wait(2)
            return original_connect(token)

        github.connect = slow_connect
        connect = asyncio.create_task(client.post('/api/github-connect', json={'token':'candidate'}))
        assert await asyncio.to_thread(entered.wait, 1)
        connect.cancel()
        disconnect = asyncio.create_task(client.post('/api/connection-disconnect', json={'service':'github'}))
        await asyncio.sleep(0.02)
        assert not disconnect.done()
        connect.cancel()
        await asyncio.sleep(0.02)
        assert not disconnect.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await connect
        assert (await disconnect).status_code == 200
        assert GITHUB_TOKEN not in broker.store.list_names()

@pytest.mark.asyncio
async def test_credential_unlock_failure_has_safe_actionable_error(tmp_path, monkeypatch):
    from broker.credential_store import CredentialDecryptionError
    async with dashboard(tmp_path) as (client,broker,github,tools):
        broker.store.store(GMAIL_TOKEN,'sample-only')
        def failed(*args,**kwargs):
            raise CredentialDecryptionError('private-credential-name-and-secret')
        monkeypatch.setattr(tools.gmail,'call',failed)
        response = await client.get('/api/connections')
        assert response.status_code == 503
        data = response.json()
        assert data['code'] == 'credentials_locked'
        assert 'master password' in data['reason']
        assert 'private-credential-name-and-secret' not in response.text


@pytest.mark.asyncio
async def test_calendar_disconnect_and_reconnect_status_are_separate_from_gmail(tmp_path):
    from broker.integrations.calendar import ACCOUNT_NAME as CALENDAR_ACCOUNT, TOKEN_NAME as CALENDAR_TOKEN
    async with dashboard(tmp_path) as (client, broker, github, tools):
        broker.store.store(GMAIL_TOKEN, '{"refresh_token":"gmail-private"}')
        broker.store.store(CALENDAR_TOKEN, '{"refresh_token":"calendar-private"}')
        broker.store.store(CALENDAR_ACCOUNT, '{"email":"owner@example.test"}')
        status = (await client.get('/api/reconnect-status?service=calendar')).json()
        assert status['data'] == {'active': False, 'state': 'idle'}
        assert (await client.get('/api/reconnect-status?service=github')).status_code == 400
        response = await client.post('/api/connection-disconnect', json={'service': 'calendar'})
        assert response.json()['data'] == {'service': 'calendar', 'status': 'disconnected'}
        assert CALENDAR_TOKEN not in broker.store.list_names()
        assert CALENDAR_ACCOUNT not in broker.store.list_names()
        assert GMAIL_TOKEN in broker.store.list_names()
        assert 'calendar-private' not in json.dumps((await client.get('/api/activity')).json())


@pytest.mark.asyncio
async def test_access_shows_what_each_agent_may_do_now_without_contacting_a_service(tmp_path):
    async with dashboard(tmp_path) as (client, broker, github, tools):
        registry = broker.agent_registry = AgentRegistry(tmp_path / 'agents.sqlite3')
        broker.temporary_grants = TemporaryGrants(registry)
        reader = registry.register('reader')['agent']['id']
        gone = registry.register('gone')['agent']['id']
        registry.revoke(gone)
        broker.engine = PolicyEngine([
            *({'name': name, 'agent': reader, 'credential': name, 'auto_approve': True, 'escalate': False}
              for name in ('gmail:read', 'gmail:draft', 'gmail:send')),
            {'name': 'rest', 'agent': reader, 'credential': '*', 'auto_approve': False, 'escalate': False}])
        broker.temporary_grants.create(reader, 'github:read', 'allow', 5)
        broker.store.store(GITHUB_TOKEN, 'private-token')
        assert (await tools.execute(reader, 'gmail:read', 'search', query='x'))['ok']
        assert (await tools.execute(reader, 'gmail:read', 'search', query='x'))['ok']
        used = (await client.get('/api/access')).json()['data']['used']
        assert len(used) == 2 and used[0]['at'] > used[1]['at']  # newest first, and never the same moment
        # An approved read is not a use of standing access, whatever the permission is by the time the map asks.
        lease = broker.temporary_grants.create(reader, 'gmail:read', 'ask', 5)
        asked = asyncio.create_task(tools.execute(reader, 'gmail:read', 'search', query='x'))
        while not broker.approvals.waiting():
            await asyncio.sleep(0)
        broker.approvals.resolve(broker.approvals.waiting()[0], True)
        assert (await asked)['ok']
        assert broker.temporary_grants.revoke(lease['id'])

        def contacted(*_, **__):
            raise AssertionError('a service was contacted')
        tools.gmail.call = github.info = contacted
        assert (await client.get('/api/access', headers={'Authorization': ''})).status_code == 401
        response = await client.get('/api/access')
        assert 'private-token' not in response.text
        data = response.json()['data']
        assert [agent['id'] for agent in data['agents']] == [reader]
        # Sending always asks, whatever the policy says; a temporary grant overrides Deny.
        assert data['agents'][0]['access'] == {
            'gmail:read': 'allow', 'gmail:draft': 'allow', 'gmail:send': 'ask',
            'github:read': 'allow', 'github:write': 'deny', 'calendar:read': 'deny', 'calendar:write': 'deny'}
        assert [(item['agent'], item['resource']) for item in data['used']] == [(reader, 'gmail:read')] * 2
        # The sample mailbox counts as connected.
        assert [(service['id'], service['connected']) for service in data['services']] == [
            ('gmail', True), ('github', True), ('calendar', False)]
        # A saved sign-in that the service refused leads nowhere.
        github._suspended = True  # as after a disconnect that could not delete the token
        services = (await client.get('/api/access')).json()['data']['services']
        assert [service['connected'] for service in services] == [True, False, False]
        github._suspended, github.refused = False, True
        services = (await client.get('/api/access')).json()['data']['services']
        assert [service['connected'] for service in services] == [True, False, False]
        # Sending opens the draft first, so without that it would be refused, not asked about.
        lease = broker.temporary_grants.create(reader, 'gmail:send', 'ask', 5)
        rules = broker.engine
        broker.engine = PolicyEngine([{'name': 'none', 'agent': reader, 'credential': '*', 'auto_approve': False, 'escalate': False}])
        assert (await client.get('/api/access')).json()['data']['agents'][0]['access']['gmail:send'] == 'deny'
        assert not (await asyncio.wait_for(tools.send_draft(reader, 'draft-1'), 5))['ok'] and not broker.approvals.waiting()
        broker.engine = rules
        assert broker.temporary_grants.revoke(lease['id'])
        broker.set_mode('manual')
        access = (await client.get('/api/access')).json()['data']['agents'][0]['access']
        assert set(access.values()) == {'ask', 'deny'}


@pytest.mark.asyncio
async def test_app_files_are_served_with_their_type_and_nothing_else_is(tmp_path):
    async with dashboard(tmp_path) as (client, *_):
        for name, kind in [('', 'text/html'), ('/map.js', 'text/javascript'), ('/app.css', 'text/css'),
                           ('/three.module.min.js', 'text/javascript'), ('/figtree.woff2', 'font/woff2')]:
            response = await client.get('/app' + name)
            assert response.status_code == 200 and response.headers['content-type'].startswith(kind)
        for name in ('missing.js', '..%2Fdashboard.py', '%2e%2e%2fstate.py', '.js', 'app'):
            assert (await client.get('/app/' + name)).status_code == 404
