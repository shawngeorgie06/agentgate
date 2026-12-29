# API keys without exposure

By default, an approved agent receives an API key itself, and AgentGate can't take it back. **Link** the key to its API and AgentGate makes the calls instead. The agent gets the response, never the key.

## Link a key

1. Store the key with `python -m cli.commands cred-store NAME` while the broker is stopped. Names AgentGate uses for its own actions, such as `gmail:send`, are refused.
2. Start the app and open **API keys**.
3. Open **Link to an API** on the key. Pick a starting point, or enter the API address and the header that carries the key.
4. Choose what agents may do, then click **Link to API**.

From then on `credential.request` refuses that key, even if a policy approves it. An agent that already received the key still has it, so create a new key at the provider before linking.

Settings:

- **API address:** an `https://` address such as `https://api.example.com/v1`. Requests can't leave it: the host is fixed, `..` is refused, and redirects aren't followed.
- **Extra headers:** fixed values the API needs, such as a version. They aren't treated as secret. Agents can't set headers.
- **Allow requests that can change data:** off by default, so agents can only use GET and HEAD.
- **Ask me before each of those requests:** on by default. You see the exact method, address, query and body. Model APIs use POST for ordinary requests, so you may want this off for those keys. Your policies then decide.

Removing a link means approved agents receive the key again, unless **Never give keys to agents** is on.

## Never give keys to agents

Turn on **Never give keys to agents** at the top of the **API keys** screen to refuse every request for a key's value, whatever your policies say. Agents can then use linked keys only. It is off by default, and agents that already received a key still have it.

## Who can use it

The [policy](../README.md) for the key's name decides, as before. Reads are allowed, asked about or denied by that policy, and MANUAL mode asks every time. AgentGate can't know what a GET does at a given API, so don't auto-approve a key if its API changes data on GET.

If you store a different key under a linked name, agents can't use it until you open **Edit link** and save. This stops a new key from going to the old address by mistake. Links saved by a version without this check also need to be opened and saved once.

Changing or removing a link, or changing **Never give keys to agents**, cancels waiting agent requests.

## Making requests

```bash
.venv/bin/python -m cli.agent --token-file FILE api list
.venv/bin/python -m cli.agent --token-file FILE api request my-key GET /items --query limit=10
.venv/bin/python -m cli.agent --token-file FILE api request my-key POST /items --body-file item.json --request-id item-2026-12-22-001
```

MCP clients use `api.list` and `api.request`.

- The result has `status`, a few headers, and `json` or `text`. `ok: true` means the API answered, so check `status` for errors such as 404.
- Bodies are JSON of up to 256 KiB. Responses can be up to 1 MiB of text. Streaming, file uploads and keys in the query string aren't supported.
- Changes that need approval, whether the link, your policy or MANUAL mode asks for it, also need a `request_id` of 16–128 letters, digits, `_` or `-`. AgentGate sends each ID once, even across restarts, and never retries by itself. If the API answered with an error, use a new ID to try again. If the outcome is unknown, check the service first.

## Limits

If an API repeats the key in its response, AgentGate removes it, including URL-encoded, JSON-escaped and Base64 forms. An API that returned the key in some other form would still expose it. Don't link a key to an address you don't trust.

Versions of AgentGate from before this feature ignore links and **Never give keys to agents**. If you go back to one, approved agents can receive the keys again.
