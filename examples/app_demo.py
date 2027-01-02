"""Open the operator app with sample mail only; no Google account is accessed."""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import datetime
import json
import sys
import tempfile
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from broker.config import Config
from broker.http_auth import create_token_file, read_token_file
from broker.integrations import gmail as module
from broker.main import run


class DemoService:
    def __init__(self):
        self.kind = 'messages'
        self.mail = {}
        self.draft_ids = []
        samples = [
            ('Avery Morgan <avery@example.test>', 'A quick check-in on the project', "Hi Shawn,\n\nThe next milestone is ready for your review. Could you take a look this week and let me know what you think?\n\nThanks,\nAvery"),
            ('Linear <updates@example.test>', 'Your weekly workspace update', 'Here is your weekly recap.\n\nThree tasks completed. Two new ideas ready to explore.\n\nHave a productive week!'),
            ('Jamie Chen <jamie@example.test>', 'Coffee next week?', 'Hey Shawn,\n\nWant to grab coffee Tuesday morning? Would love to catch up.\n\nJamie'),
        ]
        for i, (sender, subject, body) in enumerate(samples):
            message = EmailMessage(); message['From'] = sender; message['To'] = 'shawn@example.test'; message['Subject'] = subject
            message['Date'] = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=i)
            message.set_content(body)
            self.mail[f'message-{i}'] = base64.urlsafe_b64encode(message.as_bytes()).decode()

    def getProfile(self, **kwargs): return SimpleNamespace(execute=lambda: {"emailAddress":"sample@example.test"})
    def users(self): return self
    def messages(self): self.kind = 'messages'; return self
    def drafts(self): self.kind = 'drafts'; return self
    def list(self, **kwargs):
        result = {'drafts':[{'id':i} for i in self.draft_ids]} if self.kind == 'drafts' else {'messages':[{'id':i} for i in self.mail if i.startswith('message-')]}
        return SimpleNamespace(execute=lambda: result)
    def get(self, id, **kwargs):
        message = {'id':id,'raw':self.mail[id],'threadId':id}
        result = {'id':id,'message':message} if self.kind == 'drafts' else message
        return SimpleNamespace(execute=lambda: result)
    def create(self, body, **kwargs):
        id = f'draft-{len(self.draft_ids)+1}'
        self.mail[id] = body['message']['raw']; self.draft_ids.append(id)
        return SimpleNamespace(execute=lambda: {'id':id})
    def send(self, **kwargs): return SimpleNamespace(execute=lambda: {'id':'demo-sent'})


RULES = '''policies:
  - {name: scout-reads-mail, agent: scout, credential: "gmail:read", auto_approve: true}
  - {name: scout-reads-calendar, agent: scout, credential: "calendar:read", auto_approve: true}
  - {name: planner-reads-calendar, agent: planner, credential: "calendar:read", auto_approve: true}
  - {name: scout-asks, agent: scout, credential: "gmail:*", auto_approve: false, escalate: true}
  - {name: planner-asks, agent: planner, credential: "calendar:*", auto_approve: false, escalate: true}
  - {name: fixer-asks, agent: fixer, credential: "github:*", auto_approve: false, escalate: true}
  - {name: archivist-asks, agent: archivist, credential: "gmail:read", auto_approve: false, escalate: true}
'''


def sample_requests():
    friday = datetime.date.today() + datetime.timedelta(days=(4 - datetime.date.today().weekday()) % 7 or 7)
    event = {'summary': 'Design review', 'location': 'Room 3', 'attendees': [{'email': 'maya@example.test'}, {'email': 'leo@example.test'}],
             **{key: {'dateTime': f'{friday}T{at}:00-05:00', 'timeZone': 'America/New_York'} for key, at in (('start', '11:00'), ('end', '11:45'))}}
    return [
        ('scout', 'gmail:send', {'from': ['sample@example.test'], 'to': ['maya@example.test'], 'subject': 'Friday demo: two times that work', 'parts': [{'type': 'text/plain',
            'content': 'Hi Maya,\n\nThanks for the quick reply. Friday works on our side at 10:00 or 2:30, and the call should take about half an hour.\n\nTell me which time suits you and I will send the invite.'}],
            'attachments': [{'filename': 'agenda.pdf', 'type': 'application/pdf'}]}),
        ('planner', 'calendar:write', {'account': 'sample@example.test', 'calendar_id': 'primary', 'event': event}),
        ('fixer', 'github:write', {'comment': {'owner': 'example', 'repo': 'website', 'number': 214, 'account': 'sample', 'url': 'https://github.com/example/website/issues/214',
            'body': 'I can reproduce this on a phone. The menu listens for a click, but the page below it stops the tap first.\n\nMoving the listener to the header fixes it.'}}),
        ('archivist', 'gmail:read', None),
    ]


def start_tour(api):
    """Several sample agents with jobs, requests that keep coming, and access being used. Nothing approved here does anything."""
    broker = api.broker

    async def access(query, real=api.access):
        shown = await real(query)
        return {**shown, 'services': [{**service, 'connected': True} for service in shown['services']]}
    api.get['access'] = access
    for name in ('scout', 'planner', 'fixer', 'archivist'):
        broker.agent_registry.register(name)
    jobs = broker.jobs
    job = jobs.start('scout', 'Check if the website needs a release', 'Read only. Say what is merged but not released.')['job_id']
    jobs.ask('scout', job, 'Should an agent prepare the release next?', 'Yes, because one fix is not in any release yet.')
    jobs.finish('scout', job, 'done', [{'text': 'One fix is merged but not in any release.'}], 'I did not build it.')
    jobs.start('fixer', 'Fix the flaky login test', 'One pull request, no merging.')

    async def ask(wait, agent, credential, details):
        await asyncio.sleep(wait)
        while True:
            with contextlib.suppress(TimeoutError):
                await broker.approvals.submit(agent, credential, 280, json.dumps(details) if details else None)
            await asyncio.sleep(15)

    async def use():
        while True:
            await asyncio.sleep(14)
            await api.tools.execute('scout', 'gmail:read', 'search', query='in:inbox')
    api.tour = [asyncio.create_task(work) for work in (use(), *(ask(4 + 3 * i, *item) for i, item in enumerate(sample_requests())))]


def main():
    parser = argparse.ArgumentParser(); parser.add_argument('--port', type=int, default=8766); parser.add_argument('--no-open', action='store_true')
    parser.add_argument('--tour', action='store_true', help='add more sample agents, jobs and requests that keep coming')
    args = parser.parse_args()
    fake = DemoService()
    # Override provider creation only in this sample-data process.
    original = module.Gmail.__init__
    def init(self, store, service_factory=None, **options): original(self, store, service_factory=lambda: fake, **options)
    module.Gmail.__init__ = init
    if args.tour:
        from broker import dashboard
        api = dashboard.OperatorApi

        def touring(*positional, **named):
            made = api(*positional, **named); start_tour(made)
            return made
        dashboard.OperatorApi = touring
    with tempfile.TemporaryDirectory(prefix='agentgate-app-demo-') as directory:
        root = Path(directory)
        for name in ('agent-token', 'operator-token'): create_token_file(str(root/name))
        policies = root/'policies.yaml'
        policies.write_text('policies:\n  - name: demo\n    agent: agentgate-local\n    credential: "*"\n    auto_approve: true\n' if not args.tour else RULES)
        config = Config.from_env({'POLICIES_PATH':str(policies),'STATE_PATH':str(root/'mode.json'),
                                 'LOGS_PATH':str(root/'audit.log'),'CREDENTIALS_PATH':str(root/'credentials.json'),
                                 'AGENTGATE_MASTER_PASSWORD':'demo-only','ESCALATION_TIMEOUT_SECONDS':'180'})
        print('AgentGate sample-data app; no Google account is accessed.', file=sys.stderr)
        # This key opens only this run's sample data.
        print(f"Open http://127.0.0.1:{args.port}/app#key={read_token_file(str(root/'operator-token'))}", file=sys.stderr, flush=True)
        asyncio.run(run(config, http=True, port=args.port, token_file=str(root/'agent-token'),
                        operator_token_file=str(root/'operator-token'), open_app=not args.no_open))

if __name__ == '__main__': main()
