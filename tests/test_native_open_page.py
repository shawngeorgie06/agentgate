"""The Mac apps' link to the operator page, compiled and used against the real broker app."""
import asyncio
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import httpx2 as httpx
import pytest
import uvicorn

from broker.dashboard import create_dashboard
from broker.http_auth import create_token_file, token_verifier
from broker.mcp_server import build_mcp
from tests.test_gmail import make_tools

pytestmark = pytest.mark.skipif(sys.platform != 'darwin' or shutil.which('swiftc') is None, reason='Needs macOS and Swift.')

KEY = 'operator-secret-credential-of-the-test'
MAIN = '''import Foundation
let port = Int(CommandLine.arguments[2])!
guard let key = operatorKey(CommandLine.arguments[1]) else { exit(3) }
guard let link = pageLink(port: port, key: key, view: "approvals") else { exit(4) }
print(link.absoluteString)
'''


@pytest.fixture(scope='module')
def program(tmp_path_factory):
    folder = tmp_path_factory.mktemp('open-page')
    (folder / 'main.swift').write_text(MAIN)
    shared = Path(__file__).resolve().parents[1] / 'native/OpenPage.swift'
    subprocess.run(['swiftc', str(folder / 'main.swift'), str(shared), '-o', str(folder / 'open')], check=True, timeout=300)
    return folder / 'open'


async def run(program, config, port):
    process = await asyncio.create_subprocess_exec(str(program), str(config), str(port), stdout=asyncio.subprocess.PIPE)
    output, _ = await asyncio.wait_for(process.communicate(), 20)
    return process.returncode, output.decode().strip()


async def test_the_link_opens_the_page_once_and_only_for_the_real_broker(tmp_path, program):
    config = tmp_path / 'config'
    config.mkdir()
    key_file = config / 'operator-token'
    key_file.write_text(KEY + '\n')
    key_file.chmod(0o600)
    broker, _, _, tools = make_tools(tmp_path)
    create_token_file(str(tmp_path / 'agent-token'))
    mcp = build_mcp(broker, auth=token_verifier(str(tmp_path / 'agent-token')), gmail_tools=tools, trusted_agent='local-agent')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_dashboard(mcp.http_app(path='/mcp'), broker, tools, KEY),
                                               lifespan='on', log_level='error', timeout_graceful_shutdown=1))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    await asyncio.sleep(0.05)
            code, link = await run(program, config, port)
            assert code == 0 and KEY not in link
            address, fragment = link.split('#open=')
            proof, view = fragment.split('&')
            assert address == f'http://127.0.0.1:{port}/app' and view == 'view=approvals'
            async with httpx.AsyncClient() as client:
                url = f'http://127.0.0.1:{port}/api/open'
                assert (await client.post(url, headers={'X-AgentGate-Open': proof})).json() == {'ok': True, 'key': KEY}
                assert (await client.post(url, headers={'X-AgentGate-Open': proof})).status_code == 401
            key_file.write_text('another-key-that-the-broker-does-not-know')
            assert await run(program, config, port) == (4, '')
            key_file.chmod(0o644)
            assert await run(program, config, port) == (3, '')
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 10)
    key_file.chmod(0o600)
    assert await run(program, config, port) == (4, '')  # nothing is listening
