"""What the owner sees before approving a send, rendered by the dashboard's own code."""
import asyncio
import base64
import json
import shutil
import subprocess
from email.message import EmailMessage
from pathlib import Path

import pytest

from broker.integrations.gmail import describe_message
from tests.test_dashboard import dashboard, pending

MESSAGE_JS = Path(__file__).resolve().parents[1] / 'broker' / 'web' / 'message.js'
RENDER = """
globalThis.document = {createElement: () => ({textContent: '', append(...kids) { this.textContent += kids.map(k => k.textContent + '\\n').join(''); }})};
const {preview} = await import(process.argv[1]);
const card = document.createElement('article');
preview(card, JSON.parse(process.argv[2]), true);
console.log(card.textContent);
"""


def encode(content: bytes) -> str:
    return base64.urlsafe_b64encode(content).decode()


def rendered(details: dict) -> str:
    if not shutil.which('node'):
        pytest.skip('Node.js is needed to run the dashboard code')
    return subprocess.run(['node', '--input-type=module', '-e', RENDER, MESSAGE_JS.as_uri(), json.dumps(details)],
                          capture_output=True, text=True, check=True, timeout=30).stdout


def test_forwarded_messages_and_named_containers_are_shown():
    innermost = EmailMessage()
    innermost['Reply-To'] = 'deep@example.com'
    innermost.set_content('Deepest text')
    inner = EmailMessage()
    inner['From'] = 'boss@example.com'
    inner['Subject'] = 'Wire the money'
    inner.set_content('Inner text')
    inner.add_attachment(innermost)
    container = EmailMessage()
    container.add_attachment(b'data', maintype='application', subtype='zip', filename='inside.zip')
    container.add_header('Content-Disposition', 'attachment', filename='bundle')
    message = EmailMessage()
    message['To'] = 'bob@example.com'
    message['Reply-To'] = 'other@example.com'
    message.set_content('Hi')
    message.add_attachment(inner)
    message.attach(container)
    text = rendered(describe_message(encode(message.as_bytes())))
    assert text.count('Forwarded message headers') == 2
    for shown in ('Replies go to\nother@example.com', 'from: boss@example.com', 'subject: Wire the money',
                  'reply-to: deep@example.com', 'Inner text', 'Deepest text',
                  'bundle · multipart/mixed', 'inside.zip · application/zip'):
        assert shown in text


@pytest.mark.asyncio
async def test_raw_utf8_and_malformed_headers_reach_the_owner(tmp_path):
    async with dashboard(tmp_path) as (client, broker, service, tools, _mcp, _token):
        raw = ('To: recipient@example.test\r\nSubject: Café\r\nX-Note: '.encode() + b'\xff bad\r\n\r\nHello')
        service.raw = encode(raw)
        send = asyncio.create_task(tools.send_draft('local-agent', 'draft-1'))
        await pending(broker)
        response = await client.get('/api/status')
        assert response.status_code == 200
        shown = response.json()['data']['pending']['preview']
        assert shown['subject'] == 'Café'
        assert ['subject', 'Café'] in shown['headers'] and ['x-note', '\\xff bad'] in shown['headers']
        assert shown['strict_encoding'] is False  # so no approval by text
        assert 'x-note: \\xff bad' in rendered(shown)
        broker.approvals.resolve(broker.approvals.get_pending(), True)
        assert (await send)['ok'] is True
        sent = [call for call in service.calls if call[1] == 'send']
        assert service.raw in json.dumps(sent, default=str)  # exactly the frozen message
