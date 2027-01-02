"""What the operator app can ask the broker to do: one method for each address under /api.

``dashboard.py`` checks the key and the size of a request before anything here runs, and turns errors into replies.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from starlette.responses import JSONResponse

from broker import agent_credentials, state
from broker.access import overview
from broker.agent_registry import AgentRegistryError
from broker.connections import CalendarConnection, GmailConnection
from broker.gmail_tools import GmailTools
from broker.grants_dashboard import create_grant, get_grants, revoke_grant
from broker.imessage_style import MIN_MESSAGES
from broker.integrations.api_proxy import ApiError
from broker.integrations.calendar import Calendar, TOKEN_NAME as CALENDAR_TOKEN
from broker.integrations.github import GitHub, GitHubError, TOKEN_NAME as GITHUB_TOKEN
from broker.integrations.gmail import INTERNAL_PREFIX, TOKEN_NAME
from broker.jobs import JobError, to_the_end
from broker.notifier import NotifierError
from broker.permissions import Permissions
from broker.services import MAIN, SERVICES, base_and_account, for_account

SERVICE_TOKENS = {'gmail': TOKEN_NAME, 'github': GITHUB_TOKEN, 'calendar': CALENDAR_TOKEN}
# POST action -> broker.imessage_service method. 'imessage-pair' takes an agent_id instead.
IMESSAGE_MUTATIONS = {
    'imessage-pair': 'start_pairing',
    'imessage-pair-cancel': 'cancel_pairing',
    'imessage-enable': 'enable',
    'imessage-disable': 'disable',
    'imessage-unpair': 'unpair',
    'imessage-style-reset': 'reset_style',
    'imessage-summaries-enable': 'enable_summaries',
    'imessage-summaries-disable': 'disable_summaries',
    'imessage-approvals-enable': 'enable_approvals',
    'imessage-approvals-disable': 'disable_approvals',
}
ALREADY_CONNECTED = ('An account is already connected, so nothing changed. Press Refresh to see it, '
                     'then tick the box if you want to replace it.')


def _imessage_unavailable():
    return {'available': False, 'enabled': False, 'paired': False, 'running': False, 'approvals': False, 'summaries': False,
            'agent': None,
            'model': {'available': False, 'reason': 'iMessage is not available on this broker.'},
            'pairing': None, 'recent': [],
            'style': {'messages': 0, 'learning': True, 'needed': MIN_MESSAGES}, 'error': None,
            'connected': False, 'grant_path': None}


async def _settled(work):
    """Let a change finish as a whole, keeping its locks, even if HTTP is canceled."""
    task = asyncio.create_task(work)
    canceled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():  # the work itself, when the broker stops
                raise
            canceled = True
            continue
        except BaseException:
            if canceled:
                raise asyncio.CancelledError from None
            raise
    if canceled:
        raise asyncio.CancelledError
    return result


async def _settled_to_thread(function, *args):
    return await _settled(asyncio.to_thread(function, *args))


class Refused(Exception):
    """An answer that is not a success, with its HTTP status."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status


@dataclass
class Connected:
    """One account of a service, with what connecting and disconnecting it needs."""
    service: str
    name: str  # '' for the main account
    provider: Any
    google: Any = None  # its Google sign-in; GitHub uses a token
    id: str = ''  # kept here, so that it always goes with this account and not with a later one of the same name
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def resource(self) -> str:
        return f'connection:{self.service}' + (f'.{self.name}' if self.name else '')


class OperatorApi:
    """Each method gets the query or the JSON body, and gives back the data for the app."""

    def __init__(self, broker, tools: GmailTools, *, github=None, calendar=None):
        self.broker, self.tools = broker, tools
        self.permissions = Permissions(broker)
        self.accounts = getattr(broker, 'accounts', None)
        client_file = os.environ.get(
            'GMAIL_CLIENT_PATH',
            str(Path(broker.config.credentials_path).expanduser().parent / 'oauth-client.json'),
        )
        self.client_file = client_file
        self.connected: dict[tuple[str, str], Connected] = {}
        # One account is added or removed at a time, so a removal cannot clean up after a new account with the same name.
        self.changing = asyncio.Lock()
        for service, provider in (('gmail', tools.gmail), ('github', github or GitHub(broker.store)),
                                  ('calendar', calendar or Calendar(broker.store))):
            self._keep(service, '', provider)
        for service, name in self.accounts.added() if self.accounts is not None else ():
            self._keep(service, name, self.accounts.tools(service, name).provider)
        self.get = {
            'status': self.status,
            'access': self.access,
            'agents': self.agents,
            'connections': self.connections,
            'reconnect-status': self.reconnect_status,
            'grants': self.grants,
            'imessage': self.read_imessage,
            'api-keys': self.api_keys,
            'permissions': self.read_permissions,
            'activity': self.activity,
            'jobs': self.list_jobs,
            'activity-check': self.activity_check,
            'inbox': partial(self.mail, action='inbox'),
            'read': partial(self.mail, action='read'),
            'drafts': partial(self.mail, action='drafts'),
        }
        self.post = {
            'connection-disconnect': self.disconnect,
            'gmail-reconnect': partial(self.reconnect, action='gmail-reconnect'),
            'calendar-reconnect': partial(self.reconnect, action='calendar-reconnect'),
            'github-connect': self.connect_github,
            'account-add': self.add_account,
            'account-remove': self.remove_account,
            'grant-create': self.create_grant,
            'grant-revoke': self.revoke_grant,
            'approval': self.answer_approval,
            'api-keys-withhold': self.withhold_api_keys,
            'api-key-link': partial(self.change_api_key_link, action='api-key-link'),
            'api-key-unlink': partial(self.change_api_key_link, action='api-key-unlink'),
            'permissions': self.save_permissions,
            'agent-register': self.register_agent,
            'agent-reissue': self.reissue_agent,
            'agent-revoke': self.revoke_agent,
            **{action: partial(self.change_imessage, action=action) for action in IMESSAGE_MUTATIONS},
            'mac-notifications': self.change_mac_notifications,
            'mode': self.change_mode,
            'job-answer': self.answer_job_question,
            'job-remove': self.remove_job,
            'job-stop': self.stop_job,
            'job-project-add': self.add_job_project,
            'job-project-remove': self.remove_job_project,
            'draft': self.save_draft,
            'send': self.send_draft,
        }

    async def close(self):
        for account in list(self.connected.values()):
            if account.google is not None:
                await account.google.close()

    def _keep(self, service, name, provider):
        # Each Google service has its own sign-in and token; the OAuth client file is shared.
        kind = {'gmail': GmailConnection, 'calendar': CalendarConnection}.get(service)
        self.connected[service, name] = Connected(service, name, provider,
                                                  kind(self.broker, provider, self.client_file) if kind else None,
                                                  self.accounts.identity(service, name) if name else '')

    def chosen(self, given, service, *, exact=False) -> Connected:
        """The account a request is about; the main one when it names none.

        With ``exact``, a request about an added account must also say which one it means: another may have its name now.
        """
        name = given.get('account') or ''
        if not isinstance(service, str) or not isinstance(name, str):
            raise ValueError()
        found = self.connected.get((service, '' if name == MAIN else name))
        if found is None:
            if service in SERVICES:
                raise Refused(404, 'That account no longer exists. Reload and choose another.')
            raise ValueError()
        if exact and found.name and given.get('account_id') != found.id:
            raise Refused(409, 'That account was removed, and its name now belongs to another one. Press Refresh.')
        return found

    def mode(self):
        return state.read_mode(self.broker.config.state_path)

    def audit_applied(self, resource, change, decision):
        self.broker.audit.log_applied(agent='operator', credential_requested=resource, policy_matched=change,
                                      decision=decision, mode=self.mode(), token_expiry=None)

    def token_name(self, account: Connected) -> str:
        return getattr(account.provider, 'token_name', SERVICE_TOKENS[account.service])

    def replaces_unasked(self, account: Connected, payload):
        # The page may be older than the connection, so the owner's tick is checked here too.
        return (payload.get('replace') is not True and not getattr(account.provider, '_suspended', False)
                and self.token_name(account) in self.broker.store.list_names())

    def works(self, account: Connected, stored) -> bool:
        """A saved sign-in counts until the service refuses it. This asks no service."""
        return (self.token_name(account) in stored and not getattr(account.provider, 'refused', False)
                and not account.provider._suspended)

    def account_of(self, pending) -> dict | None:
        """Which added account a request is about, with its address, so that the owner need not guess."""
        resource, name = base_and_account(pending.credential)
        service = resource.partition(':')[0]
        if not name or not pending.connected or self.accounts is None or not self.accounts.exists(service, name):
            return None
        return {'name': name, 'address': self.accounts.address(service, name)}

    async def status(self, query):
        waiting = self.broker.approvals.waiting()
        imessage = getattr(self.broker, 'imessage_service', None)
        notifier = getattr(self.broker, 'notifier', None)
        # The app may be reviewing a later request; otherwise show the oldest.
        pending = self.broker.approvals.find(query.get('approval')) or next(iter(waiting), None)
        details = json.loads(pending.details) if pending and pending.details else None
        return {**self.broker.status(), 'gmail_connected': TOKEN_NAME in self.broker.store.list_names(),
                'demo': self.tools.gmail._factory is not None,
                'policy_warnings': self.broker.engine.warnings(),
                'imessage_problem': imessage.problem() if imessage is not None else None,
                'mac_notifications': notifier.status() if notifier is not None else None,
                'pending_count': len(waiting),
                'job_questions': self._job_questions(),
                'waiting': [{'id': item.request_id, 'agent': item.agent, 'credential': item.credential,
                             'expires_at': item.expires_at} for item in waiting],
                'pending': {'id': pending.request_id, 'agent': pending.agent,
                            'credential': pending.credential, 'expires_at': pending.expires_at,
                            'job': pending.hold.job if pending.hold else None,
                            'account': self.account_of(pending), 'preview': details} if pending else None}

    def _job_questions(self):
        jobs = getattr(self.broker, 'jobs', None)
        return jobs.open_questions if jobs is not None else 0

    def _jobs(self):
        jobs = getattr(self.broker, 'jobs', None)
        if jobs is None:
            raise Refused(503, 'Jobs are not available on this broker.')
        return jobs

    async def list_jobs(self, query):
        jobs, builder = self._jobs(), getattr(self.broker, 'builder', None)
        return {'jobs': await asyncio.to_thread(jobs.all), 'projects': jobs.projects,
                'texted': builder.busy() if builder is not None else []}

    async def answer_job_question(self, payload):
        await self._change_jobs(409, 'answer', payload.get('question_id'), payload.get('answer'))
        return {'answered': True}

    async def remove_job(self, payload):
        builder = getattr(self.broker, 'builder', None)
        if builder is not None and payload.get('job_id') in builder.busy():
            raise Refused(409, 'Stop this job first.')
        if builder is not None and payload.get('job_id') in builder.unsaved():
            raise Refused(409, 'The report of this job is being saved. Try again in a moment.')
        if builder is not None and builder.starting():  # it could be this one
            raise Refused(409, 'A job is just starting. Try again in a moment.')
        await self._change_jobs(404, 'remove', payload.get('job_id'))
        return {'removed': True}

    async def stop_job(self, payload):
        builder, job_id = getattr(self.broker, 'builder', None), payload.get('job_id')
        if builder is None or not isinstance(job_id, str) or not await builder.stop(job_id):
            raise Refused(409, 'That job is not going any more. Press Refresh.')
        self.audit_applied('job:stop', 'operator-jobs', 'completed')
        return {'stopped': True}

    async def add_job_project(self, payload):
        await self._change_jobs(400, 'add_project', payload.get('repo'))
        return {'projects': self._jobs().projects}

    async def remove_job_project(self, payload):
        repo, builder = payload.get('repo'), getattr(self.broker, 'builder', None)

        async def do():
            await self._change_jobs(400, 'remove_project', repo)
            if builder is not None and isinstance(repo, str):
                await builder.removed(repo)
        await to_the_end(do())  # its jobs end, also when the page is closed meanwhile
        return {'projects': self._jobs().projects}

    async def _change_jobs(self, refusal, method, *arguments):
        change = getattr(self._jobs(), method)

        async def do():
            with self.broker.held.removing(*arguments) if method == 'remove' else nullcontext():
                await asyncio.to_thread(change, *arguments)
            self.audit_applied('job:' + method, 'operator-jobs', 'completed')
        try:
            await to_the_end(do())  # what is saved is also logged
        except JobError as exc:
            raise Refused(refusal, str(exc))

    async def access(self, query):
        stored = self.broker.store.list_names()
        if self.tools.gmail._factory is not None:
            stored = [*stored, TOKEN_NAME]  # sample mail
        # Not in a thread: the first read of the mode creates its file, and status reads it too.
        return {'agents': overview(self.broker),
                'used': list(self.broker.passed)[::-1],  # newest first; the map shows it as movement
                'services': [{'id': service.id, 'label': service.label,
                              'connected': self.works(self.connected[service.id, ''], stored)} for service in SERVICES.values()],
                'accounts': [{'service': account.service, 'name': account.name, 'id': account.id,
                              'connected': self.works(account, stored)}
                             for account in self.connected.values() if account.name]}

    async def agents(self, query):
        registry = getattr(self.broker, 'agent_registry', None)
        return {'agents': registry.list_agents() if registry is not None else [],
                'available': registry is not None}

    async def connections(self, query):
        shown = [account for service in SERVICES for account in self.connected.values() if account.service == service]
        infos = await asyncio.gather(*(asyncio.to_thread(account.google.info if account.google is not None else account.provider.check)
                                       for account in shown))
        registry = getattr(self.broker, 'agent_registry', None)
        active_agents = [agent for agent in registry.list_agents()
                         if agent.get('status') == 'active'] if registry is not None else []
        grants_store = getattr(self.broker, 'temporary_grants', None)
        live_grants = grants_store.list_grants() if grants_store is not None else []
        for account, service_info in zip(shown, infos):
            service = account.service
            if account.name:
                if self.connected.get((service, account.name)) is not account or not self.accounts.exists(service, account.name):
                    continue  # removed, and perhaps replaced, while the services were asked
                service_info['name'] = account.name
                service_info['id'] = account.id
            prefix = for_account(SERVICES[service].resources[0], account.name).partition(':')[0] + ':'
            service_agents = []
            for agent in active_agents:
                view = self.permissions.view(agent['id'], service=service, account=account.name)
                temporary = [
                    {'resource': row['resource'], 'permission': row['permission'],
                     'expires_at': row['expires_at']}
                    for row in live_grants
                    if row.get('status') == 'active'
                    and row.get('agent_id') == agent['id']
                    and row.get('resource', '').startswith(prefix)
                ]
                service_agents.append({
                    'id': agent['id'], 'name': agent['name'],
                    'permissions': view['permissions'],
                    'temporary_grants': temporary,
                })
            service_info['agents'] = service_agents
        return {'services': [info for info in infos if 'agents' in info]}

    async def reconnect_status(self, query):
        account = self.chosen(query, query.get('service', 'gmail'), exact=True)
        if account.google is None:
            raise ValueError()
        return account.google.reconnect_status()

    async def grants(self, query):
        return get_grants(self.broker)

    async def read_imessage(self, query):
        service = getattr(self.broker, 'imessage_service', None)
        return await service.snapshot() if service is not None else _imessage_unavailable()

    async def api_keys(self, query):
        links = self.broker.api_links.all()
        names = [name for name in self.broker.store.list_names() if not name.startswith(INTERNAL_PREFIX)]
        # A link outlives a deleted key, so that storing the key again does not release it.
        return {'withhold_all': self.broker.api_links.withhold_all,
                'keys': [{'name': name, 'stored': name in names,
                          'link': asdict(links[name]) if name in links else None,
                          'key_changed': self.broker.api_links.key_changed(name)}
                         for name in sorted({*names, *links})]}

    async def read_permissions(self, query):
        account = self.chosen(query, query.get('service', 'gmail'))
        return self.permissions.view(query.get('agent_id', ''), service=account.service, account=account.name)

    async def activity(self, query):
        return {'activity': await asyncio.to_thread(self.broker.audit.recent, 50)}

    async def activity_check(self, query):
        return await asyncio.to_thread(self.broker.audit.check)

    @staticmethod
    def _main_mail_only(given):
        # Never answer about the main mailbox when another was asked for.
        if given.get('account') not in (None, '', MAIN):
            raise Refused(400, 'The app shows and sends mail only for the main Gmail account.')

    async def mail(self, query, action):
        self._main_mail_only(query)
        arguments = {}
        if action == 'inbox':
            arguments = {'query': query.get('query', 'in:inbox'), 'page_token': query.get('page_token')}
        elif action == 'drafts':
            arguments = {'page_token': query.get('page_token')}
        elif action == 'read':
            arguments = {'message_id': query.get('id', '')}
        data = await asyncio.to_thread(self.tools.gmail.call, action, **arguments)
        if action == 'drafts':
            for draft in data['drafts']:
                draft['attempted'] = draft['id'] in self.tools._sent_drafts
        self.tools.audit('operator', 'gmail:read' if action != 'drafts' else 'gmail:draft', action, self.mode(), 'completed')
        return data

    async def disconnect(self, payload):
        account = self.chosen(payload, payload.get('service'), exact=True)
        async with account.lock:
            if self.connected.get((account.service, account.name)) is not account:
                raise Refused(404, 'That account no longer exists. Reload and choose another.')
            await self._disconnect(account)
        self.audit_applied(account.resource, 'disconnect', 'completed')
        return {'service': account.service, 'status': 'disconnected'}

    async def _disconnect(self, account):
        # Gate queued provider calls before canceling approvals and deleting credentials in a worker.
        account.provider._suspended = True
        self.broker.invalidate_agent_requests()
        try:
            await _settled_to_thread((account.google or account.provider).disconnect)
        finally:
            self.broker.invalidate_agent_requests()

    async def add_account(self, payload):
        async with self.changing:
            return await _settled(self._add_account(payload))

    async def _add_account(self, payload):
        service, name = payload.get('service'), payload.get('name')
        if self.accounts is None:
            raise Refused(503, 'Accounts cannot be added on this broker.')
        # Rules and grants left from an earlier account with this name must never apply to the new one.
        self.accounts.check_new(service, name)
        self._forget_access(service, name)
        await asyncio.to_thread(self.accounts.add, service, name)
        self._keep(service, name, self.accounts.tools(service, name).provider)
        self.audit_applied(self.connected[service, name].resource, 'add', 'completed')
        return {'service': service, 'name': name}

    async def remove_account(self, payload):
        async with self.changing:
            return await _settled(self._remove_account(payload))

    async def _remove_account(self, payload):
        account = self.chosen(payload, payload.get('service'), exact=True)
        if not account.name:
            raise Refused(400, 'The main account can be disconnected, not removed.')
        async with account.lock:
            if self.connected.get((account.service, account.name)) is not account:
                raise Refused(404, 'That account no longer exists. Reload and choose another.')
            await self._disconnect(account)
            # Before the account goes: if the policy file cannot be changed, the owner can repair it and remove again.
            self._forget_access(account.service, account.name)
            await asyncio.to_thread(self.accounts.remove, account.service, account.name)
            del self.connected[account.service, account.name]
        self.audit_applied(account.resource, 'remove', 'completed')
        return {'service': account.service, 'name': account.name}

    def _forget_access(self, service, name):
        self.permissions.forget(service, name)
        grants = getattr(self.broker, 'temporary_grants', None)
        gone = {for_account(resource, name) for resource in SERVICES[service].resources}
        for grant in grants.list_grants() if grants is not None else ():
            if grant['resource'] in gone and grant['revoked_at'] is None:
                grants.revoke(grant['id'])

    async def reconnect(self, payload, action):
        account = self.chosen(payload, action.removesuffix('-reconnect'), exact=True)
        async with account.lock:
            if self.connected.get((account.service, account.name)) is not account:
                raise Refused(404, 'That account no longer exists. Reload and choose another.')
            if self.replaces_unasked(account, payload):
                raise Refused(409, ALREADY_CONNECTED)
            self.broker.invalidate_agent_requests()
            try:
                data = account.google.begin_reconnect()
            finally:
                self.broker.invalidate_agent_requests()
        return data

    async def connect_github(self, payload):
        token = payload.get('token')
        if not isinstance(token, str):
            raise ValueError()
        chosen = self.chosen(payload, 'github', exact=True)
        github = chosen.provider
        async with chosen.lock:
            if self.connected.get(('github', chosen.name)) is not chosen:
                raise Refused(404, 'That account no longer exists. Reload and choose another.')
            if self.replaces_unasked(chosen, payload):
                raise Refused(409, ALREADY_CONNECTED)
            old_suspended = github._suspended
            github._suspended = True
            self.broker.invalidate_agent_requests()
            try:
                account = await _settled_to_thread(github.connect, token)
            except GitHubError:
                github._suspended = old_suspended
                self.audit_applied(chosen.resource, 'connect', 'failed')
                raise GitHubError('GitHub could not validate the supplied token.') from None
            except asyncio.CancelledError:
                if github._suspended:
                    github._suspended = old_suspended
                raise
            except BaseException:
                # A rejected candidate must leave a working old token usable.
                github._suspended = old_suspended
                raise
            finally:
                self.broker.invalidate_agent_requests()
        safe_account = {}
        if isinstance(account, dict):
            if isinstance(account.get('login'), str):
                safe_account['login'] = account['login']
            if type(account.get('id')) is int:
                safe_account['id'] = account['id']
        self.audit_applied(chosen.resource, 'connect', 'completed')
        return {'service': 'github', 'status': 'connected', 'account': safe_account}

    async def create_grant(self, payload):
        data = create_grant(self.broker, payload)
        self.tools.audit('operator', 'temporary-access', 'grant-create', self.mode(), 'completed')
        return data

    async def revoke_grant(self, payload):
        data = revoke_grant(self.broker, payload)
        self.tools.audit('operator', 'temporary-access', 'grant-revoke', self.mode(), 'completed')
        return data

    async def answer_approval(self, payload):
        pending = self.broker.approvals.find(payload.get('id'))
        if pending is not None and type(payload.get('approved')) is not bool:
            raise ValueError()
        if pending is None or not self.broker.approvals.resolve(pending, payload['approved']):
            raise Refused(409, 'This approval expired or changed. Refresh and review the current request.')
        return {'approved': payload['approved']}

    async def withhold_api_keys(self, payload):
        withhold = payload.get('withhold')
        if type(withhold) is not bool:
            raise ValueError()
        change = 'withhold' if withhold else 'release'
        self.broker.invalidate_agent_requests()
        try:
            await _settled_to_thread(self.broker.api_links.set_withhold_all, withhold)
        except Exception:
            self.audit_applied('api-key:all', change, 'failed')
            raise
        finally:
            self.broker.invalidate_agent_requests()
        self.audit_applied('api-key:all', change, 'completed')
        return {'withhold_all': withhold}

    async def change_api_key_link(self, payload, action):
        name = payload.get('name')
        change = action.removeprefix('api-key-')
        label = f'api-key:{name}' if name in self.broker.store.list_names() or name in self.broker.api_links else 'api-key:unknown'
        # Work approved under the old settings must not run under the new ones.
        self.broker.invalidate_agent_requests()
        try:
            if change == 'link':
                values = {key: value for key, value in payload.items() if key != 'name'}
                await _settled_to_thread(self.broker.api_links.save, name, values)
            elif not await _settled_to_thread(self.broker.api_links.remove, name):
                raise ApiError('This key is not linked to an API.')
        except Exception:
            self.audit_applied(label, change, 'failed')
            raise
        finally:
            self.broker.invalidate_agent_requests()
        self.audit_applied(label, change, 'completed')
        return {'name': name}

    async def save_permissions(self, payload):
        agent_id = payload.get('agent_id')
        if not isinstance(agent_id, str):
            raise ValueError()
        account = self.chosen(payload, payload.get('service', 'gmail'))
        try:
            data = self.permissions.save(agent_id, payload.get('permissions'), payload.get('revision'),
                                         acknowledge_time_windows=payload.get('acknowledge_time_windows', False),
                                         service=account.service, account=account.name)
        except Exception:
            self.tools.audit('operator', 'permissions:update', 'operator-settings', self.mode(), 'failed')
            raise
        self.tools.audit('operator', 'permissions:update', agent_id, self.mode(), 'completed')
        return data

    async def register_agent(self, payload):
        name = payload.get('name')
        ttl_hours = payload.get('ttl_hours', 720)
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', name):
            raise ValueError()
        if type(ttl_hours) is not int or not 1 <= ttl_hours <= 8760:
            raise ValueError()
        registry = getattr(self.broker, 'agent_registry', None)
        if registry is None:
            raise Refused(503, 'Agent identity management is unavailable.')
        credential_path = agent_credentials.credential_path(self.broker.config, name)
        # Fail before creating an identity when a prior credential needs attention.
        if credential_path.exists():
            self.tools.audit('operator', 'agent:register', name, self.mode(), 'failed')
            raise Refused(409, 'Choose a different agent name; existing identity credentials are not overwritten.')
        created = None
        try:
            created = registry.register(name, ttl_hours=ttl_hours)
            agent_credentials.create(credential_path, created['token'])
        except (ValueError, KeyError):
            self.tools.audit('operator', 'agent:register', name, self.mode(), 'failed')
            raise Refused(400, 'That name may already be registered or reserved. Choose a different agent name.')
        except OSError:
            if created is not None:
                try:
                    registry.revoke(created['agent']['id'])
                except Exception:
                    pass
            self.tools.audit('operator', 'agent:register', name, self.mode(), 'failed')
            raise Refused(500, 'Could not save the private credential file. The identity was revoked; check the credential folder before retrying.')
        except Exception:
            if created is not None:
                try:
                    registry.revoke(created['agent']['id'])
                except Exception:
                    pass
            self.tools.audit('operator', 'agent:register', name, self.mode(), 'failed')
            raise Refused(500, 'Could not register this identity. Check the broker state and try again.')
        self.tools.audit('operator', 'agent:register', name, self.mode(), 'completed')
        return {'agent': created['agent'], 'credential_path': str(credential_path.resolve())}

    async def reissue_agent(self, payload):
        agent_id, ttl_hours = payload.get('id'), payload.get('ttl_hours', 720)
        if (not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', agent_id)
                or type(ttl_hours) is not int or not 1 <= ttl_hours <= 8760):
            raise ValueError()
        registry = getattr(self.broker, 'agent_registry', None)
        if registry is None:
            raise Refused(503, 'Agent identity management is unavailable.')
        # The agent enrolled from --token-file keeps using that file, which is also read at every start.
        bootstrap = getattr(self.broker, 'bootstrap_credential', None)
        own_directory = bootstrap is None or bootstrap[0] != agent_id
        path = agent_credentials.credential_path(self.broker.config, agent_id) if own_directory else bootstrap[1]

        def install(token):
            agent_credentials.replace(path, token, own_directory=own_directory)
        try:
            agent = registry.reissue(agent_id, ttl_hours, install)
        except (AgentRegistryError, OSError) as exc:
            self.audit_applied('agent:reissue', agent_id, 'failed')
            reason = (str(exc) if isinstance(exc, AgentRegistryError)
                      else 'Could not save the new credential file. The current credential still works.')
            raise Refused(400, reason)
        # Requests made with the old credential can no longer succeed.
        self.broker.approvals.reject_agent_requests(agent_id)
        self.audit_applied('agent:reissue', agent_id, 'completed')
        return {'agent': agent, 'credential_path': str(path)}

    async def revoke_agent(self, payload):
        agent_id = payload.get('id')
        if not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', agent_id):
            raise ValueError()
        registry = getattr(self.broker, 'agent_registry', None)
        if registry is None:
            raise Refused(503, 'Agent identity management is unavailable.')
        found = registry.revoke(agent_id)
        # Its waiting requests can no longer succeed, so take them off the operator's screen.
        self.broker.approvals.reject_agent_requests(agent_id)
        self.tools.audit('operator', 'agent:revoke', agent_id, self.mode(), 'completed' if found else 'failed')
        if not found:
            raise Refused(404, 'Identity not found.')
        return {'revoked': True}

    async def change_imessage(self, payload, action):
        if action == 'imessage-pair':
            agent_id = payload.get('agent_id')
            if not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', agent_id):
                raise ValueError()
        service = getattr(self.broker, 'imessage_service', None)
        if service is None:
            raise Refused(503, 'iMessage is unavailable on this broker.')
        if action == 'imessage-pair':
            try:
                data = await service.start_pairing(agent_id)
            except ValueError:
                raise Refused(400, 'Choose an active enrolled agent to pair with iMessage.')
        else:
            data = await getattr(service, IMESSAGE_MUTATIONS[action])()
        return data

    async def change_mac_notifications(self, payload):
        notifier = getattr(self.broker, 'notifier', None)
        if type(payload.get('enabled')) is not bool:
            raise ValueError()
        if notifier is None or notifier.status() is None:
            raise Refused(503, 'The Mac notification app is not installed.')
        try:
            data = await (notifier.enable() if payload['enabled'] else notifier.disable())
        except NotifierError as exc:
            raise Refused(409, str(exc))
        return data

    async def change_mode(self, payload):
        # The app names the mode it wants, so a repeated click cannot flip it back.
        wanted = payload.get('mode')
        if wanted is None:
            data = {'mode': self.broker.toggle_mode()}
        elif wanted in ('auto', 'manual'):
            data = {'mode': self.broker.set_mode(wanted)}
        else:
            raise ValueError()
        return data

    async def save_draft(self, payload):
        self._main_mail_only(payload)
        allowed = ('to', 'subject', 'body', 'cc', 'bcc')
        if any(not isinstance(payload.get(k, ''), str) for k in allowed):
            raise ValueError()
        result = await self.tools.save_own_draft(**{k: payload.get(k, '') for k in allowed})
        return JSONResponse(result, status_code=200 if result['ok'] else 400)

    async def send_draft(self, payload):
        self._main_mail_only(payload)
        if not isinstance(payload.get('draft_id'), str):
            raise ValueError()
        result = await self.tools.send_draft('operator', payload['draft_id'], trusted_operator=True)
        return JSONResponse(result)  # this already says whether it was sent
