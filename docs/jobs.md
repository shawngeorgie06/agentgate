# Jobs

Hand a piece of work to an agent, go to sleep, and get one text that says what was finished, what AgentGate could confirm and what still needs you.

There are two ways. [Text a job](#text-a-job) and AgentGate has Claude Code do it, or start an agent wherever you usually do and tell it to report here. AgentGate runs nothing on a schedule. A job gives an agent no extra access: its [permissions](permissions.md) and every approval stay as they are.

## Text a job

```text
fix the search in Room Finder
```

AgentGate repeats the job back and asks. Reply `go` or `cancel`. Nothing starts without a yes to the text just before it, sent within 15 minutes. If any other text came in between, such as a request to approve or a note to yourself, AgentGate asks you to text the job again. A yes from before the question is ignored. A `cancel` that you send after the job cancels it, also before the question has arrived or while your yes waits for its turn. That holds for every `cancel`, also one for an email draft: when it could be meant for either, nothing starts, and AgentGate says so. A job can have up to 1,000 characters, and the question shows all of it. Claude Code then does the work on this computer and AgentGate makes one pull request of it. The result comes in the [usual text](#one-text), with what AgentGate found on GitHub. `stop the job` stops everything that is going, also while an email draft waits for your words, AgentGate works on something else or the hourly limit is reached, and **Jobs** has a button for one. A stop that arrives late does not touch a job you said `go` to after sending it. No text from before a job closes that job's question when it arrives late. If that text was a job itself, AgentGate asks you to text it again.

To set it up:

1. Set up [iMessage](imessage.md).
2. Have Claude Code 2.1.354 or newer, signed in with a Claude subscription, and [gh](https://cli.github.com) signed in to GitHub. AgentGate looks for both in `~/.local/bin`, `/opt/homebrew/bin`, `/usr/local/bin` and `/usr/bin`.
3. In **Jobs**, add the projects you want to text about, as `owner/name`. A job is possible for no other. On a Mac, it is not settled yet whether a command in the sandbox could open another app, which would then run outside it. Until this page says so, do not add a project that matters to you.

A text is a job when it names one of those projects and is not a question, a lookup or part of an email draft. Without `/agent` it must also begin with what to do, such as “fix” or “add”, or with the project's name and a colon or comma before that: `Room Finder: add a dark mode`. "Room Finder", "room-finder" and "RoomFinder" are the same project. With an owner in front, as in `owner/room-finder`, the owner must be the right one too, and the question shows both. "some-room-finder" is another project.

What holds for every texted job:

- **It uses your Claude subscription and Sonnet.** No API key is passed on, so nothing is billed separately by way of one. If you are not signed in, the job says so and does not start. If your plan's limit is reached, it stops. If Claude Code reports that it used another model, the job ends and nothing is sent.
- **It works on a fresh copy of the project,** not in your own folder, for up to 90 minutes. The copy is deleted at the end, and what still runs in it is ended. A program that left the copy for another folder can go on, still inside the sandbox. Jobs run one after another, and at most 5 wait. Removing a project stops its jobs. One that was moved or renamed on GitHub must be added again under its new name. The report says if a branch may be on GitHub already.
- **Claude Code runs in its own [sandbox](https://code.claude.com/docs/en/sandboxing.md).** It is set to change only the copy, to read nothing else in your home folder and to reach only the npm and PyPI package registries. Node.js from nvm can be read too. A Swift project may also write to two temporary folders of macOS, one of which other programs share, because Swift cannot build without them. Settings, hooks and MCP servers in the project or your home folder are not used. Its makers say that this sandbox is no protection against a project that means harm, so add only projects you trust.
- **AgentGate sends the result, not Claude Code.** It makes one new branch whose name starts with `agentgate/` and one pull request, with the GitHub sign-in that gh has on this computer. It never merges, and never changes a branch that exists. Your own git settings are not used, except your name and email for the commit, so files kept with Git LFS stay as pointers.
- **Some changes are not sent:** anything in `.github` or `.circleci`, submodules, more than 300 files or about 2 MB, and anything that looks like a common key or a private key, also in the name of a file or in Claude Code's own report. A key in an unusual form is not recognised.
- **Work that was not finished is sent too,** as a pull request whose title starts with "Unfinished:", unless you stopped it or one of the rules here says that nothing is sent.

Services connected to your repository may react to a new branch, for example with a preview of a website. Your checks on GitHub run as for any branch of yours. If AgentGate or the computer stops, a job that was going ends, and the list says so. On a Mac, the computer stays awake while a job runs, but not with its lid closed.

## Hand off a job

Set the limits in your own words when you start the agent, and add this:

```text
Report this job to AgentGate. Call jobs.start with a short title and the goal.
If you need a decision from me, leave it with jobs.ask, say what you would do, and go on with the rest.
If you want to send mail, post on GitHub or change my calendar, ask with jobs.request and go on with the rest.
At the end call jobs.finish with what you did, the pull request for each result, and what you did not check.
```

| Tool | What it does |
| --- | --- |
| `jobs.start` | Starts a job with a title and a goal, and returns its `job_id` |
| `jobs.ask` | Leaves a question for you. It returns at once, so the agent can go on |
| `jobs.request` | Asks for a change that needs your approval. It [waits for you](#requests-that-wait), and the agent goes on |
| `jobs.list` | Shows the agent its own jobs, or one of them, with its report, your answers and what became of its requests, but not what AgentGate found about its pull requests |
| `jobs.finish` | Reports the job as `done` or `stuck`, with results and what was not checked |

The same is available from the [command line](../README.md#json-command-line-client):

```bash
.venv/bin/python -m cli.agent jobs start "Fix the build" --goal "One pull request, no merging"
.venv/bin/python -m cli.agent jobs ask JOB_ID "Keep the old name?" --suggestion "Yes"
.venv/bin/python -m cli.agent jobs request JOB_ID gmail.send_draft '{"draft_id": "DRAFT_ID"}'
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

You can also answer from the [summary text](#one-text). Reply with the code beside the question and your answer, up to 1,000 characters:

```text
answer 3fa9c1 Keep the old name
```

`/agent answer 3fa9c1 …` works too. AgentGate replies with the title of the job it saved the answer for. A question gets a code only if the text shows it and the agent's suggestion exactly as written. A long one, or one with a web address or line breaks, has to be answered on the Jobs page. An answer counts only if **Job and morning texts** was on when you sent it. Anyone who can send from your Apple ID into that chat can answer.

## Requests that wait

An ordinary request runs out after a few minutes, so one made at night is refused before you wake up. An agent can hand a change to its job instead, with `jobs.request`. AgentGate keeps it for you and makes the change only after you approve it in **Approvals**, where the card names the job. The agent can stop in the meantime, and the **Jobs** page shows what came of it.

- It works for sending a Gmail draft, creating a GitHub issue or comment, creating, changing or cancelling a calendar event, and answering an invitation. The agent needs the same permissions as without a job, and they are checked again just before the change is made.
- A request waits for up to 24 hours. After that it is refused. A calendar event can begin before that, and then its card says so.
- What waits is lost when AgentGate stops or the computer restarts, and the job then says so. Sleep does not end it, but the 24 hours go on.
- Switching between AUTO and MANUAL, revoking the agent, giving it a new credential or removing the job refuses what waits.
- If a reply was lost after the change went out, the page says **Uncertain** and what to check. It is not tried again.
- A draft that waits can still be sent by you, or by an agent that asks the usual way. It goes out once, so the other request then fails.
- An agent can have 10 requests waiting this way, and 30 in one job. Requests of agents that are waiting now come first.
- Between 10 at night and 8 in the morning there is no text and no Mac notification about them. They come at 8.
- If you turned on [approving by text](imessage.md), a text with a code works for these too.

## One text

With [iMessage](imessage.md) set up, turn on **Job and morning texts** in the iMessage view. It is off until you do.

- Jobs that finish around the same time come in one text. It waits for jobs that are still going, but for no more than an hour.
- Texts go out between 8 in the morning and 10 at night on this Mac's clock, so a night's work arrives at 8.
- Each text is attempted once. If sending fails, see the Jobs page.
- It holds the job titles, what AgentGate found, how many requests wait for your approval and up to 3 open questions for each job, with what the agent would do. An agent's words are in quotes, shortened, and without links: a web address in them is taken out or broken up, so `example.com` comes as `example .com`.

### In the morning

At 8 in the morning, or when the computer wakes up after that, AgentGate looks once whether there is something to tell you about the night. If so, you get one text with that and the jobs that finished:

```text
AgentGate: good morning.
2 jobs finished, 1 still going.
Waiting for your approval: 3 requests.
Ran out without your answer: 1 request.
Done by your agents: 2 emails sent, 1 calendar change.
```

Below that come the finished jobs as usual, and then up to 3 questions from other jobs, if they were asked since 8 the morning before.

- If there is nothing to tell, that day has no morning text, and jobs that finish later come in an ordinary one. Jobs that are still going and older questions are counted, but are no reason for a text.
- What agents did comes from AgentGate's own activity log since 10 the evening before, not from their reports: emails sent, GitHub issues and comments posted, calendar changes, requests nobody answered and changes that may or may not have worked. What you did in the app yourself is left out, and so is what agents read and what they did through [linked APIs](api-keys.md).
- It waits for finished jobs in the same way as any other text. If it cannot go out before noon, for example because the computer was asleep, that day has none.
- If you turn the texts on after 8, the first one comes the next morning.

Requests that need your approval still come one by one. Those made without `jobs.request` still run out as before.

## What is kept

Jobs, questions, answers, the results of requests, the days that had their morning text and your list of projects are in `jobs.sqlite3`, a private file next to your agent identities. The last 200 finished jobs are kept, and older ones that still have an open question or a request that waits. Removing one from the list deletes it, and does not stop the agent. The audit log records that a job started, asked, left a request or finished, never the text. The change itself is recorded as usual.
