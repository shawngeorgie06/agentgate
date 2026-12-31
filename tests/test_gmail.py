import asyncio
import base64
import dataclasses
import json
import threading
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from broker.gmail_tools import GmailTools, register_gmail_tools
from broker.integrations.gmail import Gmail, GmailError, TOKEN_NAME, SCOPES, describe_message
from broker.main import build_broker
from broker.policy_engine import PolicyEngine
from tests.test_main import _cfg


def raw_message(body='Hello!', to='recipient@example.test'):
    message = EmailMessage()
    message['To'] = to
    message['Subject'] = 'Test subject'
    message.set_content(body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode()


class FakeService:
    def __init__(self):
        self.calls = []
        self.raw = raw_message()
        self.error = None

    def users(self):
        return self

    def getProfile(self, **kwargs):
        self.calls.append(('account', 'getProfile', kwargs))
        return SimpleNamespace(execute=lambda: {'emailAddress': 'me@example.test'})

    def messages(self):
        self.endpoint = 'messages'
        return self

    def drafts(self):
        self.endpoint = 'drafts'
        return self

    def get(self, **kwargs):
        self.calls.append((self.endpoint, 'get', kwargs))
        result = {'id': 'message-1', 'raw': self.raw, 'threadId': 'thread-1'}
        return SimpleNamespace(execute=lambda: {'id': 'draft-1', 'message': result} if self.endpoint == 'drafts' else result)

    def list(self, **kwargs):
        self.calls.append((self.endpoint, 'list', kwargs))
        return SimpleNamespace(execute=lambda: {'messages': [{'id': 'message-1'}], 'nextPageToken': 'next'})

    def create(self, **kwargs):
        self.calls.append((self.endpoint, 'create', kwargs))
        return SimpleNamespace(execute=lambda: {'id': 'draft-1'})

    def send(self, **kwargs):
        self.calls.append((self.endpoint, 'send', kwargs))
        def execute():
            if self.error:
                raise self.error
            return {'id': 'sent-1'}
        return SimpleNamespace(execute=execute)


def make_tools(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    broker.engine = PolicyEngine([{
        'name': 'local-gmail', 'agent': 'local-agent', 'credential': '*',
        'auto_approve': True, 'escalate': False,
    }])
    service = FakeService()
    gmail = Gmail(broker.store, service_factory=lambda: service)
    return broker, service, gmail, GmailTools(broker, gmail)


async def pending(broker):
    async with asyncio.timeout(3):
        while broker.approvals.get_pending() is None:
            await asyncio.sleep(0.01)
    return broker.approvals.get_pending()


@pytest.mark.asyncio
async def test_mcp_search_read_and_create_draft(tmp_path):
    broker, service, gmail, _ = make_tools(tmp_path)
    mcp = FastMCP('Gmail test')
    register_gmail_tools(mcp, broker, gmail, trusted_agent='local-agent')
    async with Client(mcp) as client:
        search = (await client.call_tool('gmail.search', {'agent': 'local-agent', 'query': 'is:unread'})).data
        assert search['data']['messages'][0]['id'] == 'message-1'
        read = (await client.call_tool('gmail.read', {'agent': 'local-agent', 'message_id': 'message-1'})).data
        assert read['data']['parts'][0]['content'] == 'Hello!\n'
        assert not {'forwarded', 'outside'} & set(read['data'])  # only a send review shows these
        draft = (await client.call_tool('gmail.draft', {
            'agent': 'local-agent', 'to': 'recipient@example.test', 'subject': 'Subject', 'body': 'Body',
        })).data
        assert draft['data']['id'] == 'draft-1'
    assert not any(call[1] == 'send' for call in service.calls)
    assert 'Body' not in open(broker.config.logs_path).read()


@pytest.mark.asyncio
async def test_standalone_registration_requires_explicit_trusted_identity(tmp_path):
    broker, service, gmail, _ = make_tools(tmp_path)
    mcp = FastMCP('Untrusted Gmail test')
    register_gmail_tools(mcp, broker, gmail)
    async with Client(mcp) as client:
        result = (await client.call_tool('gmail.search', {
            'agent': 'local-agent', 'query': 'is:unread',
        })).data
    assert result['ok'] is False
    assert not service.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('approve', [True, False])
async def test_send_requires_approval_even_under_auto_policy(tmp_path, approve):
    broker, service, _, tools = make_tools(tmp_path)
    task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    request = await pending(broker)
    preview = json.loads(request.details)
    assert preview['to'] == ['recipient@example.test']
    assert preview['subject'] == 'Test subject'
    assert preview['parts'][0]['content'] == 'Hello!\n'
    assert request.credential == 'gmail:send'
    assert not any(call[1] == 'send' for call in service.calls)
    approved_raw = service.raw
    # Simulate the draft changing in Gmail while approval is pending.
    service.raw = raw_message('Modified after review', 'other@example.test')
    broker.approvals.resolve(request, approve)
    result = await task
    assert result['ok'] is approve
    sends = [call for call in service.calls if call[1] == 'send']
    assert len(sends) == int(approve)
    if approve:
        assert sends[0][2]['body']['raw'] == approved_raw
        assert result['draft_retained'] is True
    audit = open(broker.config.logs_path).read()
    assert 'recipient@example.test' not in audit
    assert 'Hello!' not in audit


@pytest.mark.asyncio
async def test_revocation_while_send_approval_is_pending_blocks_dispatch(tmp_path):
    broker, service, _, tools = make_tools(tmp_path)
    active = True
    task = asyncio.create_task(tools.send_draft(
        'local-agent', 'draft-1', identity_guard=lambda: active
    ))
    request = await pending(broker)
    assert request.credential == 'gmail:send'
    active = False
    broker.approvals.resolve(request, True)
    result = await task
    assert result['ok'] is False
    assert 'denied or approval timed out' in result['reason']
    assert not any(call[1] == 'send' for call in service.calls)


@pytest.mark.asyncio
async def test_revocation_while_waiting_for_gmail_transport_lock_blocks_dispatch(tmp_path):
    broker, service, gmail, tools = make_tools(tmp_path)
    active = True
    waiting_for_transport = threading.Event()
    original_call = gmail.call

    def blocked_call(operation, **kwargs):
        if operation == 'send':
            waiting_for_transport.set()
        return original_call(operation, **kwargs)

    gmail.call = blocked_call
    task = asyncio.create_task(tools.send_draft(
        'local-agent', 'draft-1', identity_guard=lambda: active
    ))
    request = await pending(broker)
    gmail._lock.acquire()
    broker.approvals.resolve(request, True)
    assert await asyncio.to_thread(waiting_for_transport.wait, 3)
    active = False
    gmail._lock.release()
    result = await task
    assert result['ok'] is False
    assert 'no longer active' in result['reason']
    assert not any(call[1] == 'send' for call in service.calls)
    assert 'draft-1' not in tools._sent_drafts


@pytest.mark.asyncio
async def test_trusted_operator_send_uses_operator_actor_and_always_escalates(tmp_path):
    broker, service, _, tools = make_tools(tmp_path)
    broker.engine = PolicyEngine([{
        'name': 'deny-operator', 'agent': 'operator', 'credential': '*',
        'auto_approve': False, 'escalate': False,
    }])
    task = asyncio.create_task(tools.send_draft(
        'ignored-actor-name', 'draft-1', trusted_operator=True,
    ))
    request = await pending(broker)
    assert request.agent == 'operator'
    assert request.credential == 'gmail:send'
    assert json.loads(request.details)['draft_id'] == 'draft-1'
    broker.approvals.resolve(request, True)
    assert (await task)['ok'] is True
    audit = open(broker.config.logs_path).read()
    assert '"agent": "operator"' in audit


@pytest.mark.asyncio
async def test_timeout_does_not_send(tmp_path):
    broker, service, _, tools = make_tools(tmp_path)
    broker.config = dataclasses.replace(broker.config, escalation_timeout_seconds=0.01)
    result = await tools.send_draft('local-agent', 'draft-1')
    assert not result['ok']
    assert not any(call[1] == 'send' for call in service.calls)
    assert broker.approvals.pending_count() == 0


@pytest.mark.asyncio
async def test_internal_google_credentials_never_exported(tmp_path):
    broker, _, _, _ = make_tools(tmp_path)
    broker.store.store(TOKEN_NAME, 'secret-refresh-token')
    result = await broker.request_credential('local-agent', TOKEN_NAME)
    assert result['granted'] is False
    assert result['value'] is None
    assert 'secret-refresh-token' not in open(broker.config.logs_path).read()


@pytest.mark.asyncio
async def test_explicit_deny_never_calls_gmail(tmp_path):
    broker, service, _, tools = make_tools(tmp_path)
    broker.engine = PolicyEngine([{
        'name': 'deny', 'agent': '*', 'credential': '*', 'auto_approve': False, 'escalate': False,
    }])
    result = await tools.execute('local-agent', 'gmail:read', 'search', query='secret')
    assert not result['ok']
    assert service.calls == []


@pytest.mark.asyncio
async def test_duplicate_send_attempt_blocked_across_tool_restart(tmp_path):
    broker, service, gmail, tools = make_tools(tmp_path)
    task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    broker.approvals.resolve(await pending(broker), True)
    assert (await task)['ok']
    restarted = GmailTools(broker, gmail)
    assert not (await restarted.send_draft('local-agent', 'draft-1'))['ok']
    assert len([call for call in service.calls if call[1] == 'send']) == 1


@pytest.mark.asyncio
async def test_send_http_error_is_sanitized_and_not_retried(tmp_path):
    broker, service, gmail, tools = make_tools(tmp_path)
    service.error = HttpError(SimpleNamespace(status=503, reason='Error'), b'{"error":"secret-value"}')
    task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert not result['ok']
    assert 'secret-value' not in result['reason']
    assert 'uncertain' in result['reason']
    assert json.loads(open(broker.config.logs_path).read().splitlines()[-1])['decision'] == 'uncertain'
    assert not (await GmailTools(broker, gmail).send_draft('local-agent', 'draft-1'))['ok']
    assert len([call for call in service.calls if call[1] == 'send']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['auto', 'manual'])
@pytest.mark.parametrize('name', ['gmail:send', 'gmail:read', 'github:write', 'calendar:write', 'policy.add:x'])
async def test_a_key_named_like_an_action_is_never_released(tmp_path, mode, name):
    # Approving it would read as approving the action, but would hand over the key.
    broker = build_broker(_cfg(tmp_path), 'pw')
    broker.store.store(name, 'secret-key')
    broker.set_mode(mode)
    result = await asyncio.wait_for(broker.request_credential('local-agent', name), 2)
    assert not result['granted'] and result['value'] is None
    assert not broker.approvals.waiting()


def test_unconnected_gmail_returns_actionable_error(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    with pytest.raises(GmailError, match='not connected'):
        Gmail(broker.store).call('search', query='test')


def test_refresh_tokens_stay_encrypted_and_refresh_runs_once(tmp_path, monkeypatch):
    broker, service, _, _ = make_tools(tmp_path)
    broker.store.store(TOKEN_NAME, json.dumps({
        'token': 'access-secret', 'refresh_token': 'refresh-secret',
        'client_id': 'client', 'client_secret': 'client-secret',
    }))
    from broker.integrations import gmail as module
    refreshed = []
    class FakeCredentials:
        def __init__(self, **kwargs):
            assert kwargs['refresh_token'] == 'refresh-secret'
            assert kwargs['token_uri'] == module.TOKEN_URI
            self.valid = False
        def refresh(self, request):
            refreshed.append(True)
            self.valid = True
        def to_json(self):
            return '{"refresh_token":"rotated-refresh-secret"}' 
    monkeypatch.setattr(module, 'Credentials', FakeCredentials)
    monkeypatch.setattr(module, 'AuthorizedHttp', lambda *a, **k: object())
    monkeypatch.setattr(module, 'build', lambda *a, **k: service)
    gmail = Gmail(broker.store)
    gmail.call('search', query='test')
    gmail.call('search', query='test')
    assert refreshed == [True]
    assert json.loads(broker.store.retrieve(TOKEN_NAME))['refresh_token'] == 'rotated-refresh-secret'
    encrypted = open(broker.config.credentials_path).read()
    for secret in ('access-secret', 'refresh-secret', 'client-secret'):
        assert secret not in encrypted


def test_revoked_token_error_does_not_leak_details(tmp_path):
    broker, _, _, _ = make_tools(tmp_path)
    def failure():
        raise RefreshError('sensitive-provider-details')
    with pytest.raises(GmailError, match='Reconnect Gmail') as error:
        Gmail(broker.store, failure).call('search', query='test')
    assert 'sensitive-provider-details' not in str(error.value)


@pytest.mark.parametrize('to,subject', [('x\nBcc: bad@example.test', 'ok'), ('x@example.test', 'x\r\nInjected: yes')])
def test_header_injection_rejected(tmp_path, to, subject):
    _, service, gmail, _ = make_tools(tmp_path)
    with pytest.raises(GmailError, match='headers'):
        gmail.call('draft', to=to, subject=subject, body='test')
    assert service.calls == []


@pytest.mark.asyncio
async def test_canceled_approval_removed_from_queue(tmp_path):
    broker, _, _, tools = make_tools(tmp_path)
    task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    await pending(broker)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.approvals.pending_count() == 0
    assert not broker.approvals._queue


def test_connect_stores_google_credentials_encrypted(tmp_path, monkeypatch):
    from broker.integrations import gmail as module
    broker, _, _, _ = make_tools(tmp_path)
    arguments = {}
    credentials = SimpleNamespace(
        refresh_token='refresh-secret', granted_scopes=SCOPES,
        to_json=lambda: '{"refresh_token":"refresh-secret"}',
    )
    class Flow:
        @staticmethod
        def from_client_secrets_file(client_file, scopes, **kwargs):
            assert scopes == SCOPES
            assert kwargs['autogenerate_code_verifier']
            return Flow()
        def run_local_server(self, **kwargs):
            arguments.update(kwargs)
            return credentials
    profile = SimpleNamespace(execute=lambda: {'emailAddress': 'user@example.test'})
    fake = SimpleNamespace(users=lambda: SimpleNamespace(getProfile=lambda **kwargs: profile))
    monkeypatch.setattr(module, 'InstalledAppFlow', Flow)
    monkeypatch.setattr(module, 'AuthorizedHttp', lambda *a, **k: object())
    monkeypatch.setattr(module, 'build', lambda *a, **k: fake)
    assert module.connect('client.json', broker.store) == 'user@example.test'
    assert arguments['host'] == '127.0.0.1'
    assert arguments['port'] == 0
    assert arguments['access_type'] == 'offline'
    assert 'refresh-secret' not in open(broker.config.credentials_path).read()
    assert json.loads(broker.store.retrieve(TOKEN_NAME))['refresh_token'] == 'refresh-secret'


def test_connect_requires_offline_authorization(tmp_path, monkeypatch):
    from broker.integrations import gmail as module
    broker, _, _, _ = make_tools(tmp_path)
    credentials = SimpleNamespace(refresh_token=None)
    flow = SimpleNamespace(run_local_server=lambda **kwargs: credentials)
    monkeypatch.setattr(module.InstalledAppFlow, 'from_client_secrets_file', lambda *a, **k: flow)
    with pytest.raises(GmailError, match='offline'):
        module.connect('client.json', broker.store)
    assert TOKEN_NAME not in broker.store.list_names()


WRITES = [
    ('messages/send', 'send', {'snapshot': {'raw': raw_message()}}),
    ('drafts', 'draft', {'to': 'b@example.test', 'subject': 'Hi', 'body': 'Hello'}),
    ('drafts', 'reply_draft', {'message_id': 'message-1', 'body': 'Hello'}),
]


@pytest.mark.parametrize('path,operation,arguments', WRITES)
def test_send_transport_does_not_replay_after_response_loss(tmp_path, monkeypatch, path, operation, arguments):
    """Exercise the real requests transport against a local server losing its response."""
    import threading
    import requests
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from broker.integrations import gmail as module

    attempts = []
    class DropResponse(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            attempts.append(True)
            self.close_connection = True
        def log_message(self, *args):
            pass
    server = HTTPServer(('127.0.0.1', 0), DropResponse)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    real_post = requests.post
    def local_post(url, **kwargs):
        assert url == f'https://gmail.googleapis.com/gmail/v1/users/me/{path}'
        assert kwargs['allow_redirects'] is False
        assert kwargs['timeout'] == 30
        # Only the test changes the destination; production uses fixed Google URL.
        return real_post(f'http://127.0.0.1:{server.server_port}/send', **kwargs)
    monkeypatch.setattr(module.requests, 'post', local_post)
    broker, service, _, _ = make_tools(tmp_path)
    service.raw = reply_source()
    gmail = Gmail(broker.store)
    gmail._credentials = SimpleNamespace(token='dummy-token', valid=True)
    gmail._service = service
    gmail._refresh = lambda: None
    try:
        with pytest.raises(GmailError, match='could not be reached'):
            gmail.call(operation, **arguments)
        assert attempts == [True]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


@pytest.mark.parametrize('path,operation,arguments', WRITES)
def test_a_write_renews_the_token_before_dispatch_without_retry(tmp_path, monkeypatch, path, operation, arguments):
    from broker.integrations import gmail as module
    broker, service, _, _ = make_tools(tmp_path)
    service.raw = reply_source()
    gmail = Gmail(broker.store)
    gmail._credentials = SimpleNamespace(token='old-token', valid=True)
    gmail._service = service
    events = []
    def refresh():
        events.append('refresh')
        gmail._credentials.token = 'fresh-token'
    def post(url, **kwargs):
        events.append('send')
        assert kwargs['headers']['Authorization'] == 'Bearer fresh-token'
        return SimpleNamespace(status_code=401)
    gmail._refresh = refresh
    monkeypatch.setattr(module.requests, 'post', post)
    with pytest.raises(GmailError, match='authorization needs renewal') as caught:
        gmail.call(operation, **arguments)
    assert events == ['refresh', 'send'] and caught.value.nothing_happened
    assert not [call for call in service.calls if call[1] in ('create', 'send')]  # never through the library that repeats
    assert gmail.refused  # so the map stops showing Gmail as connected


def test_describe_message_exposes_reply_to():
    from email.message import EmailMessage
    import base64
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message['Reply-To'] = 'other@example.com'
    message.set_content('Hi')
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')
    assert describe_message(raw)['reply_to'] == ['other@example.com']


def test_describe_message_exposes_top_level_type_and_header_names():
    from email.message import EmailMessage
    import base64
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message['Mail-Followup-To'] = 'other@example.com'
    message.set_content('Hi')
    message.add_attachment(b'data', maintype='application', subtype='pdf', disposition='inline')
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')
    described = describe_message(raw)
    assert described['content_type'] == 'multipart/mixed'
    assert ['mail-followup-to', 'other@example.com'] in described['headers']
    assert {'to', 'content-type'} <= {name for name, _value in described['headers']}


def test_describe_message_lists_unnamed_and_forwarded_content():
    from email.message import EmailMessage
    import base64
    inner = EmailMessage()
    inner['Subject'] = 'Forwarded'
    inner.set_content('Inner text')
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message.set_content('Hi')
    message.add_attachment(b'data', maintype='image', subtype='png', disposition='inline')
    message.add_attachment(inner, disposition='inline')
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')
    described = describe_message(raw)
    assert described['attachments'] == [{'filename': None, 'type': 'image/png'},
                                        {'filename': None, 'type': 'message/rfc822'}]
    assert [part['content'].strip() for part in described['parts']] == ['Hi', 'Inner text']


def test_describe_message_reports_raw_unfolded_header_values():
    from email.message import EmailMessage
    import base64
    message = EmailMessage()
    message['To'] = 'bob@example.com (hidden)'
    message['Subject'] = 'word ' * 20 + 'end'
    message.set_content('Hi')
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode('ascii')
    headers = describe_message(raw)['headers']
    assert ['to', 'bob@example.com (hidden)'] in headers
    assert ['subject', 'word ' * 20 + 'end'] in headers


def raw_bytes_as_gmail_stores(message_bytes):
    return base64.urlsafe_b64encode(message_bytes).decode('ascii')


@pytest.mark.parametrize('body, kwargs, encoding', [
    ('Héllo', {}, '8bit'),
    ('Héllo ' * 40, {'cte': 'base64'}, 'base64'),
    ('Héllo ' * 40, {'cte': 'quoted-printable'}, 'quoted-printable'),
])
def test_describe_message_strict_encoding_true_for_python_encoded_drafts(body, kwargs, encoding):
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message['Subject'] = 'Hi'
    message.set_content(body, **kwargs)
    assert message['Content-Transfer-Encoding'] == encoding
    assert describe_message(raw_bytes_as_gmail_stores(message.as_bytes()))['strict_encoding'] is True


def test_describe_message_strict_encoding_true_for_ascii_draft():
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message['Subject'] = 'Hi'
    message.set_content('Hello team')
    assert message['Content-Transfer-Encoding'] == '7bit'
    described = describe_message(raw_bytes_as_gmail_stores(message.as_bytes()))
    assert described['strict_encoding'] is True


@pytest.mark.parametrize('encoding, body', [('Base64', 'SGVsbG8=\r\n'), ('QUOTED-PRINTABLE', 'a=3D b\r\n')])
def test_describe_message_strict_encoding_true_for_any_case_of_known_encoding(encoding, body):
    headers = ('To: bob@example.com\r\nSubject: Hi\r\nMIME-Version: 1.0\r\n'
               'Content-Type: text/plain; charset="utf-8"\r\n'
               f'Content-Transfer-Encoding: {encoding}\r\n\r\n')
    described = describe_message(raw_bytes_as_gmail_stores((headers + body).encode('ascii')))
    assert described['strict_encoding'] is True


def test_describe_message_strict_encoding_false_for_duplicate_transfer_encoding_headers():
    headers = ('To: bob@example.com\r\nSubject: Hi\r\nMIME-Version: 1.0\r\n'
               'Content-Type: text/plain; charset="utf-8"\r\n'
               'Content-Transfer-Encoding: 7bit\r\nContent-Transfer-Encoding: base64\r\n\r\n')
    described = describe_message(raw_bytes_as_gmail_stores((headers + 'SGVsbG8=\r\n').encode('ascii')))
    assert described['strict_encoding'] is False


@pytest.mark.parametrize('encoding, body', [
    ('base64', 'SGVs*bG8=\r\n'),
    ('base64', 'SGk=SGVsbG8=\r\n'),
    ('quoted-printable', 'a =3d b\r\n'),
    ('quoted-printable', 'a = b\r\n'),
    ('quoted-printable', 'a \r\n'),
    ('x-uuencode', 'hello\r\n'),
])
def test_describe_message_strict_encoding_false_for_loose_bodies(encoding, body):
    headers = ('To: bob@example.com\r\nSubject: Hi\r\nMIME-Version: 1.0\r\n'
               'Content-Type: text/plain; charset="utf-8"\r\n'
               f'Content-Transfer-Encoding: {encoding}\r\n\r\n')
    described = describe_message(raw_bytes_as_gmail_stores((headers + body).encode('ascii')))
    assert described['strict_encoding'] is False


def reply_source(reply_to='Taylor <reply@example.test>', message_id='<interview@example.test>'):
    message = EmailMessage()
    message['From'] = 'Recruiting <jobs@example.test>'
    message['Reply-To'] = reply_to
    message['Subject'] = 'Interview'
    message['Message-ID'] = message_id
    message.set_content('Are you available Friday?')
    return base64.urlsafe_b64encode(message.as_bytes()).decode()


@pytest.mark.asyncio
async def test_reply_draft_uses_source_recipient_and_thread_without_sending(tmp_path):
    broker, service, gmail, tools = make_tools(tmp_path)
    service.raw = reply_source()
    result = await tools.create_reply_draft('local-agent', 'message-1', 'Friday works.')
    assert result['ok'] and result['data']['to'] == 'reply@example.test'
    create = next(args for endpoint, operation, args in service.calls if operation == 'create')
    payload = create['body']['message']
    assert payload['threadId'] == 'thread-1'
    preview = describe_message(payload['raw'])
    assert preview['to'] == ['reply@example.test'] and not preview['cc'] and not preview['bcc']
    assert ['in-reply-to', '<interview@example.test>'] in preview['headers']
    assert ['references', '<interview@example.test>'] in preview['headers']
    assert not any(operation == 'send' for _, operation, _ in service.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('resource', ['gmail:read', 'gmail:draft'])
async def test_reply_draft_requires_both_read_and_draft_permission(tmp_path, resource):
    broker, service, gmail, tools = make_tools(tmp_path)
    broker.engine = PolicyEngine([
        {'name': 'deny', 'agent': 'local-agent', 'credential': resource, 'auto_approve': False, 'escalate': False},
        {'name': 'allow', 'agent': 'local-agent', 'credential': '*', 'auto_approve': True, 'escalate': False},
    ])
    result = await tools.create_reply_draft('local-agent', 'message-1', 'Friday works.')
    assert not result['ok'] and not service.calls


@pytest.mark.parametrize('reply_to', ['a@example.test, b@example.test', 'not-an-address', ''])
def test_reply_draft_rejects_ambiguous_or_invalid_address(tmp_path, reply_to):
    _, service, gmail, _ = make_tools(tmp_path)
    service.raw = reply_source(reply_to=reply_to)
    with pytest.raises(GmailError):
        gmail.call('reply_draft', message_id='message-1', body='Friday works.')
    assert not any(operation == 'create' for _, operation, _ in service.calls)


@pytest.mark.parametrize('header', [b'Message-ID: <one\xff@example.test>', 'Message-ID: <oné@example.test>'.encode(),
                                    b'Message-ID: <one@example.test>\r\nReferences: <zero\xff@example.test>',
                                    b'Message-ID: <one@example.test>\r\nReply-To: a\xff@example.test',
                                    b'Message-ID: <one@example.test>\r\nReply-To: =?utf-8?Q?=FF?= <b@example.test>',
                                    b'Message-ID: <one@example.test>\r\nReply-To: =?nope?Q?a?= <b@example.test>',
                                    b'Message-ID: <one@example.test>\r\nReply-To: =?utf-8?B?!!!!?= <b@example.test>',
                                    b'Message-ID: <one@example.test>\r\nReply-To: =?utf-8?B?Sm9zw6k?= <b@example.test>'])
def test_reply_draft_refuses_headers_it_cannot_copy_exactly(tmp_path, header):
    _, service, gmail, _ = make_tools(tmp_path)
    service.raw = base64.urlsafe_b64encode(b'From: a@example.test\r\n' + header + b'\r\n\r\nHi').decode()
    with pytest.raises(GmailError, match='cannot be copied exactly'):
        gmail.call('reply_draft', message_id='message-1', body='Friday works.')
    assert not [call for call in service.calls if call[1] == 'create']


@pytest.mark.parametrize('sender', ['José <b@example.test>', '=?utf-8?Q?Jos=C3=A9?= <b@example.test>'])
def test_reply_draft_accepts_a_sender_name_that_is_not_ascii(tmp_path, sender):
    _, service, gmail, _ = make_tools(tmp_path)
    service.raw = base64.urlsafe_b64encode(f'From: {sender}\r\nMessage-ID: <one@example.test>\r\n\r\nHi'.encode()).decode()
    assert gmail.call('reply_draft', message_id='message-1', body='Friday works.')['to'] == 'b@example.test'


def test_reply_draft_rechecks_access_after_source_read_before_creation(tmp_path):
    from broker.gmail_tools import IdentityError
    _, service, gmail, _ = make_tools(tmp_path)
    service.raw = reply_source()
    checks = []
    def guard():
        checks.append(True)
        if len(checks) == 2:
            raise IdentityError()
    with pytest.raises(IdentityError):
        gmail.call('reply_draft', message_id='message-1', body='Friday works.', before_dispatch=guard)
    assert len(checks) == 2
    assert not any(operation == 'create' for _, operation, _ in service.calls)


def test_reply_draft_preserves_reference_chain_and_falls_back_to_from(tmp_path):
    _, service, gmail, _ = make_tools(tmp_path)
    message = EmailMessage()
    message['From'] = 'Taylor <taylor@example.test>'
    message['Subject'] = 'Re: Interview'
    message['Message-ID'] = '<current@example.test>'
    message['References'] = '<first@example.test> <second@example.test>'
    message.set_content('Interview details.')
    service.raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    result = gmail.call('reply_draft', message_id='message-1', body='Friday works.')
    assert result['to'] == 'taylor@example.test' and result['subject'] == 'Re: Interview'
    created = next(args for _, operation, args in service.calls if operation == 'create')
    preview = describe_message(created['body']['message']['raw'])
    assert ['references', '<first@example.test> <second@example.test> <current@example.test>'] in preview['headers']


@pytest.mark.asyncio
async def test_reply_draft_policy_change_during_source_fetch_blocks_create(tmp_path):
    broker, service, gmail, tools = make_tools(tmp_path)
    service.raw = reply_source()
    original = service.get
    def revoked_get(**kwargs):
        result = original(**kwargs)
        def execute():
            broker.policy_revision += 1
            return result.execute()
        return SimpleNamespace(execute=execute)
    service.get = revoked_get
    result = await tools.create_reply_draft('local-agent', 'message-1', 'Friday works.')
    assert not result['ok']
    assert not any(operation == 'create' for _, operation, _ in service.calls)


@pytest.mark.parametrize('label', ['SENT', 'DRAFT'])
def test_reply_draft_rejects_outbound_and_draft_sources(tmp_path, label):
    _, service, gmail, _ = make_tools(tmp_path)
    service.raw = reply_source()
    original_get = service.get
    def labeled_get(**kwargs):
        result = original_get(**kwargs)
        def execute():
            return result.execute() | {'labelIds': [label]}
        return SimpleNamespace(execute=execute)
    service.get = labeled_get
    with pytest.raises(GmailError, match='received email'):
        gmail.call('reply_draft', message_id='message-1', body='Following up.')
    assert not any(operation == 'create' for _, operation, _ in service.calls)


def test_reply_draft_rejects_own_account_as_reply_recipient(tmp_path):
    _, service, gmail, _ = make_tools(tmp_path)
    message = EmailMessage()
    message['From'] = 'Me <me@example.test>'
    message['To'] = 'landlord@example.test'
    message['Subject'] = 'Lease question'
    message['Message-ID'] = '<lease@example.test>'
    message.set_content('A question about my lease.')
    service.raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    with pytest.raises(GmailError, match='own account'):
        gmail.call('reply_draft', message_id='message-1', body='Following up.')
    assert not any(operation == 'create' for _, operation, _ in service.calls)


@pytest.mark.asyncio
async def test_reply_validation_failure_reports_definite_non_creation(tmp_path):
    _, service, gmail, tools = make_tools(tmp_path)
    service.raw = reply_source(reply_to='a@example.test, b@example.test')
    result = await tools.create_reply_draft('local-agent', 'message-1', 'Friday works.')
    assert result['code'] == 'draft_not_created' and 'unambiguous reply address' in result['reason']
    assert not any(operation == 'create' for _, operation, _ in service.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['revoke', 'disconnect'])
async def test_search_completed_after_access_change_returns_no_data(tmp_path, change):
    from broker.connections import GmailConnection
    broker, service, gmail, tools = make_tools(tmp_path)
    active = {'value': True}
    original = service.list

    def late_list(**kwargs):
        prepared = original(**kwargs)

        def execute():
            # Access changes while the provider request is in flight.
            if change == 'revoke':
                active['value'] = False
            else:
                GmailConnection(broker, gmail, 'oauth-client.json').disconnect()
            return prepared.execute()
        return SimpleNamespace(execute=execute)
    service.list = late_list
    result = await tools.execute('local-agent', 'gmail:read', 'search', query='invoice',
                                 identity_guard=lambda: active['value'])
    assert result['ok'] is False
    assert 'message-1' not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['revoke', 'disconnect'])
async def test_draft_created_during_access_change_reports_only_its_id(tmp_path, change):
    from broker.connections import GmailConnection
    broker, service, gmail, tools = make_tools(tmp_path)
    active = {'value': True}
    original = service.create

    def late_create(**kwargs):
        prepared = original(**kwargs)

        def execute():
            created = prepared.execute()
            # Access changes after Gmail has already created the draft.
            if change == 'revoke':
                active['value'] = False
            else:
                GmailConnection(broker, gmail, 'oauth-client.json').disconnect()
            return {**created, 'message': {'id': 'message-9', 'labelIds': ['DRAFT']}}
        return SimpleNamespace(execute=execute)
    service.create = late_create
    result = await tools.execute('local-agent', 'gmail:draft', 'draft', identity_guard=lambda: active['value'],
                                 to='someone@example.test', subject='Hi', body='Hello')
    # The draft exists; a failure result would invite a duplicate retry.
    assert result['ok'] is True
    assert result['data'] == {'id': 'draft-1'}
    assert result['access_changed'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,arguments', [
    ('draft', {'to': 'b@example.test', 'subject': 'Hi', 'body': 'Hello'}), ('reply_draft', {'message_id': 'message-1', 'body': 'Hello'})])
@pytest.mark.parametrize('step,error,decision', [
    ('create', TimeoutError('socket detail'), 'uncertain'), ('create', KeyError('private'), 'uncertain'),
    ('create', HttpError(SimpleNamespace(status=503, reason='Error'), b'{}'), 'uncertain'),
    ('create', HttpError(SimpleNamespace(status=403, reason='Error'), b'{}'), 'failed'),
    ('get', KeyError('raw'), 'failed'), ('get', TimeoutError('socket detail'), 'failed')])
async def test_a_draft_is_uncertain_only_once_it_was_asked_for(tmp_path, monkeypatch, operation, arguments, step, error, decision):
    broker, service, _, tools = make_tools(tmp_path)
    service.raw = raw_message()
    if operation == 'draft' and step == 'get':
        pytest.skip('a new draft reads nothing first')
    if operation == 'reply_draft' and step == 'create':
        service.raw = reply_source()

    def fails(**kwargs):
        raise error
    monkeypatch.setattr(service, step, lambda **kwargs: SimpleNamespace(execute=fails))
    result = await tools.execute('local-agent', 'gmail:draft', operation, **arguments)
    assert result['ok'] is False and 'detail' not in result['reason'] and 'private' not in result['reason']
    assert ('a draft may exist' in result['reason']) is (decision == 'uncertain')
    assert (result.get('code') == 'draft_not_created') is (operation == 'reply_draft' and decision == 'failed')
    assert json.loads(open(broker.config.logs_path).read().splitlines()[-1])['decision'] == decision


@pytest.mark.asyncio
@pytest.mark.parametrize('answer', [{}, {'id': None}, {'id': ''}, {'id': ' '}, None])
async def test_a_draft_without_an_id_is_not_reported_as_created(tmp_path, monkeypatch, answer):
    broker, service, _, tools = make_tools(tmp_path)
    service.raw = reply_source()
    monkeypatch.setattr(service, 'create', lambda **kwargs: SimpleNamespace(execute=lambda: answer))
    result = await tools.create_reply_draft('local-agent', 'message-1', 'Hello')
    assert result['ok'] is False and 'a draft may exist' in result['reason'] and 'code' not in result
    assert json.loads(open(broker.config.logs_path).read().splitlines()[-1])['decision'] == 'uncertain'


@pytest.mark.asyncio
async def test_a_send_google_refused_is_not_called_uncertain(tmp_path):
    broker, service, _, tools = make_tools(tmp_path)
    service.error = HttpError(SimpleNamespace(status=401, reason='Error'), b'{}')
    task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    broker.approvals.resolve(await pending(broker), True)
    result = await task
    assert result['ok'] is False and 'Nothing was sent.' in result['reason'] and 'uncertain' not in result['reason']
    assert json.loads(open(broker.config.logs_path).read().splitlines()[-1])['decision'] == 'failed'


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['agent draft', 'owner draft', 'send'])
async def test_mail_on_its_way_gets_its_result_recorded_when_the_caller_stops_waiting(tmp_path, monkeypatch, operation):
    import threading
    from broker import access
    broker, service, _, tools = make_tools(tmp_path)
    started, release = threading.Event(), threading.Event()

    def slowly():
        started.set()
        assert release.wait(5)
        return {'id': 'made-1'}
    monkeypatch.setattr(service, 'send' if operation == 'send' else 'create', lambda **kwargs: SimpleNamespace(execute=slowly))
    arguments = {'to': 'b@example.test', 'subject': 'Hi', 'body': 'Hello'}
    task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1') if operation == 'send' else
                               tools.save_own_draft(**arguments) if operation == 'owner draft' else
                               tools.execute('local-agent', 'gmail:draft', 'draft', **arguments))
    if operation == 'send':
        broker.approvals.resolve(await pending(broker), True)
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    async with asyncio.timeout(5):
        while access._carrying_out:
            await asyncio.sleep(0.01)
    assert json.loads(open(broker.config.logs_path).read().splitlines()[-1])['decision'] == 'completed'


@pytest.mark.asyncio
async def test_a_send_the_agent_stops_in_time_is_not_sent_and_can_be_asked_for_again(tmp_path, monkeypatch):
    import threading
    from broker import access
    broker, service, gmail, tools = make_tools(tmp_path)
    preparing, release, real = threading.Event(), threading.Event(), gmail._post

    def slowly(*args):
        preparing.set()
        assert release.wait(5)
        return real(*args)
    monkeypatch.setattr(gmail, '_post', slowly)
    task = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    broker.approvals.resolve(await pending(broker), True)
    try:
        assert await asyncio.to_thread(preparing.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    async with asyncio.timeout(5):
        while access._carrying_out:
            await asyncio.sleep(0.01)
    assert not [call for call in service.calls if call[1] == 'send']
    again = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
    broker.approvals.resolve(await pending(broker), True)
    assert (await again)['ok'] and len([call for call in service.calls if call[1] == 'send']) == 1
