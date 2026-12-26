"""MCP tools that use a stored API key for an agent without handing it over."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

from broker.connector import REQUEST_ID_RULE, ConnectorTools, agent_resolver, missing_identity, valid_request_id
from broker.integrations.api_proxy import READ_METHODS, ApiError, ApiProxy, validate_request

if TYPE_CHECKING:
    from broker.mcp_server import Broker


class ApiTools(ConnectorTools):
    service = 'api'
    label = 'the service'
    error = ApiError

    def __init__(self, broker: Broker, proxy: ApiProxy | None = None):
        super().__init__(broker, proxy or ApiProxy(broker.store, broker.api_links))

    def list_links(self, agent: str) -> list[dict]:
        return [{'credential': name, 'base_url': link.base_url,
                 'methods': list(READ_METHODS) + (['POST', 'PUT', 'PATCH', 'DELETE'] if link.allow_writes else []),
                 'changes_need_approval': link.allow_writes and link.ask_writes}
                for name, link in self.broker.api_links.all().items() if not self.access.hard_denied(agent, name)]

    async def request(self, agent: str, *, credential: str, method: str, path: str, query: dict | None = None,
                      body: Any = None, request_id: str = '', identity_guard=None) -> dict:
        # Access follows the policy for the key's own name, as it did when keys were handed over.
        # Captured first, so a link that changes from here on cancels the request.
        guard = self.guard(agent, credential, identity_guard)
        link = self.broker.api_links.get(credential)
        try:
            request = validate_request(link, method, path, query, body)
        except ApiError as exc:
            return {'ok': False, 'reason': str(exc)}
        review = {'credential': credential, **request, 'query': [{name: value} for name, value in request['query']]}
        if request['method'] in READ_METHODS:
            return await self.execute(agent, credential, 'request', identity_guard=guard,
                                      details=json.dumps(review, ensure_ascii=True, indent=2, sort_keys=True),
                                      credential=credential, **request)
        # Anything the operator approves is sent at most once, including when MANUAL mode or a policy asks.
        asks = link.ask_writes or self.access.will_ask(agent, credential)
        if (asks or request_id) and not valid_request_id(request_id):
            return {'ok': False, 'reason': REQUEST_ID_RULE}
        return await self.write_once(
            agent, credential, 'request', noun='API',
            attempt_key=self.attempt_key(agent, credential, request_id) if request_id else None,
            review=review, arguments={'credential': credential, **request}, guard=guard,
            denied='API request denied or approval timed out.', failed='The API request failed.',
            require_approval=link.ask_writes)


def register_api_tools(mcp: FastMCP, broker: Broker, *, tools: ApiTools | None = None, identity_resolver=None,
                       trusted_agent: str | None = None) -> ApiTools:
    tools = tools or ApiTools(broker)
    resolve_agent = agent_resolver('API', identity_resolver, trusted_agent)

    @mcp.tool(name='api.list')
    def api_list(agent: str | None = None) -> dict:
        """List the API keys you can use through api.request, with each address and allowed methods."""
        resolved = resolve_agent(agent)[0]
        if resolved is None:
            return missing_identity()
        return {'ok': True, 'data': tools.list_links(resolved)}

    @mcp.tool(name='api.request')
    async def api_request(credential: str, path: str, method: str = 'GET', query: dict | None = None,
                          body: Any = None, request_id: str = '', agent: str | None = None) -> dict:
        """Call an API using a stored key, which is added for you and never returned. path is added to the key's
        base_url from api.list. body is JSON. Methods that change data may wait for operator approval and need a
        request_id; reuse it to check an uncertain request, and use a new one for a new request."""
        resolved, guard = resolve_agent(agent)
        if resolved is None:
            return missing_identity()
        return await tools.request(resolved, credential=credential, method=method, path=path, query=query,
                                   body=body, request_id=request_id, identity_guard=guard)

    return tools
