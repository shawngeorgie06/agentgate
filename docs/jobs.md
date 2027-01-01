# Jobs

Hand a piece of work to an agent, go to sleep, and get one text that says what was finished, what AgentGate could confirm and what still needs you.

AgentGate does not start agents or run anything on a schedule. Start the agent wherever you usually do and tell it to report here. A job gives it no extra access: its [permissions](permissions.md) and every approval stay as they are.

## Hand off a job

Set the limits in your own words when you start the agent, and add this:

```text
Report this job to AgentGate. Call jobs.start with a short title and the goal.
If you need a decision from me, leave it with jobs.ask, say what you would do, and go on with the rest.
At the end call jobs.finish with what you did, the pull request for each result, and what you did not check.
```

| Tool | What it does |
| --- | --- |
| `jobs.start` | Starts a job with a title and a goal, and returns its `job_id` |
| `jobs.ask` | Leaves a question for you. It returns at once, so the agent can go on |
| `jobs.list` | Shows the agent its own jobs, or one of them, with your answers |
| `jobs.finish` | Reports the job as `done` or `stuck`, with results and what was not checked |

The same is available from the [command line](../README.md#json-command-line-client):

```bash
.venv/bin/python -m cli.agent jobs start "Fix the build" --goal "One pull request, no merging"
.venv/bin/python -m cli.agent jobs ask JOB_ID "Keep the old name?" --suggestion "Yes"
.venv/bin/python -m cli.agent jobs finish JOB_ID done --result "The build works" --pull-request https://github.com/OWNER/REPO/pull/7
```

## What AgentGate checks

An agent's report is its own word, and the **Jobs** page shows it as that. When a result names a pull request on github.com, AgentGate looks it up with the GitHub sign-in of your main account:

- **Confirmed:** it is open or merged, and the newest run of every GitHub Actions check passed.
- **Look at this:** it does not exist for your sign-in, was closed without being merged, conflicts, or a check did not pass.
- **Not confirmed:** the checks are still running, there are none or more than it reads (300 runs), the ones that passed are or may be for another branch or pull request with the same commit, GitHub has not said whether it can be merged, or GitHub could not be reached.

It looks again every minute while an answer is missing (for a pull request without any checks, only in the first 5 minutes), and every 10 minutes after that, until the pull request is merged with its checks passed or 6 hours after the job finished. If AgentGate was not running in those 6 hours, it looks once when it is back. This says nothing about whether the change is good, or whether the pull request is about this job. Checks from services other than GitHub Actions are not read. Once a pull request is merged, or if it comes from a fork, GitHub no longer says which one a check was for, so AgentGate goes by the branch and commit. The agent never sees what AgentGate found.

## Questions

Questions wait on the **Jobs** page for as long as you like. Your answer is saved for the agent, but it does not wake the agent: one that has already stopped needs to be started again. An answer is only text. It never approves a request or changes a permission.

## One text

With [iMessage](imessage.md) set up, turn on **Text me when jobs finish** in the iMessage view. It is off until you do.

- Jobs that finish around the same time come in one text. It waits for jobs that are still going, but for no more than an hour.
- Texts go out between 8 in the morning and 10 at night on this Mac's clock, so a night's work arrives at 8.
- Each text is attempted once. If sending fails, see the Jobs page.
- It holds the job titles, what AgentGate found and up to 3 open questions for each job. An agent's words are in quotes, shortened, and without links: a web address in them is taken out or broken up, so `example.com` comes as `example .com`.

Requests that need your approval still come one by one, and still run out as before.

## What is kept

Jobs, questions and answers are in `jobs.sqlite3`, a private file next to your agent identities. The last 200 finished jobs are kept, and older ones that still have an open question. Removing one from the list deletes it, and does not stop the agent. The audit log records that a job started, asked or finished, never the text.
