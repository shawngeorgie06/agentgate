# AgentGate local app

The first app runs locally in your browser. It opens on **Approvals**, with a live map of your agents, what they may use, and what is waiting for you. **Jobs** shows [work you handed off](jobs.md) and the questions it left for you. **Agents** holds identities, permissions, temporary access, connections, API keys and iMessage; **Mail** holds your inbox and drafts. Connections shows your Gmail, GitHub and Google Calendar accounts; Temporary access provides expiring per-agent grants. It also gives you a Gmail inbox, message reading, unsent draft creation and previews, approval buttons, access-mode control, and recent activity. Agents keep using the existing MCP endpoint or JSON commands. The app does not generate AI summaries yet. For questions and approvals by text, see [iMessage](imessage.md).

## Setup

Use your existing Gmail connection and credential/policy paths. Create a separate operator credential once, using a different file from the agent MCP token:

```bash
.venv/bin/python -m cli.commands mcp-token-create --path ~/.config/agentgate/operator-token
```

Start the app using the same environment variables as your broker launcher:

```bash
.venv/bin/python -m broker.main --app --token-file ~/.config/agentgate/mcp-token --operator-token-file ~/.config/agentgate/operator-token
```

Stop an existing broker before starting this one; use only one process per credential store. Enter the master password privately at startup. The launcher opens the app automatically. Keep the broker process running, but do your email work and approvals in the app. In app mode, terminal approvals are disabled; press Ctrl+C in the startup terminal to stop the broker. Closing the browser window does not stop the broker. `--no-open` prevents automatic browser opening.

Your existing agent commands continue to use `http://127.0.0.1:8765/mcp`. The app lives at `/app`. The operator launcher supplies its credential through a URL fragment, removes it from the address bar, and stores it in the tab's session storage. Do not share the launch link or operator file. A bare `/app` URL in a new browser session needs the operator launcher to unlock it.

## Using the app

- **Live map:** each marble on a podium is an agent, and each dish is a service. A track leads through an open door where the agent may act without asking, and to a closed one where it must ask you. A small marble at a closed door is a waiting request: click its label to review it, or an agent's name to manage it. A marble rolling through is an agent using access it already has, or a request you just approved. Without 3D graphics, or with many agents, the map is flat: lines for agents, and gaps in the gate for open doors.
- **Connections:** connect or disconnect Gmail, GitHub and Google Calendar. Changing an account that is connected needs a tick first, because every agent shares it; AgentGate checks this too, in case the page is out of date. Calendar uses its own Google sign-in. Enter GitHub tokens privately in the local form. Disconnect is local; provider-side authorization is revoked separately. Reconnecting can replace the account used by existing agents.
- **More than one account:** see [accounts](accounts.md).
- **Temporary access:** give one agent one kind of access for 1–1440 minutes, and end it early when finished. Saved rules resume after expiry. Sends, GitHub issues and comments, and calendar changes always require approval.
- **Permissions:** select an active agent and service; set Gmail reading/drafting/sending, GitHub reading/issue and comment creation, or Google Calendar reading and changing. Review and save in the app; see [permissions and time-window behavior](permissions.md).
- **Agents:** see what each agent may do without asking and what it asks you first, add one, copy the command for its private sign-in file, and remove its access when needed. See [identity setup and migration](agents.md).
- **Inbox and Drafts** show your main Gmail account only.
- **Inbox:** search with Gmail queries, select a message, and use “Show older emails” for more. Reading does not mark mail as read or delete anything.
- **Drafts:** create a plain-text draft with To, Cc, Bcc, subject, and body. Browse existing Gmail drafts and their previews, including older pages. Existing drafts can be edited in Gmail; this version does not edit them in the app.
- **Approvals:** agent requests appear automatically. Each waiting request is a marble at the top of the page with the time it has left. Choose any one there or on the map; you don't have to answer the oldest first. **Turn on desktop notifications** alerts you when the app is open in a background tab or window. It shows the agent and the access it wants, never the content. Those notifications stop when you close the app. With the Mac background service and its [notification app](background.md#notifications), the button says **Turn on Mac notifications** instead, and they appear even when the page is closed. “Review & request send” on a draft starts the same approval flow. Review the complete snapshot and click “Approve send” or “Reject”. Stale or expired requests cannot approve a later email. Attached files are listed by name/type; their contents are not displayed by the app, although Gmail’s raw MIME response includes attachment bytes inside the broker.
- **Activity:** what each agent asked for, whether it was allowed, and how it ended, grouped by day, without email content or credentials. **Not certain** means a change was sent but not confirmed: look in the service before trying again. Refresh to see the latest results. **Check the whole log for changes** looks through every kept record for ones that were edited, added or removed. The [audit log](../README.md#audit-log) keeps the exact names.
- **Agents follow your saved permissions / ask you every time:** the switch at the top of **Agents**. Changing it cancels agent requests that are waiting, but not a send you started yourself. Every send, GitHub issue or comment creation and calendar change requires approval in both modes. The operator's own read/draft actions are authorized by operator access, independently of agent policies.

App-initiated sends use the trusted operator role and always require approval. Agent-initiated sends follow the authenticated identity’s policies. Keep a finite approval timeout configured. If an operation fails after dispatch, check Gmail and activity before another attempt; delivery can be uncertain. The original draft remains after sending, and the broker blocks further send attempts for the same draft ID.

## Local security boundary

The agent bearer credential cannot read the operator API or approve requests. The app requires a different private operator credential, validates Host/Origin headers, uses no third-party scripts/fonts, and renders email as text rather than executing HTML. All text and HTML alternatives are included in send previews; HTML is shown as source for safe review. This is a trusted local prototype: processes running as your macOS user with unrestricted filesystem access can read private credential files. It is not an OS sandbox or a multi-user service. Do not proxy it to the internet.

## Sample-data preview

```bash
.venv/bin/python examples/app_demo.py
```

The demo uses sample messages and fake sends, runs on port 8766, and never accesses Google. It makes a new operator credential for each run and prints a link that contains it.

A canceled Gmail sign-in never installs staged credentials after disconnect. Google's loopback sign-in worker may remain alive until its callback or 180-second timeout; shutdown during sign-in can wait for that worker. A credential commit already holding the provider lock finishes before shutdown and is reported as completed.
