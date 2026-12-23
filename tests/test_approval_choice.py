"""Any waiting request can be decided, whatever its place in the queue."""
from __future__ import annotations

import asyncio
import os
import pty

import pytest

from broker import approval
from broker.approval import ApprovalQueue
from broker.console import Terminal, console_loop
from broker.main import build_broker
from tests.test_dashboard import dashboard
from tests.test_main import _cfg


async def submit_all(queue, *requests):
    tasks = [asyncio.create_task(queue.submit(agent, credential, timeout=60, details=details))
             for agent, credential, details in requests]
    await asyncio.sleep(0)
    return tasks


@pytest.mark.asyncio
async def test_waiting_requests_never_share_a_code(monkeypatch):
    codes = iter(['aaaaaa', 'aaaaaa', 'bbbbbb'])
    monkeypatch.setattr(approval.secrets, 'token_hex', lambda size: next(codes))
    queue = ApprovalQueue()
    tasks = await submit_all(queue, ('a', 'one', None), ('b', 'two', None))
    assert [request.approval_code for request in queue.waiting()] == ['aaaaaa', 'bbbbbb']
    queue.reject_agent_requests()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_app_reviews_and_decides_a_later_request(tmp_path):
    async with dashboard(tmp_path) as (client, broker, *_):
        first, second = await submit_all(broker.approvals, ('a', 'one', '{"n": 1}'), ('b', 'two', '{"n": 2}'))
        status = (await client.get('/api/status')).json()['data']
        assert status['pending']['agent'] == 'a' and [item['agent'] for item in status['waiting']] == ['a', 'b']
        assert 'preview' not in status['waiting'][0]
        later = status['waiting'][1]['id']
        chosen = (await client.get('/api/status', params={'approval': later})).json()['data']['pending']
        assert chosen['id'] == later and chosen['preview'] == {'n': 2}
        assert (await client.post('/api/approval', json={'id': later, 'approved': True})).json()['ok']
        assert await second is True and not first.done()
        assert (await client.post('/api/approval', json={'id': later, 'approved': True})).status_code == 409
        # The answered request is gone, so the app falls back to the oldest one.
        assert (await client.get('/api/status', params={'approval': later})).json()['data']['pending']['agent'] == 'a'
        broker.approvals.reject_agent_requests()
        assert await first is False


@pytest.mark.asyncio
async def test_terminal_can_skip_to_a_later_request(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)
    first, second = await submit_all(broker.approvals, ('a', 'one', None), ('b', 'two', None))
    console = asyncio.create_task(console_loop(broker, terminal))
    try:
        async with asyncio.timeout(5):
            await asyncio.sleep(0.1)
            assert b'"one"' in os.read(master, 4096)
            os.write(master, b'k\n')
            await asyncio.sleep(0.2)
            assert b'"two"' in os.read(master, 4096)
            os.write(master, b'y\n')
            assert await second is True
            assert not first.done()
            os.write(master, b'n\n')
            assert await first is False
    finally:
        console.cancel()
        await asyncio.gather(console, return_exceptions=True)
        terminal.close()
        os.close(master)
