"""Agents can use a linked API key but never receive it or send it anywhere else."""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path

import pytest
import requests
from fastmcp import Client

from broker import state
from broker.api_tools import ApiTools
from broker.integrations.api_proxy import LINKS_NAME, ApiError, ApiLink, ApiLinks, ApiProxy, check_path
from broker.main import build_broker
from broker.mcp_server import build_mcp
from tests.test_dashboard import dashboard
from tests.test_gmail import pending
from tests.test_main import _cfg

KEY = 'sk-secret/key+123'
BASE = 'https://api.example.com/v1'
POLICY = 'policies:\n  - {name: allow, agent: "*", credential: "*", auto_approve: true}\n'


@pytest.fixture
def web(monkeypatch):
    """Records requests at the network boundary, after requests has built them."""
    class Web:
        status, body, headers, error, sent = 200, b'{"ok":true}', {'Content-Type': 'application/json'}, None, []
    web = Web()
    web.sent = []

    def send(self, request, **kwargs):
        web.sent.append(request)
        if web.error:
            raise web.error
        response = requests.Response()
        response.status_code, response.raw, response.request, response.url = web.status, io.BytesIO(web.body), request, request.url
        assert kwargs['stream'] and kwargs['verify'] is not False
        response.headers.update(web.headers)
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    return web


def make(tmp_path, policy=POLICY, **link):
    config = _cfg(tmp_path)
    Path(config.policies_path).write_text(policy)
    broker = build_broker(config, 'pw')
    broker.store.store('my-key', KEY)
    broker.api_links.save('my-key', {'base_url': BASE, **link})
    return broker, ApiTools(broker)


def ask(tools, **values):
    return tools.request('agent', **{'credential': 'my-key', 'method': 'GET', 'path': '/items', **values})


async def approved(broker, coroutine, answer=True):
    task = asyncio.create_task(coroutine)
    request = await pending(broker)
    broker.approvals.resolve(request, answer)
    return request, await task


@pytest.mark.asyncio
async def test_key_is_added_but_never_returned(tmp_path, web):
    broker, tools = make(tmp_path, headers={'X-Version': '7'})
    web.body = json.dumps({'echo': f'Bearer {KEY}', 'b64': base64.b64encode(KEY.encode()).decode()}).encode()
    web.headers = {'Content-Type': 'application/json', 'Link': f'<https://x/?k={KEY}>', 'Set-Cookie': 'a=b'}
    result = await ask(tools, query={'limit': 5, 'tag': ['a', 'b'], 'all': True})
    [sent] = web.sent
    assert sent.url == BASE + '/items?limit=5&tag=a&tag=b&all=true'
    assert sent.headers['Authorization'] == f'Bearer {KEY}' and sent.headers['X-Version'] == '7'
    assert result['ok'] and result['data']['status'] == 200 and 'Set-Cookie' not in str(result)
    log = Path(broker.config.logs_path).read_text()
    for text in (json.dumps(result), log, json.dumps(tools.list_links('agent'))):
        assert KEY not in text and base64.b64encode(KEY.encode()).decode() not in text


@pytest.mark.asyncio
async def test_escaped_key_in_a_response_is_removed(tmp_path, web):
    _, tools = make(tmp_path)
    web.body = b'{"echo":"' + ''.join(f'\\u{ord(char):04x}' for char in KEY).encode() + b'"}'
    assert KEY not in json.dumps(await ask(tools))
    web.body = f'plain {KEY}'.encode()
    assert (await ask(tools))['data']['text'] == 'plain [key removed by AgentGate]'


@pytest.mark.asyncio
async def test_linked_key_is_never_released_even_if_a_policy_allows_it(tmp_path):
    broker, _ = make(tmp_path)
    broker.store.store('other', 'other-value')
    result = await broker.request_credential('agent', 'my-key')
    assert not result['granted'] and result['value'] is None and 'api.request' in result['reason']
    assert (await broker.request_credential('agent', 'other'))['value'] == 'other-value'
    # A link outlives the key it was made for, and a restart.
    broker.store.delete('my-key')
    broker.store.store('my-key', KEY)
    assert not (await build_broker(broker.config, 'pw').request_credential('agent', 'my-key'))['granted']


@pytest.mark.asyncio
async def test_key_linked_while_a_release_waits_is_not_released(tmp_path):
    broker, _ = make(tmp_path)
    broker.api_links.remove('my-key')
    state.write_mode(broker.config.state_path, 'manual')
    task = asyncio.create_task(broker.request_credential('agent', 'my-key'))
    request = await pending(broker)
    broker.api_links.save('my-key', {'base_url': BASE})
    broker.approvals.resolve(request, True)
    assert (await task)['value'] is None


@pytest.mark.parametrize('path', [
    'items', '//evil.example/x', '/../admin', '/a/../../x', '/%2e%2e/admin', '/.%2e/x', '/..;/admin', '/a%2f..%2fx',
    '/a%5c..', '/%252e%252e/x', '/a?b=1', '/a#b', '/a b', '/a\\b', '/a%0d%0aHost:x', '/a%', '/a//b', '/' + 'a' * 2048, None, 7])
def test_paths_that_could_leave_the_address_are_refused(path):
    with pytest.raises(ApiError):
        check_path(path)


@pytest.mark.parametrize('path', ['/', '/items', '/items/', '/users/me@example.com', '/files/a%20b.txt', '/v1/x:run'])
def test_ordinary_paths_are_accepted(path):
    assert check_path(path) == path


@pytest.mark.parametrize('values', [
    {'base_url': 'http://api.example.com'}, {'base_url': 'https://user:pw@api.example.com'}, {'base_url': 'https://'},
    {'base_url': 'https://api.example.com/?a=1'}, {'base_url': 'https://api.example.com/#x'}, {'base_url': 'https://a.com/../b'},
    {'base_url': 'https://\u0430pi.example.com'}, {'base_url': 'https://a.com\\@b.com'}, {'base_url': 'https://a.com:99999'},
    {'base_url': BASE, 'header': 'Host'}, {'base_url': BASE, 'header': 'X: y'}, {'base_url': BASE, 'prefix': 'a\r\nb'},
    {'base_url': BASE, 'headers': {'Cookie': 'x'}}, {'base_url': BASE, 'headers': {'authorization': 'x'}},
    {'base_url': BASE, 'headers': {'A': 'x\ny'}}, {'base_url': BASE, 'headers': {'A': '1', 'a': '2'}},
    {'base_url': BASE, 'allow_writes': 'false'}, {'base_url': BASE, 'extra': 1}, {}, [], None])
def test_unsafe_links_are_refused(values):
    with pytest.raises(ApiError):
        ApiLink.parse(values)


def test_link_address_is_normalised():
    assert ApiLink.parse({'base_url': 'https://API.example.com:443/v1/'}).base_url == BASE


def test_only_stored_usable_keys_can_be_linked(tmp_path):
    broker, _ = make(tmp_path)
    broker.store.update({'short': 'abc', 'lines': 'abcdefgh\nX: y', 'gmail:send': 'abcdefghij'})
    for name in ('missing', 'short', 'lines', 'gmail:send', LINKS_NAME, None):
        with pytest.raises(ApiError):
            broker.api_links.save(name, {'base_url': BASE})


def test_damaged_links_stop_startup_instead_of_releasing_keys(tmp_path):
    broker, _ = make(tmp_path)
    broker.store.store(LINKS_NAME, '{"my-key": {"base_url": "http://x"}}')
    with pytest.raises(ValueError, match='not readable'):
        ApiLinks(broker.store)


def test_failed_link_save_changes_nothing(tmp_path, monkeypatch):
    broker, _ = make(tmp_path)

    def fail(*args):
        raise OSError('disk full')
    monkeypatch.setattr(broker.store, 'store', fail)
    with pytest.raises(OSError):
        broker.api_links.remove('my-key')
    assert 'my-key' in broker.api_links


@pytest.mark.asyncio
async def test_impossible_requests_are_refused_without_asking(tmp_path, web):
    broker, tools = make(tmp_path)
    state.write_mode(broker.config.state_path, 'manual')
    for values in ({'method': 'POST'}, {'method': 'TRACE'}, {'method': 5}, {'body': {}}, {'path': '/../x'},
                   {'credential': 'unknown'}, {'query': 'a=1'}, {'query': {'a': {}}}):
        result = await asyncio.wait_for(ask(tools, **values), 1)
        assert result['ok'] is False, values
    assert not web.sent and broker.escalated_requests == 0


@pytest.mark.asyncio
async def test_change_is_reviewed_exactly_and_sent_once(tmp_path, web):
    broker, tools = make(tmp_path, allow_writes=True)
    values = {'method': 'post', 'body': {'name': 'x'}, 'request_id': 'request-1234567890'}
    assert 'request_id' in (await ask(tools, **{**values, 'request_id': ''}))['reason']
    request, result = await approved(broker, ask(tools, **values))
    assert json.loads(request.details) == {'credential': 'my-key', 'method': 'POST', 'url': BASE + '/items',
                                           'query': [], 'body': {'name': 'x'}}
    assert result['ok'] and json.loads(web.sent[0].body) == {'name': 'x'}
    assert 'already has an attempt' in (await ask(tools, **values))['reason'] and len(web.sent) == 1


@pytest.mark.asyncio
async def test_operator_can_leave_changes_to_policies(tmp_path, web):
    broker, tools = make(tmp_path, allow_writes=True, ask_writes=False)
    for _ in range(2):
        assert (await asyncio.wait_for(ask(tools, method='POST', body=[1]), 2))['ok']
    assert len(web.sent) == 2 and broker.escalated_requests == 0
    deny = POLICY.replace('auto_approve: true', 'auto_approve: false, escalate: false')
    (tmp_path / 'denied').mkdir()
    _, tools = make(tmp_path / 'denied', policy=deny, allow_writes=True, ask_writes=False)
    assert (await ask(tools, method='POST'))['ok'] is False and (await ask(tools))['ok'] is False
    assert len(web.sent) == 2


@pytest.mark.asyncio
async def test_read_that_needs_approval_shows_the_address(tmp_path, web):
    broker, tools = make(tmp_path)
    state.write_mode(broker.config.state_path, 'manual')
    request, result = await approved(broker, ask(tools, query={'q': 'x'}))
    assert json.loads(request.details)['url'] == BASE + '/items' and json.loads(request.details)['query'] == [{'q': 'x'}]
    assert result['ok']
    _, result = await approved(broker, ask(tools), answer=False)
    assert not result['ok'] and len(web.sent) == 1


@pytest.mark.asyncio
async def test_redirects_and_failures_are_not_followed_or_retried(tmp_path, web):
    broker, tools = make(tmp_path, allow_writes=True)
    web.status, web.body, web.headers = 302, b'', {'Location': 'https://evil.example/'}
    result = await ask(tools)
    assert result['data'] == {'status': 302, 'headers': {}} and len(web.sent) == 1
    web.error = requests.ConnectionError(f'secret {KEY}')
    _, result = await approved(broker, ask(tools, method='DELETE', request_id='request-1234567890'))
    assert 'uncertain' in result['reason'] and KEY not in result['reason'] and len(web.sent) == 2


@pytest.mark.asyncio
async def test_large_and_binary_responses_are_bounded(tmp_path, web):
    _, tools = make(tmp_path)
    web.body = b'x' * (1024 * 1024 + 1)
    assert '1 MiB' in (await ask(tools))['reason']
    web.body = b'\xff\xfe\x00'
    assert 'not text' in (await ask(tools))['data']['note']


@pytest.mark.asyncio
async def test_app_manages_links_and_cancels_waiting_work(tmp_path, web):
    async with dashboard(tmp_path) as (client, broker, *_):
        broker.store.store('my-key', KEY)
        waiting = asyncio.create_task(broker.approvals.submit('agent', 'my-key'))
        await asyncio.sleep(0)
        link = {'name': 'my-key', 'base_url': BASE, 'header': 'x-api-key', 'prefix': '', 'headers': {},
                'allow_writes': False, 'ask_writes': True}
        assert (await client.post('/api/api-key-link', json=link)).json()['ok']
        assert await waiting is False
        response = await client.get('/api/api-keys')
        assert response.json()['data']['keys'] == [{'name': 'my-key', 'stored': True,
                                                    'link': {k: v for k, v in link.items() if k != 'name'},
                                                    'key_changed': False}]
        assert KEY not in response.text and '__agentgate' not in response.text
        bad = await client.post('/api/api-key-link', json={**link, 'base_url': 'http://x'})
        assert bad.status_code == 400 and 'https' in bad.json()['reason']
        assert (await client.post('/api/api-key-unlink', json={'name': 'my-key'})).json()['ok']
        assert (await client.post('/api/api-key-unlink', json={'name': 'my-key'})).status_code == 400
        rows = [json.loads(line) for line in Path(broker.config.logs_path).read_text().splitlines()]
        assert [(row['policy_matched'], row['decision']) for row in rows if row['credential_requested'].startswith('api-key:')] == [
            ('link', 'completed'), ('link', 'failed'), ('unlink', 'completed'), ('unlink', 'failed')]


@pytest.mark.asyncio
async def test_mcp_tools_use_the_authenticated_identity(tmp_path, web):
    broker, _ = make(tmp_path)
    async with Client(build_mcp(broker, trusted_agent='demo')) as client:
        assert (await client.call_tool('api.list', {})).data['data'][0]['base_url'] == BASE
        assert (await client.call_tool('api.request', {'credential': 'my-key', 'path': '/items'})).data['ok']
        denied = (await client.call_tool('api.request', {'credential': 'my-key', 'path': '/items', 'agent': 'other'})).data
    assert not denied['ok'] and len(web.sent) == 1
    assert json.loads(Path(broker.config.logs_path).read_text().splitlines()[-1])['agent'] == 'demo'


@pytest.mark.parametrize('wrap', [
    lambda key: 'data: {"k":"' + key.replace('/', '\\/') + '"}\n',
    lambda key: json.dumps({'data': '{"k":"' + key.replace('/', '\\/') + '"}'}),
    lambda key: json.dumps({'data': json.dumps({'data': '{"k":"' + key.replace('/', '\\/') + '"}'})}),
    lambda key: 'data: "' + ''.join(f'\\u{ord(char):04X}' for char in key) + '"',
    lambda key: '?k=' + ''.join(f'%{ord(char):02x}' for char in key),
    lambda key: json.dumps({key: '\\' + key}),
])
def test_escaped_key_is_removed_from_streamed_and_nested_json(wrap):
    from types import SimpleNamespace
    from broker.integrations.api_proxy import _KeyRemover
    key = 'sk/ab+cd/ef=12345'
    response = SimpleNamespace(status_code=200, headers={})
    shown = str(ApiProxy._result(response, wrap(key).encode(), _KeyRemover(key)))
    assert '[key removed by AgentGate]' in shown
    assert '12345' not in shown and '%35' not in shown and '0035' not in shown


@pytest.mark.parametrize('key', ['ab\\cd\\\\efgh', 'abcdefgh\\', '\\' * 9, 'user"name\\u'])
def test_key_with_backslashes_is_removed(key):
    from broker.integrations.api_proxy import _KeyRemover
    remover = _KeyRemover(key)
    assert remover.text(f'<{key}>') == '<[key removed by AgentGate]>'
    assert remover.text(json.dumps([key])) == '["[key removed by AgentGate]"]'
    assert remover.json({'a': key, 'b': 'kept'}) == {'a': '[key removed by AgentGate]', 'b': 'kept'}


def test_key_removal_stays_fast_on_hostile_text():
    import time
    from broker.integrations.api_proxy import _KeyRemover
    started = time.monotonic()
    _KeyRemover('\\' * 20 + 'abcdefgh').text('\\' * 200_000)
    assert time.monotonic() - started < 20


@pytest.mark.asyncio
async def test_replaced_key_is_not_sent_until_the_link_is_saved_again(tmp_path, web):
    broker, tools = make(tmp_path)
    broker.store.store('my-key', 'another-account-key')
    reopened = build_broker(broker.config, 'pw')
    tools = ApiTools(reopened)
    result = await ask(tools)
    assert not result['ok'] and 'save the link again' in result['reason'] and not web.sent
    assert (await reopened.request_credential('agent', 'my-key'))['value'] is None
    reopened.api_links.save('my-key', {'base_url': BASE})
    assert (await ask(tools))['ok'] and web.sent[0].headers['Authorization'] == 'Bearer another-account-key'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,policy', [('manual', POLICY), ('auto', POLICY.replace('auto_approve: true', 'auto_approve: false'))])
async def test_every_approved_change_needs_a_request_id(tmp_path, web, mode, policy):
    broker, tools = make(tmp_path, policy, allow_writes=True, ask_writes=False)
    broker.set_mode(mode)
    refused = await ask(tools, method='POST', body={})
    assert not refused['ok'] and 'request_id' in refused['reason'] and not broker.approvals.waiting()
    _, result = await approved(broker, ask(tools, method='POST', body={}, request_id='request-1234567890'))
    assert result['ok']
    assert not (await ask(tools, method='POST', body={}, request_id='request-1234567890'))['ok'] and len(web.sent) == 1


@pytest.mark.asyncio
async def test_approval_shows_where_each_query_name_ends(tmp_path, web):
    broker, tools = make(tmp_path)
    broker.set_mode('manual')
    request, _ = await approved(broker, ask(tools, query={'a=b': 'c', 'a': 'b=c'}))
    assert json.loads(request.details)['query'] == [{'a=b': 'c'}, {'a': 'b=c'}]


def test_agent_sees_only_links_it_may_use(tmp_path):
    policy = ('policies:\n  - {name: refuse, agent: blocked, credential: my-key, auto_approve: false, escalate: false}\n'
              '  - {name: allow, agent: "*", credential: "*", auto_approve: true}\n')
    _, tools = make(tmp_path, policy)
    assert tools.list_links('blocked') == [] and len(tools.list_links('agent')) == 1


@pytest.mark.asyncio
async def test_escaped_link_address_still_works(tmp_path, web):
    broker, tools = make(tmp_path)
    broker.api_links.save('my-key', {'base_url': 'https://api.example.com/v%31/%7euser'})
    assert (await ask(tools))['ok'] and web.sent[0].url == 'https://api.example.com/v1/~user/items'


@pytest.mark.asyncio
async def test_large_redirect_is_not_read_into_memory(tmp_path, web):
    broker, tools = make(tmp_path)
    web.status, web.headers, web.body = 302, {'Location': 'https://elsewhere.example/'}, b'a' * 5_000_000
    result = await ask(tools)
    assert not result['ok'] and '1 MiB' in result['reason'] and len(web.sent) == 1


@pytest.mark.parametrize('start', [b'HTTP/1.1 200 OK\r\nX-Slow: ', b'HTTP/1.1 200 OK\r\n\r\n'])
def test_deadline_stops_a_reply_that_trickles_in(monkeypatch, start):
    import socket
    import threading
    import time
    from broker.integrations.api_proxy import _Adapter
    server, stop = socket.create_server(('127.0.0.1', 0)), threading.Event()

    def serve():
        connection, _ = server.accept()
        with connection:
            connection.recv(4096)
            try:
                connection.sendall(start)
                while not stop.wait(0.05):
                    connection.sendall(b'a')
            except OSError:
                pass
    threading.Thread(target=serve, daemon=True).start()
    adapter, started = _Adapter(), time.monotonic()
    request = requests.Request('GET', f'http://127.0.0.1:{server.getsockname()[1]}/').prepare()
    try:
        with adapter.deadline(0.5):
            try:
                adapter.send(request, stream=True, timeout=(5, 5), proxies={}).content
            except requests.RequestException:
                pass
        assert adapter.expired and time.monotonic() - started < 4
    finally:
        stop.set()
        adapter.close()
        server.close()
