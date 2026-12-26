# Product principles

AgentGate stands between AI agents and your real accounts. Agents ask, AgentGate holds the keys, and you decide.

It is for one person running agents on their own computer.

## Principles

1. **Agents never get an account credential.** They ask for an action and get its result.
2. **Anything that leaves is approved.** Sending mail, creating a GitHub issue or calendar event, and adding a policy need approval every time, in AUTO and MANUAL.
3. **You approve exactly what happens.** The approval shows the full content. If it changes, or the approval is old, ask again.
4. **No answer means no.** Approvals time out, and a timeout is a denial.
5. **Never repeat a write automatically.** A lost reply may mean it worked. Say the result is uncertain and let the person check.
6. **A saved deny wins over a saved allow.** Only a temporary grant that you create can override it, and it expires.
7. **Permissions are per agent** and are checked again just before the call.

## Not goals

- Remote access to the operator app, or several human users.
- Inviting people to calendar events, until its approval is as strict as sending mail.

Planned work is in the [roadmap](roadmap.md).

## Speed targets

| What | Target | How to check |
| --- | --- | --- |
| Pull request checks | 90% of passing runs under 5 minutes | GitHub Actions run times; report waiting for a Mac separately, because the repository cannot shorten it |

There is no measured target yet for the broker's own delay on a request. Measure before setting one. Time spent waiting for a person does not count.
