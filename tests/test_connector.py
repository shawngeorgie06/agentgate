"""The write rules every connector inherits."""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from broker import access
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


@pytest.mark.asyncio
@pytest.mark.parametrize('error,decision', [(None, 'completed'), (SampleError('Safe text.'), 'uncertain')])
@pytest.mark.parametrize('stops', ['the agent', 'the broker'])
async def test_a_write_on_its_way_gets_its_result_recorded_when_someone_stops(tmp_path, error, decision, stops):
    started, release = threading.Event(), threading.Event()

    class SlowProvider(Provider):
        def call(self, operation, *, before_dispatch, **arguments):
            before_dispatch()
            started.set()
            assert release.wait(5)
            return super().call(operation, before_dispatch=lambda: None, **arguments)
    broker = build_broker(_cfg(tmp_path), 'pw')
    tools = SampleTools(broker, SlowProvider(error))
    decisions = lambda: [json.loads(line)['decision'] for line in Path(broker.config.logs_path).read_text().splitlines()]
    task = asyncio.create_task(write(tools))
    broker.approvals.resolve(await pending(broker), True)
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if stops == 'the agent':
            task.cancel()
        else:  # every task is cancelled then, and the answer comes too late to be recorded
            decision = 'uncertain'
            for each in list(access._carrying_out):
                each.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    async with asyncio.timeout(5):
        while access._carrying_out:
            await asyncio.sleep(0.01)
    assert decisions()[-1] == decision and len({'completed', 'uncertain'} & set(decisions())) == 1
    assert 'already has an attempt' in (await write(tools))['reason']


@pytest.mark.asyncio
@pytest.mark.parametrize('stops', ['the agent', 'the broker'])
async def test_a_write_that_is_still_being_prepared_is_not_sent_when_someone_stops(tmp_path, stops):
    preparing, release, finished = threading.Event(), threading.Event(), threading.Event()

    class SlowStart(Provider):
        def call(self, operation, *, before_dispatch, **arguments):
            preparing.set()  # renewing a sign-in, for example
            assert release.wait(5)
            try:
                return super().call(operation, before_dispatch=before_dispatch, **arguments)
            finally:
                finished.set()
    broker = build_broker(_cfg(tmp_path), 'pw')
    tools = SampleTools(broker, SlowStart())
    task = asyncio.create_task(write(tools))
    broker.approvals.resolve(await pending(broker), True)
    try:
        assert await asyncio.to_thread(preparing.wait, 5)
        for each in [task] if stops == 'the agent' else list(access._carrying_out):
            each.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    async with asyncio.timeout(5):
        while access._carrying_out:
            await asyncio.sleep(0.01)
    assert await asyncio.to_thread(finished.wait, 5)
    decisions = [json.loads(line)['decision'] for line in Path(broker.config.logs_path).read_text().splitlines()]
    assert tools.provider.sent == [] and decisions.count('denied') == 1 and not {'completed', 'uncertain'} & set(decisions)
    # Nothing was sent, so the same request ID can be used again, also after a restart.
    again = await approve(broker, write(SampleTools(broker, Provider())))
    assert again['ok'] is True


@pytest.mark.asyncio
async def test_an_error_nobody_waits_for_is_not_logged_with_its_text(caplog):
    import gc
    release = asyncio.Event()

    async def work():
        await release.wait()
        raise KeyError('secret-detail')
    task = asyncio.create_task(access.to_the_end(work(), access.Dispatch(), record=lambda decision: None))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    while access._carrying_out:
        await asyncio.sleep(0.01)
    del task
    gc.collect()
    await asyncio.sleep(0)
    assert 'secret-detail' not in caplog.text


@pytest.mark.filterwarnings('error')
@pytest.mark.parametrize('steps', range(4))
def test_a_broker_that_stops_as_a_write_begins_records_one_result(steps):
    recorded, sent = [], []

    async def main():
        dispatch = access.Dispatch()

        def call():
            if dispatch.start():
                sent.append(True)

        async def work():
            await asyncio.to_thread(call)
            recorded.append('completed' if sent else 'denied')
        asyncio.create_task(access.to_the_end(work(), dispatch, record=recorded.append))
        for _ in range(steps):
            await asyncio.sleep(0)
    asyncio.run(main())
    assert len(recorded) == 1
    assert not sent or recorded[0] != 'denied'


@pytest.mark.asyncio
async def test_a_write_cannot_go_out_once_the_broker_has_stopped_it():
    recorded, dispatch = [], access.Dispatch()
    asyncio.create_task(access.to_the_end(asyncio.Event().wait(), dispatch, record=recorded.append))
    await asyncio.sleep(0.01)
    [task] = access._carrying_out
    task.cancel()
    await asyncio.sleep(0)
    assert task.done() and not recorded  # stopped, but not recorded yet: the worker may get here just now
    assert not dispatch.start()
    await asyncio.sleep(0.01)
    assert recorded == ['denied']
