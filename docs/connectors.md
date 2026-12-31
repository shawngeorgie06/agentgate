# Adding a connector

Gmail, GitHub and Google Calendar share the same rules, kept in two places:

- [`broker/services.py`](../broker/services.py) lists each service and its permissions. Saved permissions, temporary grants, approval rules and iMessage read this table.
- [`broker/connector.py`](../broker/connector.py) holds the steps that must be the same everywhere: identity, approval, a last access check before each request, and never sending a write twice.

## What each layer does

| Layer | Example | Job |
|---|---|---|
| Provider | `integrations/github.py` | Holds the credential and talks to the service. Allows a fixed set of operations, checks every argument, and raises an error whose text is safe to show |
| Tools | `github_tools.py` | Subclasses `ConnectorTools` and registers MCP tools |
| Connection | `connections.py` | Google sign-in, reconnecting and disconnecting |

A provider has `call(operation, *, before_dispatch, **arguments)`. It must call `before_dispatch()` once, immediately before the network request, and let its exceptions through. It must add one to `_connection_generation` whenever the connected account changes. This cancels work approved for the old account.

## Accounts

A service has a main account and up to five more, each with a name the owner chose. [`broker/accounts.py`](../broker/accounts.py) keeps the list. Each account has its own provider, tools, permissions, sign-in and record of what was sent.

- Permission names carry the account: `gmail:read` is the main one, `gmail.work:read` the one called `work`. Tools pass the plain name, and `AccessController.named` adds the account. Don't add it anywhere else, and test names with `is_resource` and `is_write`, not against `RESOURCES`.
- A provider takes `account=''` and reads its saved names from `self.token_name` and `self.account_name`.
- Every MCP tool takes `account` and gets its tools from `account_caller`, which refuses a name that does not exist. It never falls back to the main account.
- iMessage reads only main accounts.

## Reads and writes

- **Reads** use `execute(...)`. They follow the agent's Allow, Ask or Deny setting.
- **Writes** use `write_once(...)`. It shows the operator `review`, sends exactly those `arguments`, and saves the attempt just before sending. If the outcome is unknown the attempt stays recorded, so a retry is refused instead of risking a duplicate. An agent that stops waiting before the request goes out stops the write, and its request ID can be used again; after that, the result is still recorded. If the service answers that it did nothing, raise the error with `nothing_happened` set, so the reply does not call the outcome uncertain.

Take the guard with `self.guard(...)` *before* reading anything shown in the approval, such as the account name. A change after that point then cancels the request.

Gmail send has its own version of the write steps, because it is tied to a draft rather than a request ID and needs two permissions.

## Checklist

1. Add the service to `SERVICES` in `broker/services.py`. List anything that changes data under `writes`.
2. Write the provider in `broker/integrations/`, with fixed hosts and no redirects.
3. Subclass `ConnectorTools`, register the tools, and build them in `broker/main.py` and `build_mcp`.
4. Add connect and disconnect actions in `broker/operator_api.py`.
5. Add the service to the app: its words in `words.js`, its logo and words in `map.js`, `SERVICE_TOKENS` in `operator_api.py`, plus `connections.js`.
6. Add commands to `cli/agent.py`, and a page in `docs/`.
7. Test access changing at each step, a storage failure before sending, and an unknown outcome after sending. `tests/test_connector.py` covers the shared part.
