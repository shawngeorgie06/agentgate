# Product principles

AgentGate stands between AI agents and your real accounts. Agents ask, AgentGate holds the keys, and you decide.

It is for one person running agents on their own computer.

## Principles

1. **Agents never get an account sign-in.** They ask for a Gmail, GitHub or Calendar action and get its result. API keys work the same way once they are [linked to an API](api-keys.md). A key that is not linked is still handed to an agent your rules or you allow.
2. **Sending and creating are always approved.** An agent sending mail, creating a GitHub issue or calendar event, or proposing a policy needs approval every time, in AUTO and MANUAL. Changes through a linked API ask by default; the owner can turn that off for a link, and the saved rules then decide.
3. **You approve exactly what is sent.** The approval shows the full content, except that attachments are listed by name and type only, so open those in Gmail first. A change needs a new approval. Approval does not promise success: the action can still be stopped or fail.
4. **No answer never means yes.** A request waits until someone answers. If the owner sets a time limit (`ESCALATION_TIMEOUT_SECONDS`, off by default), running out of time is a denial.
5. **Never repeat a write automatically.** A lost reply may mean it worked. Say the result is uncertain and let the person check. A request id is what catches a repeat; it is optional only on linked APIs that do not ask.
6. **A denied permission stays denied until the owner changes it.** For connected accounts and linked APIs, a deny is refused without asking. It ends when the owner changes the setting, creates a temporary grant, or approves a new policy that allows it: rules are read in order and the first match decides, and an approved policy goes first. The older `credential.request` tool asks the owner instead of refusing.
7. **Permissions are per agent.** Connected accounts and linked APIs check them again just before the call.

## Not goals

- Remote access to the operator app, or several human users.
- Inviting people to calendar events, until its approval is as strict as sending mail.

Planned work is in the [roadmap](roadmap.md).

## Speed targets

| What | Target | How to check |
| --- | --- | --- |
| Pull request checks | 90% of passing runs under 5 minutes | GitHub Actions run times; report waiting for a Mac separately, because the repository cannot shorten it |

There is no measured target yet for the broker's own delay on a request. Measure before setting one. Time spent waiting for a person does not count.
