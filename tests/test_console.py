import asyncio
import json
import os
import pty
import select

import pytest
from fastmcp import Client

from broker.console import console_loop, Terminal
from broker.mcp_server import build_mcp
from tests.test_main import _cfg
from broker.main import build_broker


@pytest.mark.asyncio
async def test_mcp_approval_and_denial_use_terminal(tmp_path, capsys):
    broker = build_broker(_cfg(tmp_path), 'pw')
    broker.store.store('demo-key', 'dummy-value')
    master, slave = pty.openpty()
    terminal = Terminal(slave)
    console = asyncio.create_task(console_loop(broker, terminal))
    try:
        async with Client(build_mcp(broker, trusted_agent='demo')) as client:
            for answer, granted in ((b'y\n', True), (b'n\n', False)):
                request = asyncio.create_task(client.call_tool(
                    'credential.request', {'agent': 'demo', 'credential': 'demo-key'}
                ))
                async with asyncio.timeout(5):
                    while broker.approvals.get_pending() is None:
                        await asyncio.sleep(0.01)
                    # Approval must appear while the operator was idle.
                    await asyncio.sleep(0.1)
                    assert select.select([master], [], [], 0)[0]
                    assert b'[y/n]' in os.read(master, 4096)
                    os.write(master, answer)
                    result = (await request).data
                assert result['granted'] is granted
                assert result['value'] == ('dummy-value' if granted else None)
        assert capsys.readouterr().out == ''
        log = open(broker.config.logs_path).read()
        assert 'dummy-value' not in log
        assert [json.loads(line)['decision'] for line in log.splitlines()] == [
            'escalated', 'approved', 'escalated', 'denied'
        ]
    finally:
        console.cancel()
        await asyncio.gather(console, return_exceptions=True)
        terminal.close()
        os.close(master)


@pytest.mark.asyncio
async def test_real_stdio_server_headless_timeout(tmp_path):
    import sys
    from pathlib import Path
    from fastmcp.client.transports import StdioTransport
    config = _cfg(tmp_path)
    broker = build_broker(config, 'pw')
    broker.store.store('demo-key', 'dummy-value')
    # MCP stdio transport launches the server in a new session.
    transport = StdioTransport(
        command=sys.executable,
        args=['-m', 'broker.main', '--stdio-agent', 'demo'],
        cwd=str(Path(__file__).resolve().parents[1]),
        env={
            'POLICIES_PATH': config.policies_path,
            'STATE_PATH': config.state_path,
            'LOGS_PATH': config.logs_path,
            'CREDENTIALS_PATH': config.credentials_path,
            'AGENTGATE_MASTER_PASSWORD': 'pw',
            'ESCALATION_TIMEOUT_SECONDS': '1',
        },
    )
    async with asyncio.timeout(15):
        async with Client(transport) as client:
            status = (await client.call_tool('broker.status', {})).data
            assert status['policies'] == 1
            result = (await client.call_tool('credential.request', {
                'agent': 'demo', 'credential': 'demo-key',
            })).data
            assert result['granted'] is False
            assert result['reason'] == 'escalation timed out'
    assert 'dummy-value' not in Path(config.logs_path).read_text()


@pytest.mark.asyncio
async def test_stale_email_approval_cannot_approve_next_email(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)
    console = asyncio.create_task(console_loop(broker, terminal))
    first = asyncio.create_task(broker.approvals.submit('agent', 'gmail:send', details='Email A'))
    second = None
    try:
        await asyncio.sleep(0.1)
        request_a = broker.approvals.get_pending()
        assert request_a is not None
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        second = asyncio.create_task(broker.approvals.submit('agent', 'gmail:send', details='Email B'))
        await asyncio.sleep(0.1)
        request_b = broker.approvals.get_pending()
        assert request_b is not None
        os.write(master, f'y {request_a.approval_code}\n'.encode())
        await asyncio.sleep(0.1)
        assert not second.done()
        os.write(master, b'y\n')
        await asyncio.sleep(0.1)
        assert not second.done()
        os.write(master, f'y {request_b.approval_code}\n'.encode())
        assert await asyncio.wait_for(second, 2) is True
    finally:
        console.cancel()
        first.cancel()
        if second:
            second.cancel()
        await asyncio.gather(console, first, *([second] if second else []), return_exceptions=True)
        terminal.close()
        os.close(master)


@pytest.mark.asyncio
async def test_a_request_that_can_wait_does_not_hide_one_that_cannot(tmp_path):
    import datetime as dt
    from broker.approval import Hold, holding
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)
    hold = Hold('demo', 'job', dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9))

    async def held():
        holding.set(hold)
        return await broker.approvals.submit('demo', 'gmail:draft')

    async def reads(text):
        seen = b''
        async with asyncio.timeout(5):
            while text not in seen:
                if select.select([master], [], [], 0)[0]:
                    seen += os.read(master, 4096)
                await asyncio.sleep(0.01)
    first = asyncio.create_task(held())
    console = asyncio.create_task(console_loop(broker, terminal))
    try:
        await reads(b'"gmail:draft" [y/n]')
        second = asyncio.create_task(broker.approvals.submit('demo', 'github:read', timeout=5))
        await reads(b'another agent request is waiting and')
        os.write(master, b'y\n')  # still answers the request on screen, and no other
        assert await first is True and not second.done()
        await reads(b'"github:read" [y/n]')
        third = asyncio.create_task(held())
        await asyncio.sleep(0.1)
        os.write(master, b'n\n')
        assert await second is False
        await reads(b'"gmail:draft" [y/n]')
        fourth = asyncio.create_task(broker.approvals.submit('demo', 'github:read', timeout=5))
        await reads(b'another agent request is waiting and')
        os.write(master, b'k\n')
        await reads(b'"github:read" [y/n]')
        os.write(master, b'y\n')
        assert await fourth is True and not third.done()
        await reads(b'"gmail:draft" [y/n]')
        os.write(master, b'n\n')
        assert await third is False
    finally:
        console.cancel()
        await asyncio.gather(console, return_exceptions=True)
        terminal.close()
        os.close(master)


@pytest.mark.asyncio
async def test_k_shows_what_was_announced_and_an_old_code_is_called_too_late(tmp_path):
    import datetime as dt
    from broker.approval import Hold, holding
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)
    until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)

    async def held(hold, name):
        holding.set(hold)
        return await broker.approvals.submit('demo', name, details='what it is')

    async def reads(text):
        seen = b''
        async with asyncio.timeout(5):
            while text not in seen:
                if select.select([master], [], [], 0)[0]:
                    seen += os.read(master, 4096)
                await asyncio.sleep(0.01)
    holds = [Hold('demo', 'job', until) for _ in range(2)]
    tasks = [asyncio.create_task(broker.approvals.submit('demo', 'github:read', timeout=20))]
    await asyncio.sleep(0)
    tasks += [asyncio.create_task(held(hold, name)) for hold, name in zip(holds, ('gmail:send', 'github:write'))]
    console = asyncio.create_task(console_loop(broker, terminal))
    try:
        await reads(b'"github:read"')
        os.write(master, b'k\n')
        await reads(b'"gmail:send"')
        tasks.append(asyncio.create_task(broker.approvals.submit('demo', 'calendar:read', timeout=20)))
        await reads(b'another agent request is waiting and')
        os.write(master, b'k\n')
        await reads(b'"calendar:read"')
        for name in (b'"gmail:send"', b'"github:write"', b'"github:read"', b'"calendar:read"', b'"gmail:send"'):
            os.write(master, b'k\n')  # once all were shown, in turn
            await reads(name)
        code = next(request.approval_code for request in broker.approvals.waiting() if request.hold is holds[0])
        holds[0].until = dt.datetime.now(dt.timezone.utc)
        await reads(b'"github:read"')
        os.write(master, f'y {code}\n'.encode())
        await reads(b'too late')
        assert not any(task.done() and not task.cancelled() and task.exception() is None for task in tasks)
    finally:
        for task in (console, *tasks):
            task.cancel()
        await asyncio.gather(console, *tasks, return_exceptions=True)
        terminal.close()
        os.close(master)


@pytest.mark.asyncio
@pytest.mark.parametrize('between', [False, True])
async def test_a_yes_typed_for_a_request_that_ended_approves_no_other(tmp_path, between):
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)

    async def reads(text):
        seen = b''
        async with asyncio.timeout(5):
            while text not in seen:
                if select.select([master], [], [], 0)[0]:
                    seen += os.read(master, 4096)
                await asyncio.sleep(0.01)
        return seen
    first = asyncio.create_task(broker.approvals.submit('demo', 'first-key', timeout=0.5))
    console = asyncio.create_task(console_loop(broker, terminal))
    tasks = [console]
    try:
        await reads(b'"first-key" [y/n]')
        os.write(master, b'y')  # no Enter yet
        if between:  # the next one comes when none was waiting
            with pytest.raises(asyncio.TimeoutError):
                await first
            await asyncio.sleep(0.15)
        second = asyncio.create_task(broker.approvals.submit('demo', 'second-key', timeout=20))
        tasks += [first, second]
        await reads(b'"second-key" [approve: y ')
        os.write(master, b'\n')
        await reads(b'too late')
        assert not second.done()
        os.write(master, f'y {broker.approvals.get_pending().approval_code}\n'.encode())
        assert await second is True
        third = asyncio.create_task(broker.approvals.submit('demo', 'third-key', timeout=20))
        tasks.append(third)
        await reads(b'"third-key" [y/n]')  # the one before was answered here
        os.write(master, b'y\n')
        assert await third is True
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        terminal.close()
        os.close(master)


@pytest.mark.asyncio
async def test_a_yes_for_a_request_before_the_last_is_too_late_as_well(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)
    seen = b''

    async def reads(text):
        nonlocal seen
        async with asyncio.timeout(5):
            while text not in seen:
                if select.select([master], [], [], 0)[0]:
                    seen += os.read(master, 4096)
                await asyncio.sleep(0.01)
    tasks = [asyncio.create_task(broker.approvals.submit('demo', name, timeout=seconds))
             for name, seconds in (('first-key', 0.4), ('second-key', 0.8), ('third-key', 20))]
    tasks.append(asyncio.create_task(console_loop(broker, terminal)))
    try:
        await reads(b'"first-key" [y/n]')
        os.write(master, b'y')
        await reads(b'"third-key" [approve: y ')
        os.write(master, b'\n')
        await reads(b'too late')
        assert not tasks[2].done()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        terminal.close()
        os.close(master)


@pytest.mark.asyncio
async def test_every_old_code_is_called_too_late(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)

    async def reads(text):
        seen = b''
        async with asyncio.timeout(5):
            while text not in seen:
                if select.select([master], [], [], 0)[0]:
                    seen += os.read(master, 4096)
                await asyncio.sleep(0.01)
    tasks = [asyncio.create_task(broker.approvals.submit('demo', name, timeout=seconds, details='what it is'))
             for name, seconds in (('first-key', 0.3), ('second-key', 0.6), ('third-key', 1.2), ('fourth-key', 20))]
    await asyncio.sleep(0)
    codes = [request.approval_code for request in broker.approvals.waiting()]
    tasks.append(asyncio.create_task(console_loop(broker, terminal)))
    try:
        await reads(b'"third-key" [approve: y ')
        os.write(master, f'y {codes[0]}\n'.encode())
        await reads(b'too late')
        await reads(b'"fourth-key" [approve: y ')
        os.write(master, f'y {codes[1]}\n'.encode())
        await reads(b'too late')
        assert not tasks[3].done()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        terminal.close()
        os.close(master)


@pytest.mark.asyncio
async def test_the_code_of_a_request_that_ended_off_screen_is_too_late(tmp_path):
    broker = build_broker(_cfg(tmp_path), 'pw')
    master, slave = pty.openpty()
    terminal = Terminal(slave)

    async def reads(text):
        seen = b''
        async with asyncio.timeout(5):
            while text not in seen:
                if select.select([master], [], [], 0)[0]:
                    seen += os.read(master, 4096)
                await asyncio.sleep(0.01)
    tasks = [asyncio.create_task(broker.approvals.submit('demo', name, timeout=20, details='what it is'))
             for name in ('first-key', 'second-key')]
    await asyncio.sleep(0)
    first = broker.approvals.waiting()[0]
    tasks.append(asyncio.create_task(console_loop(broker, terminal)))
    try:
        await reads(b'"first-key" [approve: y ')
        os.write(master, b'k\n')
        await reads(b'"second-key" [approve: y ')
        os.write(master, f'y {first.approval_code}\n'.encode())
        await reads(b'use the displayed approval command')  # it still waits, so it is not too late
        broker.approvals.resolve(first, False)
        await asyncio.sleep(0.1)
        os.write(master, f'y {first.approval_code}\n'.encode())
        await reads(b'too late')
        assert not tasks[1].done()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        terminal.close()
        os.close(master)
