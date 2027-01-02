# Product principles

AgentGate stands between AI agents and your real accounts. Agents ask, AgentGate holds the keys, and you decide.

It is for one person running agents on their own computer.

## Principles

1. **Agents never get an account sign-in.** They ask for a Gmail, GitHub or Calendar action and get its result. API keys work the same way once they are [linked to an API](api-keys.md): AgentGate removes the key from replies in its [common forms](api-keys.md#limits), but an API that repeats it in another form would expose it. A key that is not linked is still handed to an agent your rules or you allow, unless you turn on [Never give keys to agents](api-keys.md#never-give-keys-to-agents).
2. **Sending and publishing are always approved.** An agent sending mail, creating a GitHub issue or comment, adding, changing or cancelling a calendar event, inviting guests to one, answering an invitation, or proposing a policy needs approval every time, in AUTO and MANUAL. Creating a Gmail draft sends nothing, so it follows its own permission and can run without asking in AUTO. Changes through a linked API ask by default; the owner can turn that off for a link, and the saved rules then decide.
3. **What you approve cannot change afterwards.** A draft is frozen before you see it, and that copy is what goes out. For mail, the dashboard shows From, To, Cc, Bcc, Reply-To, the subject, every text version, all the message's headers and those of any message forwarded inside it, any text placed outside the message's parts, and the name and type of everything attached or embedded. It does not show what is inside an attachment, an embedded image or a forwarded message that is itself encoded, or the headers of the other individual parts. Those are still sent, so check them in Gmail first. A changed draft needs a new approval. Approval does not promise success: the action can still be stopped or fail.
4. **No answer never means yes.** A request waits for an answer, and running out of time is a denial. `ESCALATION_TIMEOUT_SECONDS` sets the limit: five minutes in the Mac background service, none by default when you start the broker yourself, and required when it runs without a terminal. A request an agent leaves with its [job](jobs.md#requests-that-wait) waits for up to 24 hours instead, then is denied too. Stopping AgentGate ends it.
5. **Never repeat a write automatically.** A lost reply may mean it worked. Say the result is uncertain and let the person check. Mail is matched by its draft id, so one draft is sent at most once. GitHub, Calendar and linked APIs use a request id, which is optional only on linked APIs that do not ask.
6. **A denied permission stays denied until its rule ends or the owner changes it.** For connected accounts and linked APIs, a deny is refused without asking. A rule with a time window denies only inside that window; outside it, later rules apply. Otherwise a deny ends when the owner changes the setting or creates a temporary grant. A policy an agent proposes goes behind every deny it overlaps, even one an earlier rule currently hides, and is refused without asking if that would leave it no effect. Only the hours both rules apply count. The older `credential.request` tool asks the owner instead, except for keys that are linked or withheld, which it always refuses.
7. **Permissions are per agent and per account.** A rule for one account of a service never covers another; only a rule for everything (`*`) does. Connected accounts and linked APIs check them again just before the call.
8. **A report is a claim until AgentGate has looked.** What an agent says about a [job](jobs.md) is shown as its word. AgentGate's own findings stand apart from it, and the agent never sees them. A job, a question or an answer gives no access and approves nothing.
9. **A texted job ends at a pull request.** AgentGate starts [Claude Code](jobs.md#text-a-job) only after the owner said go to that job, only for a project they chose, and only with their subscription and Sonnet. Claude Code works in a sandbox on a copy and gets no sign-in. AgentGate makes one new branch and one pull request. It never merges, publishes or changes an existing branch.

## Not goals

- Remote access to the operator app, or several human users.
- Running agents on a schedule, or starting any without the owner's yes to that one job.
- Changing or cancelling calendar events that involve other people, beyond your own answer, or adding guests to an event that exists.

Planned work is in the [roadmap](roadmap.md).

## Speed targets

| What | Target | How to check |
| --- | --- | --- |
| Pull request checks | 90% of passing runs under 5 minutes | GitHub Actions run times; report waiting for a Mac separately, because the repository cannot shorten it |

There is no measured target yet for the broker's own delay on a request. Measure before setting one. Time spent waiting for a person does not count.
