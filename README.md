# AgentGate

AgentGate is a local credential broker and approval gate for AI agents. Agents connect to it over MCP and ask it to use your credentials, such as API keys, Gmail, GitHub and Google Calendar. AgentGate checks each request against your policies and per-agent permissions. Anything risky waits for you to approve it in a local web app, by text over iMessage, or in the terminal. Every decision goes into an append-only audit log.

It runs on your own machine. On macOS it can run in the background as a login service.

## What it does

- **Encrypted credential store:** Argon2id key derivation and AES-256-GCM encryption, with a per-credential salt and nonce. Gmail, GitHub and Google Calendar tokens never leave the broker.
- **Agent identities:** each agent gets its own bearer credential, which can expire, be replaced or be revoked without a restart. A caller can't claim a different identity by passing another agent name.
- **Policies and permissions:** YAML policies with time windows and auto-approval rules for API keys. Per-agent allow, ask or deny rules for Gmail, GitHub and Google Calendar, plus temporary grants of 1–1440 minutes.
- **Approvals:** sending email, creating GitHub issues and comments, adding, changing or cancelling calendar events, inviting guests, answering invitations and adding policies always need your approval. Everything else follows the current mode (AUTO or MANUAL) and the matching policy.
- **API keys without exposure:** link a key to one API address and AgentGate makes the calls. Agents never see the key.
- **Gmail:** search, read and create drafts. Sending a draft needs approval.
- **GitHub:** list repositories and issues, read files, and read pull requests with their diffs, reviews, comments and Actions runs. Creating an issue or a comment needs approval.
- **Google Calendar:** list calendars and events and check free/busy times. Adding, changing or cancelling an event, inviting guests to a new one, or answering an invitation, needs approval.
- **Operator app:** a local browser UI at `http://127.0.0.1:8765/app` for agents, connections, permissions, temporary access, inbox and drafts, approvals and recent activity.
- **iMessage assistant:** ask about your email, GitHub and calendar, draft email replies, and approve requests by texting yourself. It uses Apple's on-device model.
- **Jobs:** an agent reports on work you handed off and leaves its questions for you. AgentGate looks up the pull requests it names, and can send you one text when it is finished, and one in the morning about the night.
- **macOS background service:** a per-user LaunchAgent with the vault unlock saved in your Keychain, plus a small native `AgentGate.app` opener and optional [notifications](docs/background.md#notifications) when a request is waiting.
- **Audit log:** one JSON line per decision. It never records credential values or tokens.

## Documentation

| Guide | Covers |
| --- | --- |
| [Operator app](docs/app.md) | Setup, screens, local security boundary, sample-data preview |
| [Agent identities](docs/agents.md) | Registering, revoking, enforcement, migration |
| [Permissions](docs/permissions.md) | Per-agent Gmail, GitHub and Calendar rules, temporary grants |
| [Gmail](docs/gmail.md) | Google OAuth setup, tools, agent commands |
| [Google Calendar](docs/calendar.md) | Calendar API setup, tools, event approval, agent commands |
| [API keys](docs/api-keys.md) | Letting agents call an API without receiving its key |
| [iMessage](docs/imessage.md) | Pairing, questions, reply drafts, approvals by text, privacy |
| [Jobs](docs/jobs.md) | Handing off work, questions that wait for you, checked reports, one text |
| [Background service](docs/background.md) | macOS LaunchAgent, Keychain unlock, install and uninstall |
| [Adding a connector](docs/connectors.md) | The shared rules every service follows, and a checklist |
| [Roadmap](docs/roadmap.md) | What could come next, and what is not planned |

## Quickstart

### Install

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
source .venv/bin/activate
cp .env.example .env
```

The application doesn't load `.env` itself; export the variables in your shell or launcher (Docker Compose loads it through `env_file`). Set `AGENTGATE_MASTER_PASSWORD`, or the broker will prompt for it with `getpass` at startup.

### Store an API key

The value is read from stdin or `AGENTGATE_CRED_VALUE`, never from a command-line argument, so it doesn't show up in process listings:

```bash
echo "<your-api-key>" | python -m cli.commands cred-store anthropic-api-key
```

Run on a terminal, `cred-store` asks for the value without showing it. Commands that change the credential store check the master password first and refuse to run while a broker is using the store.

Change the master password with `python -m cli.commands password-change` while the broker is stopped. It asks for the current password, then the new one twice, and re-encrypts everything in one step. On macOS, [update the saved unlock](docs/background.md#change-the-master-password) too.

Other operator commands are `cred-list`, `cred-delete`, `policy-validate`, `status`, `gmail-connect`, `gmail-disconnect` and `mcp-token-create`.

To let agents use a key without receiving it, [link it to its API](docs/api-keys.md) in the app. You can also stop AgentGate from ever giving a key to an agent.

### Try it without real credentials

```bash
python -m examples.demo                # terminal approvals with temporary dummy credentials
.venv/bin/python examples/app_demo.py  # operator app with sample data
```

### Run the broker

AgentGate runs one broker process per credential store and holds a lock to enforce that. Pick one way to run it:

**Operator app (recommended).** This serves authenticated MCP at `http://127.0.0.1:8765/mcp` and opens the app at `/app`. Create the agent token and a separate operator token once:

```bash
python -m cli.commands mcp-token-create --path ~/.config/agentgate/mcp-token
python -m cli.commands mcp-token-create --path ~/.config/agentgate/operator-token
python -m broker.main --app \
  --token-file ~/.config/agentgate/mcp-token \
  --operator-token-file ~/.config/agentgate/operator-token
```

On first launch, the `--token-file` credential is enrolled as the `agentgate-local` identity. Register more agents in the app's **Agents** screen. Approvals happen in the app, so terminal approvals are turned off in this mode. Pass `--no-open` to stop it opening a browser, or `--port` to change the port.

**HTTP without the app.** Run `python -m broker.main --http --token-file …`. This serves the same MCP endpoint, and approvals happen in the terminal.

**STDIO.** Run `python -m broker.main`. An MCP client launches this command and owns stdin and stdout. Requests run as the `--stdio-agent` identity (default `agentgate-local`). Approvals use `/dev/tty`: answer `y` or `n` (`y` with the code shown, if the request has details or the one before it ended unanswered), enter `k` to see the next waiting request, `s` to switch between AUTO and MANUAL, or `q` to stop. Clients that detach their subprocesses, and desktop clients without a terminal, run headless. In that case the broker needs `AGENTGATE_MASTER_PASSWORD` and a positive `ESCALATION_TIMEOUT_SECONDS`, and requests that need an operator time out and are denied.

**Background on macOS.** See [docs/background.md](docs/background.md) to build `AgentGate.app` and install the login service. It runs the broker in app mode.

### Connect services

- **Gmail:** run `python -m cli.commands gmail-connect` or use **Connections** in the app. See [docs/gmail.md](docs/gmail.md).
- **GitHub:** create a fine-grained personal access token limited to the repositories agents should see. Give it Metadata and Contents read access, Issues read access to list issues and comments, Pull requests read access to read pull requests, and Actions read access to see workflow runs. Add Issues write access only if you want issues and comments created (which needs approval); it covers comments on pull requests too. Enter the token in the app's **Connections** form. It is encrypted and never returned to agents.
- **Google Calendar:** enable the Google Calendar API in the same Google Cloud project as your OAuth client, then use **Connections** in the app. Calendar has its own sign-in. See [docs/calendar.md](docs/calendar.md).
- **Another account of one of these:** choose **Add another account** under **Connections**. Each account has its own sign-in and permissions. See [docs/accounts.md](docs/accounts.md).

Disconnecting only removes the local credential. To revoke access at Google or GitHub, do that on their side too.

## Agent access

### MCP tools

| Tool | Purpose |
| --- | --- |
| `jobs.start`, `jobs.ask`, `jobs.request`, `jobs.list`, `jobs.finish` | [Report on a job](docs/jobs.md) you handed off; gives no access |
| `api.list`, `api.request` | See and use [linked API keys](docs/api-keys.md); AgentGate makes the call and keeps the key |
| `credential.request` | Receive an API key by name. Refused for linked keys |
| `policy.list`, `policy.validate` | Inspect or check policies |
| `policy.add` | Propose a policy; always needs operator approval |
| `broker.status` | Mode, policy count, request and escalation counts, uptime |
| `gmail.search`, `gmail.read`, `gmail.draft` | Search, read and create unsent drafts |
| `gmail.send_draft` | Send an existing draft; always needs approval |
| `accounts.list` | The Gmail, GitHub and Calendar accounts you may use; every tool for them takes `account` |
| `github.account`, `github.repos`, `github.repo` | Connected account and repositories |
| `github.read_file`, `github.issues` | Read a UTF-8 file of up to 1 MiB; list issues |
| `github.pulls`, `github.pull` | List pull requests; read one, with its branches, size and whether it can merge |
| `github.pull_files` | List changed files with diffs, cut at 20,000 characters per file |
| `github.pull_reviews`, `github.pull_review_comments` | List reviews; list comments on lines |
| `github.comments` | List the conversation comments on an issue or pull request |
| `github.workflow_runs` | List GitHub Actions runs for one commit; checks from other services are not included |
| `github.create_issue` | Create one issue; always needs approval of the exact repository, title and body |
| `github.create_comment` | Comment on one issue or pull request; always needs approval of the exact place and text |
| `calendar.calendars`, `calendar.events`, `calendar.freebusy` | Calendars, events in a time range, busy intervals |
| `calendar.create_event` | Create one event, with up to 20 guests; always needs approval of the exact event and guest list |
| `calendar.change_event`, `calendar.cancel_event` | Change or cancel one event that involves nobody else; always needs approval |
| `calendar.answer_invitation` | Accept, decline or tentatively accept one invitation; always needs approval |

Identity comes from the bearer credential (HTTP) or the launcher's configured identity (STDIO). An optional agent-name argument is only an assertion, and it must match.

### JSON command-line client

Agents that don't speak MCP can use `cli.agent` against the running broker:

```bash
.venv/bin/python -m cli.agent --token-file /private/path/agent.token status
.venv/bin/python -m cli.agent --token-file /private/path/agent.token search 'is:unread'
.venv/bin/python -m cli.agent --token-file /private/path/agent.token github repos
.venv/bin/python -m cli.agent --token-file /private/path/agent.token github read-file OWNER REPO README.md
```

The commands are `status`, `search`, `read`, `draft`, `send-draft`, `github {account,repos,repo,read-file,issues,create-issue,pulls,pull,pull-files,pull-reviews,pull-review-comments,comments,workflow-runs,comment}`, `api {list,request}` and `calendar {calendars,events,freebusy,create-event,change-event,cancel-event,answer}`. Creating an issue or comment, and any change to a calendar, needs a stable `--request-id`. Reuse that same ID when you check on an uncertain request: an encrypted ledger blocks a second dispatch, even across restarts. AgentGate never retries a send, a new issue or comment, or a calendar change automatically.

## iMessage assistant

After pairing in the app, text yourself in Messages:

```text
do I have unread email?
draft a reply to the AWS email
list open issues in OWNER/REPO
what's on my calendar tomorrow?
```

The assistant does one thing per request. It can check unread email, search or read an email, list repositories or issues, read a file, list calendar events, or save a new Gmail reply draft. Apple's on-device model writes most answers; calendar events and GitHub lists are sent without it. It can't send email, create issues, comments or calendar events, read pull requests, edit existing drafts or delete anything. It can also announce pending approvals and accept your reply by text. Sending a threaded reply draft still needs approval in the app.

It needs a Mac with Apple Intelligence, Full Disk Access and Automation permission for Messages, and two helpers (`bin/imsg` and `bin/agentgate-model`). See [docs/imessage.md](docs/imessage.md) for setup, rate limits and privacy.

## Policies

API-key access is decided by `policies/policies.yaml`. Policies are checked in order, and the first match wins:

```yaml
policies:
  - name: claude-code-anthropic
    agent: claude-code          # or "*"
    credential: anthropic-api-key  # or "*"
    access: read
    time_window:                # optional; omit for 24/7
      start: "09:00"
      end: "23:00"
    auto_approve: true
  - name: default-deny
    agent: "*"
    credential: "*"
    auto_approve: false
    escalate: true              # ask the operator instead of denying outright
```

A setting AgentGate doesn't recognise, such as a misspelled `time_window`, has no effect, so the rule may allow more than you meant. AgentGate warns about these in the app, at startup and in `policy-validate`, and refuses an agent's `policy.add` that contains one.

Gmail, GitHub and Google Calendar access for each agent is set in the app's **Permissions** screen. Those rules are stored by the broker and applied immediately. A temporary grant overrides one saved rule, even an explicit deny, until it expires or you revoke it. Access is checked again just before each call to Gmail, GitHub or Google Calendar, so expiry or revocation stops queued work. See [docs/permissions.md](docs/permissions.md).

## Approval modes

- **AUTO:** policies with `auto_approve: true` are granted immediately. Everything else escalates.
- **MANUAL:** every API-key request escalates, and so do Gmail, GitHub and Google Calendar reads and drafts.

Sends, new issues and comments, calendar changes, and policy changes always ask, whatever the mode. A policy an agent proposes can never override a rule that denies. Switch modes in the app, or by entering `s` in terminal mode. The mode is saved to `state/mode.json` and read fresh on every request. If that file is damaged, AgentGate behaves as MANUAL. Changing the mode cancels waiting agent requests.

`ESCALATION_TIMEOUT_SECONDS` limits how long a request waits for you. When it runs out, the request is denied and audited as `expired`. The default of `0` waits forever, which suits interactive use. Headless setups should set a positive value so pending requests don't pile up in memory. Requests left with a [job](docs/jobs.md#requests-that-wait) wait for up to 24 hours whatever this is set to. An agent can have at most 20 ordinary requests waiting at once, and 10 more left with its jobs; further ones are denied.

## Audit log

`logs/audit.log` holds one JSON object per line:

```json
{"timestamp": "2026-06-24T14:32:05Z", "agent": "claude-code", "credential_requested": "anthropic-api-key", "policy_matched": "claude-code-anthropic", "decision": "approved", "mode": "auto", "token_expiry": "2026-06-24T15:32:05Z", "number": 12, "seal": "5b0c…"}
```

`decision` is one of `approved`, `denied`, `escalated`, `expired`, `completed`, `failed` or `uncertain`. The last three record how an operation ended, such as a Gmail send, an issue, comment or event creation, a policy change, a mode change or a service being connected or disconnected. `uncertain` means that a change was sent but not confirmed, so check the service. For entries that aren't API-key requests, `credential_requested` holds the resource instead, such as `github:write` or `imessage:gmail_search`. Credential values and issued tokens are never written.

Times are in UTC. Entries written by older versions have no `Z` and are in the computer's local time.

When the log reaches 10 MB it is renamed `audit.log.1` and a new one starts. The ten most recent older files are kept, and the oldest is then deleted. Copy the files elsewhere if you need a longer history.

### Checking for changes

Each record has a number and a seal, made with a key kept in the vault. `logs/audit.log.end`, sealed too, holds the last number and where each file starts. A program that can edit the log but cannot open the vault can therefore not change, add or remove a record unnoticed. To check every kept record, choose **Check the whole log for changes** under Activity, or run this, which exits with 1 if it finds a problem:

```bash
.venv/bin/python -m cli.commands log-check
```

- **What it cannot see:** edits and removals among records from before AgentGate added seals, though it notices if there are more of them than there were. Nor can it see that an older copy of the log and its `.end` file were put back together while AgentGate was stopped. Records in files that AgentGate itself has deleted, beyond the ten it keeps, are not missed. If AgentGate crashes in the instant it is moving a full log aside, removing the oldest file before it starts again looks like its own doing.
- **What else it reports:** moving or deleting the log or its `.end` file, using an older AgentGate for a while, putting back a vault copy from before there were seals, and sometimes a power cut.
- AgentGate must be able to read the log and write in its folder. If it cannot save the `.end` file, it cannot record a request, so it refuses it. A log it may write but not read still takes records, but cannot be checked, and a crash can leave a number in it twice.
- Give each vault its own log. Two vaults cannot check each other's seals.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `AGENTGATE_MASTER_PASSWORD` | prompt | Vault password (the background service reads it from Keychain instead) |
| `CREDENTIALS_PATH` | `./data/credentials.json` | Encrypted credential store |
| `AGENTS_PATH` | next to the store | Agent identity registry |
| `POLICIES_PATH` | `./policies/policies.yaml` | Policy file |
| `STATE_PATH` | `./state/mode.json` | Approval mode |
| `LOGS_PATH` | `./logs/audit.log` | Audit log |
| `TOKEN_TTL_MINUTES` | `60` | `token_expiry` on granted API keys. This is metadata only: the raw key is returned and not revoked at expiry. Linked keys are never returned |
| `ESCALATION_TIMEOUT_SECONDS` | `0` | Approval wait before denying; `0` waits forever |
| `GMAIL_CLIENT_PATH` | `oauth-client.json` next to the store | Google OAuth client file, shared by Gmail and Google Calendar |
| `AGENTGATE_IMSG_PATH`, `AGENTGATE_MODEL_HELPER` | `bin/` in the config directory | iMessage helpers |

Invalid values stop startup with a clear error.

## Docker

```bash
docker compose build
docker compose up
```

The container does not run as root. It uses user and group 1000, which must own the four mounted folders. If `id -u` or `id -g` prints something else on your computer, set `AGENTGATE_UID` and `AGENTGATE_GID` in `.env`.

Older versions ran as root and left files that belong to root. Startup then stops with "Could not safely open the broker process lock". Stop the old container and give the files to yourself once:

```bash
sudo chown -R "$(id -u):$(id -g)" policies state logs data
```

Docker Desktop on Linux can show your own files as root's inside the container. If startup still stops with that error there, set both variables to `0`; root in that container is then your own user.

The container runs the STDIO broker with `policies`, `state`, `logs` and `data` mounted from the host. Writes are atomic, but there's no locking between instances, so run only one container per store. The operator app, iMessage and background service are local macOS features and aren't part of the image.

## Project layout

| Path | Contents |
| --- | --- |
| `broker/main.py` | Entry point, startup modes, process lock |
| `broker/mcp_server.py`, `gmail_tools.py`, `github_tools.py`, `calendar_tools.py` | MCP tools |
| `broker/credential_store.py`, `agent_registry.py`, `http_auth.py` | Vault, identities, bearer auth |
| `broker/policy_engine.py`, `permissions.py`, `grants.py`, `access.py`, `approval.py` | Access decisions and the approval queue |
| `broker/dashboard.py`, `operator_api.py`, `grants_dashboard.py`, `connections.py`, `web/` | Operator app |
| `broker/jobs.py` | Jobs, the GitHub lookups and the summary text |
| `broker/brief.py` | What the morning text says about the night |
| `broker/builder.py`, `broker/imessage_jobs.py` | Texted jobs: Claude Code in its sandbox, and the pull request |
| `broker/held.py` | Changes a job asked for, kept until the owner answers |
| `broker/imessage_*.py`, `apple_model.py` | iMessage bridge, assistant and on-device model |
| `broker/mac_install.py`, `mac_service.py`, `mac_keychain.py`, `native/` | macOS app, LaunchAgent, Keychain helper |
| `cli/commands.py`, `cli/agent.py` | Operator and agent command-line tools |
| `examples/` | Demos and smoke checks with sample data |

## Testing

```bash
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m playwright install chromium  # optional: without it, the browser tests are skipped
python -m pytest
```

The suite runs on macOS and Linux. Tests that use the native Keychain helper or the real on-device model skip themselves on machines where those aren't available.

## Dependencies

`requirements.txt` holds exact versions and hashes of everything AgentGate runs on, so every install is the same. `requirements-dev.txt` adds the test tools. Don't edit either by hand: change the matching `.in` file, then regenerate both. Add `--upgrade` to the first command to move to newer versions, and do that regularly, because pinned packages don't receive security fixes by themselves.

```bash
uv pip compile --universal --python-version 3.11 --generate-hashes --no-header requirements.in -o requirements.txt
uv pip compile --universal --python-version 3.11 --generate-hashes --no-header requirements-dev.in -o requirements-dev.txt
```
