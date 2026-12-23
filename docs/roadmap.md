# Roadmap

Candidate work, most valuable first within each group. Nothing here is promised or started unless it says so.
Size is a rough guide: S is one small PR, M is one normal feature PR, L needs a design first.

## Now: finish what is already shipped

| Item | Why | Size |
|---|---|---|
| Check Google Calendar against a live account | PR #25 was tested with fakes only. Sign-in, listing, free/busy, event creation and the "result uncertain" path have not run against Google | S |
| Run the macOS checks on a real Mac | The Keychain, Apple Intelligence, Messages and LaunchAgent paths need hardware that CI may not provide | S |
| Browser tests for the operator app | Approval, mode and permission screens have API tests, but nothing in the suite clicks the page | M |
| Pin dependencies and split out the test ones | Installs are not reproducible, and `requirements.txt` puts test packages in the Docker image | S |

## Next: make daily use safer and easier

| Item | Why | Size |
|---|---|---|
| Decide any waiting request, not just the oldest | One slow decision holds up every other agent | M |
| Desktop notifications for approvals | Requests expire while the app is in a background tab. The tab title now shows a count, which helps only if it is visible | S |
| Re-issue an agent's credential | A leaked or lost agent credential currently means revoking the agent and setting up its permissions again | M |
| Change the master password | There is no supported way to rotate it. Needs a crash-safe rewrite of the vault and a Keychain update | M |
| Warn about unknown policy keys | A misspelled `time_window` is ignored, which leaves the rule wider than intended | S |
| Audit log rotation and UTC timestamps | The log grows without limit | S |
| Prune old request IDs | Each write adds an ID that is kept forever and rewritten on every write. Needs an age limit that still prevents duplicates | S |

## Later: more capability

| Item | Why | Size |
|---|---|---|
| Edit and cancel calendar events | Creation is the only write today. Each change needs its own approval text and a check that the event has not changed since | M |
| Event attendees | Useful, but it sends email to other people, so it needs an approval as strict as Gmail send | M |
| Calendar questions in iMessage | The assistant can read Gmail and GitHub but not Calendar | M |
| GitHub comments and pull request reads | The most common agent tasks after issues | M |
| More than one account per service | Personal and work accounts cannot be connected together. Touches permissions, storage and every connector | L |
| A connector interface, then Slack | Gmail, GitHub and Calendar repeat the same authorize, approve, recheck, record steps. Share them before adding a fourth | L |

## Security hardening

| Item | Why | Size |
|---|---|---|
| Call APIs on the agent's behalf instead of releasing keys | `request_credential` hands over the raw key, and AgentGate cannot take it back. A proxy limited to approved hosts would keep the key inside | L |
| Bind each vault entry to its name | Entries are encrypted but not tied to their names, so someone who can edit the file could swap two. Needs a vault migration | M |
| Tamper-evident audit log | Chaining each entry to the previous one would reveal edits and deletions | M |
| Include the agent in GitHub request IDs | Two agents that choose the same ID collide, and the second is refused | S |
| Run the Docker image as a non-root user | Limits the damage from a flaw in the broker. Existing volumes need an ownership change | S |

## Code health

- Split the `api` function in `broker/dashboard.py` into one handler per route.
- Split the larger iMessage modules by job: pairing, transport, conversation, approvals.
- Run an accessibility pass on the operator app: focus after an approval, live announcements, contrast.
- Add a systemd unit so Linux has a background service like macOS.

## Not planned

- **Automatic retry of sends, issues or events.** The broker cannot tell a lost reply from a failed request, and a duplicate email is worse than a manual check.
- **Remote access to the operator app.** It is built for the local machine only.
