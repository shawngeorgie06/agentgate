"""What the operator app can ask the broker to do: one method for each address under /api.

``dashboard.py`` checks the key and the size of a request before anything here runs, and turns errors into replies.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import asdict
from functools import partial
from pathlib import Path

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
from broker.notifier import NotifierError
from broker.permissions import Permissions
from broker.services import SERVICES

SERVICE_TOKENS = {'gmail': TOKEN_NAME, 'github': GITHUB_TOKEN, 'calendar': CALENDAR_TOKEN}
# POST action -> broker.imessage_service method. 'imessage-pair' takes an agent_id instead.
IMESSAGE_MUTATIONS = {
    'imessage-pair': 'start_pairing',
    'imessage-pair-cancel': 'cancel_pairing',
    'imessage-enable': 'enable',
    'imessage-disable': 'disable',
    'imessage-unpair': 'unpair',
    'imessage-style-reset': 'reset_style',
    'imessage-approvals-enable': 'enable_approvals',
    'imessage-approvals-disable': 'disable_approvals',
}
ALREADY_CONNECTED = ('An account is already connected, so nothing changed. Press Refresh to see it, '
                     'then tick the box if you want to replace it.')


def _imessage_unavailable():
    return {'available': False, 'enabled': False, 'paired': False, 'running': False, 'approvals': False,
            'agent': None,
            'model': {'available': False, 'reason': 'iMessage is not available on this broker.'},
            'pairing': None, 'recent': [],
            'style': {'messages': 0, 'learning': True, 'needed': MIN_MESSAGES}, 'error': None,
            'connected': False, 'grant_path': None}


async def _settled_to_thread(function, *args):
    """Keep mutation locks until their worker finishes, even if HTTP is canceled."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    canceled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            canceled = True
            continue
        except BaseException:
            if canceled:
                raise asyncio.CancelledError from None
            raise
    if canceled:
        raise asyncio.CancelledError
    return result


class Refused(Exception):
    """An answer that is not a success, with its HTTP status."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status


class OperatorApi:
    """Each method gets the query or the JSON body, and gives back the data for the app."""

    def __init__(self, broker, tools: GmailTools, *, github=None, calendar=None):
        self.broker, self.tools = broker, tools
        self.permissions = Permissions(broker)
        self.gmail_mutation_lock = asyncio.Lock()
        self.github_mutation_lock = asyncio.Lock()
        self.calendar_mutation_lock = asyncio.Lock()
        client_file = os.environ.get(
            'GMAIL_CLIENT_PATH',
            str(Path(broker.config.credentials_path).expanduser().parent / 'oauth-client.json'),
        )
        self.gmail_connection = GmailConnection(broker, tools.gmail, client_file)
        self.github = github or GitHub(broker.store)
        # Calendar has its own Google sign-in and token; the OAuth client file is shared with Gmail.
        self.calendar_connection = CalendarConnection(broker, calendar or Calendar(broker.store), client_file)
        self.providers = {'gmail': tools.gmail, 'github': self.github, 'calendar': self.calendar_connection.provider}
        self.google_connections = {'gmail': (self.gmail_connection, self.gmail_mutation_lock),
                                   'calendar': (self.calendar_connection, self.calendar_mutation_lock)}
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
            'draft': self.save_draft,
            'send': self.send_draft,
        }

    async def close(self):
        await self.gmail_connection.close()
        await self.calendar_connection.close()

    def mode(self):
        return state.read_mode(self.broker.config.state_path)

    def audit_applied(self, resource, change, decision):
        self.broker.audit.log_applied(agent='operator', credential_requested=resource, policy_matched=change,
                                      decision=decision, mode=self.mode(), token_expiry=None)

    def audit_connection(self, service, change, decision):
        self.audit_applied(f'connection:{service}', change, decision)

    def replaces_unasked(self, service, payload):
        # The page may be older than the connection, so the owner's tick is checked here too.
        return (payload.get('replace') is not True and not getattr(self.providers[service], '_suspended', False)
                and SERVICE_TOKENS[service] in self.broker.store.list_names())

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
                'waiting': [{'id': item.request_id, 'agent': item.agent, 'credential': item.credential,
                             'expires_at': item.expires_at} for item in waiting],
                'pending': {'id': pending.request_id, 'agent': pending.agent,
                            'credential': pending.credential, 'expires_at': pending.expires_at,
                            'preview': details} if pending else None}

    async def access(self, query):
        # A saved sign-in counts until the service refuses it. This asks no service itself.
        stored = self.broker.store.list_names()
        if self.tools.gmail._factory is not None:
            stored = [*stored, TOKEN_NAME]  # sample mail
        # Not in a thread: the first read of the mode creates its file, and status reads it too.
        return {'agents': overview(self.broker),
                'used': list(self.broker.passed)[::-1],  # newest first; the map shows it as movement
                'services': [{'id': service.id, 'label': service.label,
                              'connected': SERVICE_TOKENS[service.id] in stored
                              and not getattr(self.providers[service.id], 'refused', False)
                              and not self.providers[service.id]._suspended} for service in SERVICES.values()]}

    async def agents(self, query):
        registry = getattr(self.broker, 'agent_registry', None)
        return {'agents': registry.list_agents() if registry is not None else [],
                'available': registry is not None}

    async def connections(self, query):
        gmail_info, github_info, calendar_info = await asyncio.gather(
            asyncio.to_thread(self.gmail_connection.info),
            asyncio.to_thread(self.github.check),
            asyncio.to_thread(self.calendar_connection.info),
        )
        registry = getattr(self.broker, 'agent_registry', None)
        active_agents = [agent for agent in registry.list_agents()
                         if agent.get('status') == 'active'] if registry is not None else []
        grants_store = getattr(self.broker, 'temporary_grants', None)
        live_grants = grants_store.list_grants() if grants_store is not None else []
        for service_info in (gmail_info, github_info, calendar_info):
            service = service_info['service']
            prefix = service + ':'
            service_agents = []
            for agent in active_agents:
                view = self.permissions.view(agent['id'], service=service)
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
        return {'services': [gmail_info, github_info, calendar_info]}

    async def reconnect_status(self, query):
        service = query.get('service', 'gmail')
        if service not in self.google_connections:
            raise ValueError()
        return self.google_connections[service][0].reconnect_status()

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
        return self.permissions.view(query.get('agent_id', ''), service=query.get('service', 'gmail'))

    async def activity(self, query):
        return {'activity': await asyncio.to_thread(self.broker.audit.recent, 50)}

    async def activity_check(self, query):
        return await asyncio.to_thread(self.broker.audit.check)

    async def mail(self, query, action):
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
        service = payload.get('service')
        if service not in SERVICES:
            raise ValueError()
        if service in self.google_connections:
            connection, lock = self.google_connections[service]
            async with lock:
                # Gate queued provider calls before canceling approvals
                # and deleting credentials in a worker.
                connection.provider._suspended = True
                self.broker.invalidate_agent_requests()
                try:
                    await _settled_to_thread(connection.disconnect)
                finally:
                    self.broker.invalidate_agent_requests()
        else:
            async with self.github_mutation_lock:
                self.github._suspended = True
                self.broker.invalidate_agent_requests()
                try:
                    await _settled_to_thread(self.github.disconnect)
                finally:
                    self.broker.invalidate_agent_requests()
        self.audit_connection(service, 'disconnect', 'completed')
        return {'service': service, 'status': 'disconnected'}

    async def reconnect(self, payload, action):
        connection, lock = self.google_connections[action.removesuffix('-reconnect')]
        async with lock:
            if self.replaces_unasked(action.removesuffix('-reconnect'), payload):
                raise Refused(409, ALREADY_CONNECTED)
            self.broker.invalidate_agent_requests()
            try:
                data = connection.begin_reconnect()
            finally:
                self.broker.invalidate_agent_requests()
        return data

    async def connect_github(self, payload):
        token = payload.get('token')
        if not isinstance(token, str):
            raise ValueError()
        async with self.github_mutation_lock:
            if self.replaces_unasked('github', payload):
                raise Refused(409, ALREADY_CONNECTED)
            old_suspended = self.github._suspended
            self.github._suspended = True
            self.broker.invalidate_agent_requests()
            try:
                account = await _settled_to_thread(self.github.connect, token)
            except GitHubError:
                self.github._suspended = old_suspended
                self.audit_connection('github', 'connect', 'failed')
                raise GitHubError('GitHub could not validate the supplied token.') from None
            except asyncio.CancelledError:
                if self.github._suspended:
                    self.github._suspended = old_suspended
                raise
            except BaseException:
                # A rejected candidate must leave a working old token usable.
                self.github._suspended = old_suspended
                raise
            finally:
                self.broker.invalidate_agent_requests()
        safe_account = {}
        if isinstance(account, dict):
            if isinstance(account.get('login'), str):
                safe_account['login'] = account['login']
            if type(account.get('id')) is int:
                safe_account['id'] = account['id']
        self.audit_connection('github', 'connect', 'completed')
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
        if pending is None:
            raise Refused(409, 'This approval expired or changed. Refresh and review the current request.')
        if type(payload.get('approved')) is not bool:
            raise ValueError()
        self.broker.approvals.resolve(pending, payload['approved'])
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
        try:
            data = self.permissions.save(agent_id, payload.get('permissions'), payload.get('revision'),
                                         acknowledge_time_windows=payload.get('acknowledge_time_windows', False),
                                         service=payload.get('service', 'gmail'))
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
        allowed = ('to', 'subject', 'body', 'cc', 'bcc')
        if any(not isinstance(payload.get(k, ''), str) for k in allowed):
            raise ValueError()
        data = await asyncio.to_thread(self.tools.gmail.call, 'draft', **{k: payload.get(k, '') for k in allowed})
        self.tools.audit('operator', 'gmail:draft', 'draft', self.mode(), 'completed')
        return data

    async def send_draft(self, payload):
        if not isinstance(payload.get('draft_id'), str):
            raise ValueError()
        result = await self.tools.send_draft('operator', payload['draft_id'], trusted_operator=True)
        return JSONResponse(result)  # this already says whether it was sent
