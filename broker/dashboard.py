"""Local operator app. Its credential is deliberately separate from agent MCP auth."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastmcp.server.http import HostOriginGuardMiddleware
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route

from broker.accounts import AccountError
from broker.credential_store import CredentialDecryptionError
from broker.gmail_tools import GmailTools
from broker.grants import GrantError
from broker.integrations.api_proxy import ApiError
from broker.integrations.calendar import CalendarError
from broker.integrations.github import GitHubError
from broker.integrations.gmail import GmailError
from broker.operator_api import OperatorApi, Refused
from broker.permissions import PermissionConflict
from broker.policy_engine import PolicyError

ASSETS = Path(__file__).with_name('web')
ASSET_TYPES = {'.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
               '.webp': 'image/webp', '.woff2': 'font/woff2', '.txt': 'text/plain'}
MAX_BODY = 262144


def create_dashboard(mcp_app, broker, tools: GmailTools, operator_token: str, *, github=None, calendar=None):
    operator = OperatorApi(broker, tools, github=github, calendar=calendar)
    open_requests = {}  # code -> when it expires

    async def asset(request):
        name = request.path_params.get('asset', 'index.html')
        # Named here, because Python does not know every one of these types on every system.
        kind = ASSET_TYPES.get(Path(name).suffix)
        if not re.fullmatch(r'[a-z-]+(\.[a-z0-9]+)+', name) or kind is None or not (ASSETS / name).is_file():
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

    def refuse(status, reason, headers, **more):
        return JSONResponse({'ok': False, **more, 'reason': reason}, status_code=status, headers=headers)

    async def read_body(request):
        if int(request.headers.get('content-length', '0')) > MAX_BODY:
            raise Refused(413, 'Request too large.')
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY:
                raise Refused(413, 'Request too large.')
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError()
        return payload

    async def api(request):
        headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
        if (request.method, request.path_params['action']) in (('GET', 'identity'), ('POST', 'open')):
            return await open_with_proof(request, headers)
        supplied = request.headers.get('authorization', '').removeprefix('Bearer ')
        if not secrets.compare_digest(supplied.encode(), operator_token.encode()):
            return refuse(401, 'Open the app from the operator launcher.', headers)
        action = request.path_params['action']
        try:
            if request.method == 'POST':
                handlers, given = operator.post, await read_body(request)
            else:
                handlers, given = operator.get if request.method == 'GET' else {}, request.query_params
            if action not in handlers:
                raise Refused(404, 'Unknown operation.')
            data = await handlers[action](given)
            if isinstance(data, JSONResponse):
                data.headers.update(headers)
                return data
            return JSONResponse({'ok': True, 'data': data}, headers=headers)
        except Refused as exc:
            return refuse(exc.status, str(exc), headers)
        except CredentialDecryptionError:
            return refuse(503, 'Saved credentials could not be unlocked. Restart AgentGate and enter the original master password '
                          'privately. If it is correct, the credential file may be damaged.', headers, code='credentials_locked')
        except PermissionConflict as exc:
            return refuse(409, str(exc), headers)
        except PolicyError:
            return refuse(400, 'The policy file is invalid. Repair it before editing permissions.', headers)
        except (GmailError, GitHubError, CalendarError, ApiError, AccountError) as exc:
            return refuse(400, str(exc), headers)
        except GrantError as exc:
            return refuse(400, str(exc), headers)
        except (ValueError, TypeError):
            return refuse(400, 'Invalid request.', headers)
        except Exception as exc:
            # Exception text and tracebacks may contain credentials or mail.
            logging.getLogger(__name__).error('Operator API failed (%s).', type(exc).__name__)
            return refuse(500, 'Operation failed. Check the connection and try refreshing.', headers)

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with mcp_app.router.lifespan_context(mcp_app):
                yield
        finally:
            await operator.close()

    return Starlette(routes=[Route('/app', asset), Route('/app/{asset}', asset),
                             Route('/api/{action}', api, methods=['GET', 'POST']), Mount('/', mcp_app)],
                     lifespan=lifespan, middleware=[Middleware(HostOriginGuardMiddleware,
                         allowed_hosts=['127.0.0.1', 'localhost'], allowed_origins=[], mode='strict')])
