# Agent permissions in the app

Open **Permissions**, or click **Permissions** on an agent. Choose the agent and Gmail, GitHub or Google Calendar. Each thing the agent could do there has its own choice: **Never**, **Ask me** or **Allow**. **Allow** works without asking in AUTO mode. If you [added an account](accounts.md) to a service, choose the account too: each one has its own permissions. This page does not edit legacy API-key access.

- **Read and search email**, and **Create and open drafts:** all three choices.
- **Send email:** **Never** or **Ask me**. Automatic sending is unavailable. Sending also needs drafts, so **Never** for drafts prevents sending.

Click **Review changes**, read the agent name and settings, then **Save permissions**. Your own operator access remains separate. Revoked or expired agents cannot have their permissions edited, and a permission save never reactivates an identity.

## Existing rules and time windows

The initial selections reflect policy evaluation at the current time. Saving creates explicit, all-time rules for the selected service for the selected agent, ahead of earlier rules. Other agents and unrelated rules are retained; earlier rules for this agent remain in the file but the saved service rules take precedence. YAML formatting/comments may be rewritten.

If matching time-window rules exist, the app lists them and leaves all new choices unselected. Choose each one, and tick **Replace these with rules that apply at all times**. The save API also requires that acknowledgement. The review dialog describes the all-time effect. This editor does not create schedules; keep scheduled access in YAML if needed instead of saving all-time replacements.

AUTO mode follows the saved choices. MANUAL mode still asks for allowed reading and drafting; **Never** stays denied. Every send, GitHub issue or comment creation and calendar change requires approval in both modes.

## Changes take effect immediately

A save reloads the running policy engine and cancels pending agent requests. Operations waiting for a provider lock or token refresh check policy revision again before dispatch. This prevents old authorization from bypassing new **Never** or **Ask me** settings. Agents can submit a fresh request afterward. Pending operator requests are not canceled by agent permission changes.

Saving also invalidates stale agent policy proposals, including proposals approved just before the new permission save. A stale permission form returns a conflict; reload and review before saving again. An operation already dispatched cannot be undone by changing a policy.

## Storage and authorization

Settings persist as marked rules in the existing `POLICIES_PATH` YAML file. Saving the same agent again replaces its previously managed rules, preventing duplicates. Candidate rules are validated before atomic replacement. The broker retains one process per provider store; this is not a distributed policy database.

Only the independent operator credential can inspect or modify permissions. Agent credentials cannot call these endpoints, and client-supplied agent names do not change authenticated identity. Successful and failed permission updates appear in Activity without credential values or email content.

## GitHub, Google Calendar and temporary grants

GitHub Read permits repository metadata, files, issues, pull requests, comments and Actions runs; Write permits creating issues and comments only after approval or denies both. Google Calendar Read permits listing calendars, events and free/busy times; Write permits adding, changing and cancelling events, inviting guests to new ones and answering invitations only after approval or denies it. Saving one service's rules preserves the other services' rules.

An explicit operator grant in Temporary access overrides one baseline permission, including **Never**, until its expiry or revocation. Sends, GitHub writes and calendar writes offer **Ask me each time** only. The private identity database stores grant history and UTC expiry; grants never rewrite policy YAML. Dispatch checks identity, policy revision, access mode, current time-window eligibility, and captured grant expiry again. Requests whose access changed must be submitted anew.
