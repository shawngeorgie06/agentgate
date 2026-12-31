"""The write rules every connector inherits."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from broker.connector import ConnectorTools, agent_resolver
from broker.integrations.calendar import Calendar
from broker.integrations.github import GitHub
from broker.integrations.gmail import Gmail
from broker.main import build_broker
from broker.services import RESOURCES, SERVICES, WRITE_RESOURCES, choices
from tests.test_gmail import pending
from tests.test_main import _cfg


class SampleError(Exception):
    pass


class Provider:
    _connection_generation = 0

    def __init__(self, error=None):
        self.error, self.sent = error, []

    def call(self, operation, *, before_dispatch, **arguments):
        before_dispatch()
        self.sent.append(arguments)
        if self.error:
            raise self.error
        return {'id': 1}


class SampleTools(ConnectorTools):
    service, label, error = 'sample', 'Sample', SampleError


def write(tools, *, key='key', arguments=None, **changes):
    arguments = {'text': 'hello'} if arguments is None else arguments
    return tools.write_once('agent', 'github:write', 'post', **{
        'noun': 'message', 'attempt_key': key, 'review': arguments, 'arguments': arguments,
        'guard': tools.guard('agent', 'github:write'), 'denied': 'denied', 'failed': 'failed', **changes})


async def approve(broker, task, *, before=lambda: None):
    task = asyncio.create_task(task)
    request = await pending(broker)
    before()
    broker.approvals.resolve(request, True)
    return await task


@pytest.mark.asyncio
async def test_write_sends_what_was_reviewed_once(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    tools = SampleTools(broker, Provider())
    arguments = {'text': 'hello'}
    result = await approve(broker, write(tools, arguments=arguments), before=lambda: arguments.update(text='changed'))
    assert result['ok'] and tools.provider.sent == [{'text': 'hello'}]
    assert 'already has an attempt' in (await write(tools))['reason']
    # The record survives a restart.
    assert 'already has an attempt' in (await write(SampleTools(broker, Provider())))['reason']


@pytest.mark.asyncio
@pytest.mark.parametrize('error,text', [(SampleError('Safe text.'), 'Safe text.'), (KeyError('secret-detail'), 'failed')])
async def test_unknown_outcome_is_reported_and_never_resent(tmp_path, error, text):
    broker = build_broker(_cfg(tmp_path), 'pw')
    tools = SampleTools(broker, Provider(error))
    result = await approve(broker, write(tools))
    assert result == {'ok': False, 'reason': f'{text} The result may be uncertain; check Sample before retrying.'}
    assert (await write(tools))['ok'] is False and len(tools.provider.sent) == 1
    assert json.loads(Path(broker.config.logs_path).read_text().splitlines()[-1])['decision'] == 'uncertain'


@pytest.mark.asyncio
async def test_account_change_during_approval_stops_the_write(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    tools = SampleTools(broker, Provider())
    result = await approve(broker, write(tools), before=lambda: setattr(tools.provider, '_connection_generation', 1))
    assert result['ok'] is False and not tools.provider.sent and 'key' not in tools._attempts


def test_service_table_is_consistent():
    assert RESOURCES == {'gmail:read', 'gmail:draft', 'gmail:send', 'github:read', 'github:write',
                         'calendar:read', 'calendar:write'}
    assert WRITE_RESOURCES == {'gmail:send', 'github:write', 'calendar:write'}
    assert all(choices(resource) == ('ask',) for resource in WRITE_RESOURCES)
    assert all(resource.startswith(service.id + ':') for service in SERVICES.values() for resource in service.resources)


def test_tools_cannot_be_registered_without_an_identity():
    with pytest.raises(ValueError, match='trusted identity'):
        agent_resolver('Sample')


def test_a_netrc_login_never_replaces_the_vault_token(tmp_path, monkeypatch):
    netrc = tmp_path / 'netrc'
    netrc.write_text('default login someone password other-token\n')
    netrc.chmod(0o600)
    monkeypatch.setenv('NETRC', str(netrc))
    sent = []

    def send(self, request, **kwargs):
        sent.append(request.headers['Authorization'])
        response = requests.Response()
        response.status_code, response._content, response.request = 200, b'{"login":"me","id":"event"}', request
        response.url = request.url
        return response
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    google = SimpleNamespace(token='vault-token', valid=True)
    GitHub(None)._fetch_account('vault-token')
    # Refreshing is Google's own token call; only the final request is checked here.
    gmail, calendar = Gmail(None), Calendar(None)
    for provider in (gmail, calendar):
        provider._credentials, provider._refresh = google, lambda: None
    gmail._send(None, {'raw': 'eA'})
    calendar._create_event(None, calendar_id='primary', event_id='event', body={})
    assert sent == ['Bearer vault-token'] * 3
