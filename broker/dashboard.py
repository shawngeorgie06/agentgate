"""Local operator app. Its credential is deliberately separate from agent MCP auth."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastmcp.server.http import HostOriginGuardMiddleware
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route

from broker import agent_credentials, state
from broker.access import overview
from broker.agent_registry import AgentRegistryError
from broker.connections import CalendarConnection, GmailConnection
from broker.credential_store import CredentialDecryptionError
from broker.gmail_tools import GmailTools
from broker.integrations.api_proxy import ApiError
from broker.integrations.gmail import INTERNAL_PREFIX, GmailError, TOKEN_NAME
from broker.integrations.calendar import Calendar, CalendarError, TOKEN_NAME as CALENDAR_TOKEN
from broker.integrations.github import GitHub, GitHubError, TOKEN_NAME as GITHUB_TOKEN
from broker.imessage_style import MIN_MESSAGES
from broker.notifier import NotifierError
from broker.grants_dashboard import create_grant, get_grants, revoke_grant
from broker.grants import GrantError
from broker.permissions import Permissions, PermissionConflict
from broker.policy_engine import PolicyError
from broker.services import SERVICES

ASSETS = Path(__file__).with_name('web')
ASSET_TYPES = {'.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
               '.webp': 'image/webp', '.woff2': 'font/woff2', '.txt': 'text/plain'}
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


def create_dashboard(mcp_app, broker, tools: GmailTools, operator_token: str, *, github=None, calendar=None):
    permissions = Permissions(broker)
    open_requests = {}  # code -> when it expires
    gmail_mutation_lock = asyncio.Lock()
    github_mutation_lock = asyncio.Lock()
    calendar_mutation_lock = asyncio.Lock()
    client_file = os.environ.get(
        'GMAIL_CLIENT_PATH',
        str(Path(broker.config.credentials_path).expanduser().parent / 'oauth-client.json'),
    )
    gmail_connection = GmailConnection(broker, tools.gmail, client_file)
    github = github or GitHub(broker.store)
    # Calendar has its own Google sign-in and token; the OAuth client file is shared with Gmail.
    calendar_connection = CalendarConnection(broker, calendar or Calendar(broker.store), client_file)
    providers = {'gmail': tools.gmail, 'github': github, 'calendar': calendar_connection.provider}
    google_connections = {'gmail': (gmail_connection, gmail_mutation_lock),
                          'calendar': (calendar_connection, calendar_mutation_lock)}

    def audit_applied(resource, change, decision):
        broker.audit.log_applied(agent='operator', credential_requested=resource, policy_matched=change,
                                 decision=decision, mode=state.read_mode(broker.config.state_path), token_expiry=None)

    def audit_connection(service, change, decision):
        audit_applied(f'connection:{service}', change, decision)

    async def asset(request):
        name = request.path_params.get('asset', 'index.html')
        # Named here, because Python does not know every one of these types on every system.
        kind = ASSET_TYPES.get(Path(name).suffix)
        if not re.fullmatch(r'[a-z-]+\.[a-z0-9]+', name) or kind is None or not (ASSETS / name).is_file():
            return JSONResponse({'ok': False}, status_code=404)
        return FileResponse(ASSETS / name, media_type=kind, headers={
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
            'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            'X-Content-Type-Options': 'nosniff',
        })

    async def open_with_proof(request, headers):
        """Let the Mac notification app open the page without putting the key in a link.

        The app asks for `identity` with a random number. The answer proves that this is AgentGate and holds a new code.
        The app then opens the page with its own proof for that code, and the page trades it for the key: once, within
        a minute, and only with this running broker. The broker chooses the code, so an old link can never work again.
        The real port is part of both proofs, so no other program can pass one on.
        """
        port = (request.scope.get('server') or (None, None))[1]

        def proof(purpose, *parts):
            text = ':'.join((f'agentgate-{purpose}', str(port), *parts))
            return hmac.new(operator_token.encode(), text.encode(), hashlib.sha256).hexdigest()
        now = time.monotonic()
        for code in [code for code, expires in open_requests.items() if expires <= now]:
            del open_requests[code]
        if request.method == 'GET':
            nonce = request.query_params.get('nonce', '')
            if not re.fullmatch(r'[0-9a-f]{32}', nonce):
                return JSONResponse({'ok': False}, status_code=400, headers=headers)
            if len(open_requests) >= 64:
                del open_requests[next(iter(open_requests))]
            code = secrets.token_hex(16)
            open_requests[code] = now + 60
            return JSONResponse({'ok': True, 'code': code, 'proof': proof('identity', nonce, code)}, headers=headers)
        code, _, supplied = request.headers.get('x-agentgate-open', '').partition('.')
        if code not in open_requests or not secrets.compare_digest(supplied.encode(), proof('open', code).encode()):
            return JSONResponse({'ok': False}, status_code=401, headers=headers)
        del open_requests[code]
        return JSONResponse({'ok': True, 'key': operator_token}, headers=headers)

    def replaces_unasked(service, payload):
        # The page may be older than the connection, so the owner's tick is checked here too.
        return (payload.get('replace') is not True and not getattr(providers[service], '_suspended', False)
                and SERVICE_TOKENS[service] in broker.store.list_names())

    def already_connected(headers):
        return JSONResponse({'ok': False, 'reason': 'An account is already connected, so nothing changed. Press Refresh to see it, '
                             'then tick the box if you want to replace it.'}, status_code=409, headers=headers)

    async def api(request):
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
        if (request.method, request.path_params['action']) in (('GET', 'identity'), ('POST', 'open')):
            return await open_with_proof(request, headers)
        supplied = request.headers.get('authorization', '').removeprefix('Bearer ')
        if not secrets.compare_digest(supplied.encode(), operator_token.encode()):
            return JSONResponse({'ok': False, 'reason': 'Open the app from the operator launcher.'}, status_code=401, headers=headers)
        action = request.path_params['action']
        try:
            if request.method == 'GET' and action == 'status':
                waiting = broker.approvals.waiting()
                imessage = getattr(broker, 'imessage_service', None)
                notifier = getattr(broker, 'notifier', None)
                # The app may be reviewing a later request; otherwise show the oldest.
                pending = broker.approvals.find(request.query_params.get('approval')) or next(iter(waiting), None)
                details = json.loads(pending.details) if pending and pending.details else None
                data = {**broker.status(), 'gmail_connected': TOKEN_NAME in broker.store.list_names(),
                        'demo': tools.gmail._factory is not None,
                        'policy_warnings': broker.engine.warnings(),
                        'imessage_problem': imessage.problem() if imessage is not None else None,
                        'mac_notifications': notifier.status() if notifier is not None else None,
                        'pending_count': len(waiting),
                        'waiting': [{'id': item.request_id, 'agent': item.agent, 'credential': item.credential,
                                     'expires_at': item.expires_at} for item in waiting],
                        'pending': {'id': pending.request_id, 'agent': pending.agent,
                                    'credential': pending.credential, 'expires_at': pending.expires_at,
                                    'preview': details} if pending else None}
            elif request.method == 'GET' and action == 'access':
                # A saved sign-in counts until the service refuses it. This asks no service itself.
                stored = broker.store.list_names()
                if tools.gmail._factory is not None:
                    stored = [*stored, TOKEN_NAME]  # sample mail
                # Not in a thread: the first read of the mode creates its file, and status reads it too.
                data = {'agents': overview(broker),
                        'used': list(broker.passed)[::-1],  # newest first; the map shows it as movement
                        'services': [{'id': service.id, 'label': service.label,
                                      'connected': SERVICE_TOKENS[service.id] in stored
                                      and not getattr(providers[service.id], 'refused', False)
                                      and not providers[service.id]._suspended} for service in SERVICES.values()]}
            elif request.method == 'GET' and action == 'agents':
                registry = getattr(broker, 'agent_registry', None)
                data = {'agents': registry.list_agents() if registry is not None else [],
                        'available': registry is not None}
            elif request.method == 'GET' and action == 'connections':
                gmail_info, github_info, calendar_info = await asyncio.gather(
                    asyncio.to_thread(gmail_connection.info),
                    asyncio.to_thread(github.check),
                    asyncio.to_thread(calendar_connection.info),
                )
                registry = getattr(broker, 'agent_registry', None)
                active_agents = [agent for agent in registry.list_agents()
                                 if agent.get('status') == 'active'] if registry is not None else []
                grants_store = getattr(broker, 'temporary_grants', None)
                live_grants = grants_store.list_grants() if grants_store is not None else []
                for service_info in (gmail_info, github_info, calendar_info):
                    service = service_info['service']
                    prefix = service + ':'
                    service_agents = []
                    for agent in active_agents:
                        view = permissions.view(agent['id'], service=service)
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
                data = {'services': [gmail_info, github_info, calendar_info]}
            elif request.method == 'GET' and action == 'reconnect-status':
                service = request.query_params.get('service', 'gmail')
                if service not in google_connections:
                    raise ValueError()
                data = google_connections[service][0].reconnect_status()
            elif request.method == 'GET' and action == 'grants':
                data = get_grants(broker)
            elif request.method == 'GET' and action == 'imessage':
                service = getattr(broker, 'imessage_service', None)
                data = await service.snapshot() if service is not None else _imessage_unavailable()
            elif request.method == 'GET' and action == 'api-keys':
                links = broker.api_links.all()
                names = [name for name in broker.store.list_names() if not name.startswith(INTERNAL_PREFIX)]
                # A link outlives a deleted key, so that storing the key again does not release it.
                data = {'withhold_all': broker.api_links.withhold_all,
                        'keys': [{'name': name, 'stored': name in names,
                                  'link': asdict(links[name]) if name in links else None,
                                  'key_changed': broker.api_links.key_changed(name)}
                                 for name in sorted({*names, *links})]}
            elif request.method == 'GET' and action == 'permissions':
                data = permissions.view(request.query_params.get('agent_id', ''),
                                        service=request.query_params.get('service', 'gmail'))
            elif request.method == 'GET' and action == 'activity':
                data = {'activity': await asyncio.to_thread(broker.audit.recent, 50)}
            elif request.method == 'GET' and action == 'activity-check':
                data = await asyncio.to_thread(broker.audit.check)
            elif request.method == 'GET' and action in ('inbox', 'read', 'drafts'):
                arguments = {}
                if action == 'inbox':
                    arguments = {'query': request.query_params.get('query', 'in:inbox'), 'page_token': request.query_params.get('page_token')}
                elif action == 'drafts':
                    arguments = {'page_token': request.query_params.get('page_token')}
                elif action == 'read':
                    arguments = {'message_id': request.query_params.get('id', '')}
                data = await asyncio.to_thread(tools.gmail.call, action, **arguments)
                if action == 'drafts':
                    for draft in data['drafts']:
                        draft['attempted'] = draft['id'] in tools._sent_drafts
                tools.audit('operator', 'gmail:read' if action != 'drafts' else 'gmail:draft', action, state.read_mode(broker.config.state_path), 'completed')
            elif request.method == 'POST':
                if int(request.headers.get('content-length', '0')) > 262144:
                    return JSONResponse({'ok': False, 'reason': 'Request too large.'}, status_code=413, headers=headers)
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > 262144:
                        return JSONResponse({'ok': False, 'reason': 'Request too large.'}, status_code=413, headers=headers)
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError()
                if action == 'connection-disconnect':
                    service = payload.get('service')
                    if service not in SERVICES:
                        raise ValueError()
                    if service in google_connections:
                        connection, lock = google_connections[service]
                        async with lock:
                            # Gate queued provider calls before canceling approvals
                            # and deleting credentials in a worker.
                            connection.provider._suspended = True
                            broker.invalidate_agent_requests()
                            try:
                                await _settled_to_thread(connection.disconnect)
                            finally:
                                broker.invalidate_agent_requests()
                    else:
                        async with github_mutation_lock:
                            github._suspended = True
                            broker.invalidate_agent_requests()
                            try:
                                await _settled_to_thread(github.disconnect)
                            finally:
                                broker.invalidate_agent_requests()
                    audit_connection(service, 'disconnect', 'completed')
                    data = {'service': service, 'status': 'disconnected'}
                elif action in ('gmail-reconnect', 'calendar-reconnect'):
                    connection, lock = google_connections[action.removesuffix('-reconnect')]
                    async with lock:
                        if replaces_unasked(action.removesuffix('-reconnect'), payload):
                            return already_connected(headers)
                        broker.invalidate_agent_requests()
                        try:
                            data = connection.begin_reconnect()
                        finally:
                            broker.invalidate_agent_requests()
                elif action == 'github-connect':
                    token = payload.get('token')
                    if not isinstance(token, str):
                        raise ValueError()
                    async with github_mutation_lock:
                        if replaces_unasked('github', payload):
                            return already_connected(headers)
                        old_suspended = github._suspended
                        github._suspended = True
                        broker.invalidate_agent_requests()
                        try:
                            account = await _settled_to_thread(github.connect, token)
                        except GitHubError:
                            github._suspended = old_suspended
                            audit_connection('github', 'connect', 'failed')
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
                            broker.invalidate_agent_requests()
                    safe_account = {}
                    if isinstance(account, dict):
                        if isinstance(account.get('login'), str):
                            safe_account['login'] = account['login']
                        if type(account.get('id')) is int:
                            safe_account['id'] = account['id']
                    audit_connection('github', 'connect', 'completed')
                    data = {'service': 'github', 'status': 'connected', 'account': safe_account}
                elif action == 'grant-create':
                    data = create_grant(broker, payload)
                    tools.audit('operator', 'temporary-access', 'grant-create',
                                state.read_mode(broker.config.state_path), 'completed')
                elif action == 'grant-revoke':
                    data = revoke_grant(broker, payload)
                    tools.audit('operator', 'temporary-access', 'grant-revoke',
                                state.read_mode(broker.config.state_path), 'completed')
                elif action == 'approval':
                    pending = broker.approvals.find(payload.get('id'))
                    if pending is None:
                        return JSONResponse({'ok': False, 'reason': 'This approval expired or changed. Refresh and review the current request.'}, status_code=409, headers=headers)
                    if type(payload.get('approved')) is not bool:
                        raise ValueError()
                    broker.approvals.resolve(pending, payload['approved'])
                    data = {'approved': payload['approved']}
                elif action == 'api-keys-withhold':
                    withhold = payload.get('withhold')
                    if type(withhold) is not bool:
                        raise ValueError()
                    change = 'withhold' if withhold else 'release'
                    broker.invalidate_agent_requests()
                    try:
                        await _settled_to_thread(broker.api_links.set_withhold_all, withhold)
                    except Exception:
                        audit_applied('api-key:all', change, 'failed')
                        raise
                    finally:
                        broker.invalidate_agent_requests()
                    audit_applied('api-key:all', change, 'completed')
                    data = {'withhold_all': withhold}
                elif action in ('api-key-link', 'api-key-unlink'):
                    name = payload.get('name')
                    change = action.removeprefix('api-key-')
                    label = f'api-key:{name}' if name in broker.store.list_names() or name in broker.api_links else 'api-key:unknown'
                    # Work approved under the old settings must not run under the new ones.
                    broker.invalidate_agent_requests()
                    try:
                        if change == 'link':
                            values = {key: value for key, value in payload.items() if key != 'name'}
                            await _settled_to_thread(broker.api_links.save, name, values)
                        elif not await _settled_to_thread(broker.api_links.remove, name):
                            raise ApiError('This key is not linked to an API.')
                    except Exception:
                        audit_applied(label, change, 'failed')
                        raise
                    finally:
                        broker.invalidate_agent_requests()
                    audit_applied(label, change, 'completed')
                    data = {'name': name}
                elif action == 'permissions':
                    agent_id = payload.get('agent_id')
                    if not isinstance(agent_id, str):
                        raise ValueError()
                    try:
                        data = permissions.save(agent_id, payload.get('permissions'), payload.get('revision'),
                                                acknowledge_time_windows=payload.get('acknowledge_time_windows', False),
                                                service=payload.get('service', 'gmail'))
                    except Exception:
                        tools.audit('operator', 'permissions:update', 'operator-settings', state.read_mode(broker.config.state_path), 'failed')
                        raise
                    tools.audit('operator', 'permissions:update', agent_id, state.read_mode(broker.config.state_path), 'completed')
                elif action == 'agent-register':
                    name = payload.get('name')
                    ttl_hours = payload.get('ttl_hours', 720)
                    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', name):
                        raise ValueError()
                    if type(ttl_hours) is not int or not 1 <= ttl_hours <= 8760:
                        raise ValueError()
                    registry = getattr(broker, 'agent_registry', None)
                    if registry is None:
                        return JSONResponse({'ok': False, 'reason': 'Agent identity management is unavailable.'}, status_code=503, headers=headers)
                    credential_path = agent_credentials.credential_path(broker.config, name)
                    # Fail before creating an identity when a prior credential needs attention.
                    if credential_path.exists():
                        tools.audit('operator', 'agent:register', name, state.read_mode(broker.config.state_path), 'failed')
                        return JSONResponse({'ok': False, 'reason': 'Choose a different agent name; existing identity credentials are not overwritten.'}, status_code=409, headers=headers)
                    created = None
                    try:
                        created = registry.register(name, ttl_hours=ttl_hours)
                        agent_credentials.create(credential_path, created['token'])
                    except (ValueError, KeyError):
                        tools.audit('operator', 'agent:register', name, state.read_mode(broker.config.state_path), 'failed')
                        return JSONResponse({'ok': False, 'reason': 'That name may already be registered or reserved. Choose a different agent name.'}, status_code=400, headers=headers)
                    except OSError:
                        if created is not None:
                            try:
                                registry.revoke(created['agent']['id'])
                            except Exception:
                                pass
                        tools.audit('operator', 'agent:register', name, state.read_mode(broker.config.state_path), 'failed')
                        return JSONResponse({'ok': False, 'reason': 'Could not save the private credential file. The identity was revoked; check the credential folder before retrying.'}, status_code=500, headers=headers)
                    except Exception:
                        if created is not None:
                            try:
                                registry.revoke(created['agent']['id'])
                            except Exception:
                                pass
                        tools.audit('operator', 'agent:register', name, state.read_mode(broker.config.state_path), 'failed')
                        return JSONResponse({'ok': False, 'reason': 'Could not register this identity. Check the broker state and try again.'}, status_code=500, headers=headers)
                    tools.audit('operator', 'agent:register', name, state.read_mode(broker.config.state_path), 'completed')
                    data = {'agent': created['agent'], 'credential_path': str(credential_path.resolve())}
                elif action == 'agent-reissue':
                    agent_id, ttl_hours = payload.get('id'), payload.get('ttl_hours', 720)
                    if (not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', agent_id)
                            or type(ttl_hours) is not int or not 1 <= ttl_hours <= 8760):
                        raise ValueError()
                    registry = getattr(broker, 'agent_registry', None)
                    if registry is None:
                        return JSONResponse({'ok': False, 'reason': 'Agent identity management is unavailable.'}, status_code=503, headers=headers)
                    # The agent enrolled from --token-file keeps using that file, which is also read at every start.
                    bootstrap = getattr(broker, 'bootstrap_credential', None)
                    own_directory = bootstrap is None or bootstrap[0] != agent_id
                    path = agent_credentials.credential_path(broker.config, agent_id) if own_directory else bootstrap[1]

                    def install(token):
                        agent_credentials.replace(path, token, own_directory=own_directory)
                    try:
                        agent = registry.reissue(agent_id, ttl_hours, install)
                    except (AgentRegistryError, OSError) as exc:
                        audit_applied('agent:reissue', agent_id, 'failed')
                        reason = (str(exc) if isinstance(exc, AgentRegistryError)
                                  else 'Could not save the new credential file. The current credential still works.')
                        return JSONResponse({'ok': False, 'reason': reason}, status_code=400, headers=headers)
                    # Requests made with the old credential can no longer succeed.
                    broker.approvals.reject_agent_requests(agent_id)
                    audit_applied('agent:reissue', agent_id, 'completed')
                    data = {'agent': agent, 'credential_path': str(path)}
                elif action == 'agent-revoke':
                    agent_id = payload.get('id')
                    if not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', agent_id):
                        raise ValueError()
                    registry = getattr(broker, 'agent_registry', None)
                    if registry is None:
                        return JSONResponse({'ok': False, 'reason': 'Agent identity management is unavailable.'}, status_code=503, headers=headers)
                    found = registry.revoke(agent_id)
                    # Its waiting requests can no longer succeed, so take them off the operator's screen.
                    broker.approvals.reject_agent_requests(agent_id)
                    tools.audit('operator', 'agent:revoke', agent_id, state.read_mode(broker.config.state_path), 'completed' if found else 'failed')
                    if not found:
                        return JSONResponse({'ok': False, 'reason': 'Identity not found.'}, status_code=404, headers=headers)
                    data = {'revoked': True}
                elif action in IMESSAGE_MUTATIONS:
                    if action == 'imessage-pair':
                        agent_id = payload.get('agent_id')
                        if not isinstance(agent_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', agent_id):
                            raise ValueError()
                    service = getattr(broker, 'imessage_service', None)
                    if service is None:
                        return JSONResponse({'ok': False, 'reason': 'iMessage is unavailable on this broker.'}, status_code=503, headers=headers)
                    if action == 'imessage-pair':
                        try:
                            data = await service.start_pairing(agent_id)
                        except ValueError:
                            return JSONResponse({'ok': False, 'reason': 'Choose an active enrolled agent to pair with iMessage.'}, status_code=400, headers=headers)
                    else:
                        data = await getattr(service, IMESSAGE_MUTATIONS[action])()
                elif action == 'mac-notifications':
                    notifier = getattr(broker, 'notifier', None)
                    if type(payload.get('enabled')) is not bool:
                        raise ValueError()
                    if notifier is None or notifier.status() is None:
                        return JSONResponse({'ok': False, 'reason': 'The Mac notification app is not installed.'}, status_code=503, headers=headers)
                    try:
                        data = await (notifier.enable() if payload['enabled'] else notifier.disable())
                    except NotifierError as exc:
                        return JSONResponse({'ok': False, 'reason': str(exc)}, status_code=409, headers=headers)
                elif action == 'mode':
                    # The app names the mode it wants, so a repeated click cannot flip it back.
                    wanted = payload.get('mode')
                    if wanted is None:
                        data = {'mode': broker.toggle_mode()}
                    elif wanted in ('auto', 'manual'):
                        data = {'mode': broker.set_mode(wanted)}
                    else:
                        raise ValueError()
                elif action == 'draft':
                    allowed = ('to', 'subject', 'body', 'cc', 'bcc')
                    if any(not isinstance(payload.get(k, ''), str) for k in allowed):
                        raise ValueError()
                    data = await asyncio.to_thread(tools.gmail.call, 'draft', **{k: payload.get(k, '') for k in allowed})
                    tools.audit('operator', 'gmail:draft', 'draft', state.read_mode(broker.config.state_path), 'completed')
                elif action == 'send':
                    if not isinstance(payload.get('draft_id'), str):
                        raise ValueError()
                    result = await tools.send_draft('operator', payload['draft_id'], trusted_operator=True)
                    return JSONResponse(result, headers=headers)
                else:
                    return JSONResponse({'ok': False, 'reason': 'Unknown operation.'}, status_code=404, headers=headers)
            else:
                return JSONResponse({'ok': False, 'reason': 'Unknown operation.'}, status_code=404, headers=headers)
            return JSONResponse({'ok': True, 'data': data}, headers=headers)
        except CredentialDecryptionError:
            return JSONResponse({'ok': False, 'code': 'credentials_locked',
                                 'reason': 'Saved credentials could not be unlocked. Restart AgentGate and enter the original master password privately. If it is correct, the credential file may be damaged.'},
                                status_code=503, headers=headers)
        except PermissionConflict as exc:
            return JSONResponse({'ok': False, 'reason': str(exc)}, status_code=409, headers=headers)
        except PolicyError:
            return JSONResponse({'ok': False, 'reason': 'The policy file is invalid. Repair it before editing permissions.'}, status_code=400, headers=headers)
        except (GmailError, GitHubError, CalendarError, ApiError) as exc:
            return JSONResponse({'ok': False, 'reason': str(exc)}, status_code=400, headers=headers)
        except GrantError as exc:
            return JSONResponse({'ok': False, 'reason': str(exc)}, status_code=400, headers=headers)
        except (ValueError, TypeError):
            return JSONResponse({'ok': False, 'reason': 'Invalid request.'}, status_code=400, headers=headers)
        except Exception as exc:
            # Exception text and tracebacks may contain credentials or mail.
            logging.getLogger(__name__).error('Operator API failed (%s).', type(exc).__name__)
            return JSONResponse({'ok': False, 'reason': 'Operation failed. Check the connection and try refreshing.'}, status_code=500, headers=headers)

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        finally:
            await gmail_connection.close()
            await calendar_connection.close()

    return Starlette(routes=[Route('/app', asset), Route('/app/{asset}', asset),
                             Route('/api/{action}', api, methods=['GET', 'POST']), Mount('/', mcp_app)],
                     lifespan=lifespan, middleware=[Middleware(HostOriginGuardMiddleware,
                         allowed_hosts=['127.0.0.1', 'localhost'], allowed_origins=[], mode='strict')])
