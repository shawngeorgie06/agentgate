# iMessage assistant

AgentGate can answer questions over iMessage and ask you to approve agent requests by text. You talk to it in a Messages conversation with yourself. The assistant can check and read Gmail and GitHub, list Google Calendar events, and create reply drafts in Gmail when explicitly requested. It can also start [a job for Claude Code](jobs.md#text-a-job) in a project you chose, after you said go. It cannot send email from an assistant command, create issues or comments, add, change or cancel calendar events, read pull requests, edit existing drafts, or delete data. Sending email, creating GitHub issues or comments, and adding, changing or cancelling calendar events still require approval in AgentGate. Eligible requests can be approved by text; sending a threaded reply draft requires dashboard approval.

## Requirements

- A Mac with Messages signed in to iMessage and a conversation with yourself.
- AgentGate running in app mode (`--app`, which the [background service](background.md) uses). Pairing and the iMessage controls live in the [operator app](app.md).
- Two helpers in your configuration directory: `bin/imsg` and `bin/agentgate-model`. Each must be owned by your user, executable, and not writable by group or other users. Their parent folders, up to your home folder, must be owned by you or root and not writable by group or other users. Set `AGENTGATE_IMSG_PATH` and `AGENTGATE_MODEL_HELPER` to use other paths.
- Apple Intelligence enabled. Replies need the on-device model, which the broker re-checks at most once a minute. If it is unavailable, AgentGate shows the reason and will not enable iMessage.
- macOS permissions for AgentGate: Full Disk Access to read the Messages database, and Automation control of Messages to send replies.

## Pairing

1. In the operator app, open **iMessage**, choose an active agent, and click **Start pairing**.
2. In Messages, open a conversation with yourself and send the exact text shown, for example:

   ```text
   /agent pair AG-7KQ2MX
   ```

3. When AgentGate sees it, it replies `AgentGate paired.`

The message must match exactly: no quotes, bold, extra words, or trailing spaces. The code expires after 10 minutes. If it expires, click **Start pairing** again.

Starting pairing turns iMessage off. A completed pairing turns approvals off. Pairing a new agent replaces the old pairing. Click **Enable iMessage** when you are ready. Enabling answers only messages sent after that moment; anything sent while iMessage is off is skipped.

## Asking questions

Text yourself in plain words:

```text
do I have unread email?
what are the open issues in OWNER/REPO?
show README.md from OWNER/REPO
what's on my calendar tomorrow?
```

Anything else needs `/agent ` in front, which also works for everything above:

```text
/agent search my email for invoices from March
```

This is also where you keep notes to yourself, so without `/agent` AgentGate acts only on what is clearly meant for it:

- a plain question for unread email, GitHub or your calendar, in one of the forms [below](#what-it-can-do) and at most 300 characters long
- `draft a reply …`, and then your next texts while that draft is open
- [a job](jobs.md#text-a-job) that says what to do in one of your projects, such as `fix the search in Room Finder`, in at most 2,000 characters (a job itself can have 1,000), and `stop the job`
- `go` or `cancel` after a question about a job, and the replies to requests and questions that have a code

It leaves every other text alone, without an answer or a record. A request without `/agent` counts for an hour after you sent it, so nothing old is answered after a restart. `go` and `cancel` for a job count for 15 minutes after its question, and a reply with a code only while that request or question is still waiting.

### What it can do

The assistant plans one action for each request:

| Action | What it reads |
| --- | --- |
| Unread email | Up to 3 unread Gmail messages |
| Email search | Up to 3 Gmail messages matching a Gmail query |
| Read one email | A single Gmail message by ID |
| Draft an email reply | The newest matching email, named back to you; saves a new reply draft without sending |
| GitHub repos | Up to 20 repositories, with names and descriptions |
| GitHub issues | Up to 10 open issues in one repository |
| GitHub file | One file from a repository, optionally at a ref |
| Calendar | Up to 20 events from your main Google calendar for a day or a week |

For GitHub issues and files, name the repository as `owner/name`, for example “list open issues in octocat/hello-world” or “read the README in octocat/hello-world”. A text that is exactly a plain request like these, or “list my GitHub repos” or “any unread email?”, is recognised from your words. It does not wait for the model, which takes about a second to choose an action, or depend on its choice; the repository, the file path (a README, or a name with a dot or a slash), and an optional “on <branch>” are taken as you typed them. Anything longer, such as a text that also asks to change, send, or do something else, is left to the model and refused as before. Recognised requests go through the same permission checks as any other read. Repository and issue lists are sent as GitHub returned them (names, descriptions, issue numbers and titles) without the model rewording them; a file is still summarised by the model.

For your calendar, ask a plain question about one period: today, tomorrow, a weekday, this week or next week. Examples are “what's on my calendar today”, “do I have any meetings on Friday” and “show my schedule next week”. “What's on my calendar” lists everything; asking about meetings or appointments gives their number and leaves out focus time, working location, out of office, birthday entries and bookings Google added from Gmail, and says how many it left out. A weekday means the next one, today included. “This week” runs from today through Sunday. These questions are recognised only from your words, and the whole text must match, so anything longer gets the usual explanation of what the assistant can do. The answer lists times in the Mac's time zone and event titles. It marks those special entries, invitations you declined, have not answered or answered “maybe”, tentative events, and events without an end time. Links and invisible formatting are removed from titles, because anyone can send you an invitation. The model is not used: it never sees your events, in this answer or in later ones. It covers only your main calendar, names the days it checked, and says how many more events there are than it shows. If the lookup fails or any event cannot be read, a fixed message says so instead of showing a partial list or a free day. The paired agent needs Google Calendar read permission.

Other questions get a plain chat reply. Requests for unsupported actions get a short explanation of the available capabilities. Replies are capped at 1,200 characters. The last 6 exchanges are kept in memory and cleared 30 minutes after the last one, so follow-up questions work. At most 2,000 characters of them are sent as context.

Email reviews state how many messages were checked and give each sender a separate summary. When you ask about replying or responding, the summary also includes a reply recommendation and reason. A review covers up to three messages from the first search page, not the entire inbox. HTML-only email is converted to text locally without loading external content.

Each body is limited to 1,200 characters, with further trimming if needed to fit the shared context budget. Available excerpts are still summarized. An explicit response request in an excerpt can be reported, but the assistant never concludes that no reply is needed when the rest is unread. Missing bodies and failed summaries are reported per email. Treat reply recommendations as model judgments, not guarantees.

Specific questions use the email to answer the requested detail instead of producing a generic review. Reply-assessment labels are included when your question mentions replying, responding, or writing back.

Learned texting style applies to casual conversation. Email reviews use normal capitalization and keep names and useful details instead of copying shorthand.

Questions are answered one after another, so you can send the next one without waiting. If an answer takes more than about 4 seconds, AgentGate first texts what it is doing, such as “Checking your email…”.

A text that names a project you added in **Jobs** starts [a job](jobs.md#text-a-job), after AgentGate has repeated it back and you replied `go`.

AgentGate answers at most 30 questions and 120 approval replies per hour, counted separately. When you go over, it sends one notice and drops the rest until there is room again. `stop the job` always works while a job is going.

## Drafting email replies

Start with an explicit draft command. You can identify the original email and say what to reply in one text:

```text
Draft a reply to Taylor about the interview saying I am available Friday afternoon.
```

The selected agent needs both `gmail:read` and `gmail:draft` permission. Normal ask/deny rules and temporary grants still apply. Sent messages, existing drafts, and replies addressed back to your own account are rejected at the provider boundary.

You do not have to say everything at once. After a draft command, the assistant remembers the request and asks for whatever is missing, so a draft can be built over several texts:

```text
Draft a reply
the AWS email from yesterday
tell them I already submitted the form
```

Only a text of yours that starts with “draft a reply” (also “write” or “compose”, “response”, and a leading “please” or “can you”) opens a draft; the model can never open one. While a draft is open, your next texts continue it, with two exceptions that are answered as usual: a request the assistant recognises as another email, GitHub or calendar lookup, and a text that opens by asking about your own accounts or the assistant itself, such as “check my unread email”, “list my GitHub repos”, “how many unread emails do I have”, or “what can you do”. The draft steps aside for that text and stays open, and the answer ends by saying so. If reply wording of yours is taken as a request this way, send it again starting with “say”. Text `cancel` to stop. The open request is kept in memory only, is forgotten after 15 minutes without a text, and is dropped when the assistant is disabled, unpaired, or restarted, or when the agent is revoked.

The email is found by searching Gmail, outside Sent and Drafts, for the identifying words you typed, such as a sender, an address, or subject words. The search never uses operators written by the model. Dates you mention — `today`, `yesterday`, `nov 10`, `11/10`, `on monday`, `this week`, `last week` — become a date filter in your Mac's time zone instead of search words. A date without a year means the most recent such day.

Emails with your words in the sender or subject are preferred over ones that only mention them in the body. If one text repeats `/agent` at the start of each line, only the first counts and the rest are ignored. When several emails match, the assistant uses the newest one and tells you which email it picked (sender, subject, and day) and that there were others; cancel or start again with more detail if it is the wrong one. When nothing matches all of your words, it retries with fewer words and then without the date, and a match found that way, or by a date alone, is only used after you answer `yes`.

The reply goes to the source email's single Reply-To address, or its From address when no Reply-To is present. The model cannot choose recipients or add CC/BCC. The draft uses the source subject, Message-ID, and Gmail thread, following [Gmail’s thread requirements](https://developers.google.com/workspace/gmail/api/guides/threads). Missing or ambiguous reply headers prevent creation. No attachments are copied.

The text response confirms that a draft was saved, shows the recipient, subject, and a bounded body preview, and directs you to **AgentGate → Drafts** to review the full message. If the model asks for missing information, no draft is created and your next text supplies it. The reply is written in your voice from your own words. When it uses your wording, sentences that carry none of it, such as added thanks, closing remarks, sign-offs, or lines repeated from the source email, are left out before saving; a leading greeting is kept, and a sentence that qualifies the one before it stays with it. Only your reply wording counts, not the words that name the email. A reply you only described, such as “decline politely”, is saved as generated. Replies containing numbers absent from both your texts and the source body are rejected before saving, and the draft stays open so you can give the exact figures. Generated prose still needs your review; these checks do not prove every statement is correct. Validation and permission rejections explain that no draft was created. If creation cannot be confirmed, check Gmail Drafts before repeating the command; AgentGate never retries creation automatically.

Open the dashboard to initiate sending. The existing exact-message preview and explicit approval still apply. Reply drafts carry thread headers, so their send approval must be given in the dashboard. An assistant command such as “send it” never sends a draft.

## Approving requests by text

When an agent needs your approval, and **Approve from iMessage** is on, AgentGate texts the request to your self-chat as soon as it arrives. Turn this on in the iMessage view. Approvals are off after pairing and after unpairing, and they are announced only while iMessage is enabled.

Reply with the code:

```text
approve 3fa9c1
deny 3fa9c1
```

`/agent approve 3fa9c1` also works. AgentGate answers `Approved.` or `Denied.`. Each request is announced once and never resent. Several requests can wait at once: each has its own code, and you can answer them in any order. At most 5 unanswered requests are announced at a time; the rest follow as you answer.

Anyone sending from your Apple ID into this self-chat can approve or deny requests. Messages you send from your other devices count the same way.

An approval text looks like this:

```text
AgentGate approval: research-bot wants gmail:send.
From: Shawn Georgie <shawn@example.com>
To: alex@example.com
Subject: "Notes from Tuesday"
Body:
> Hi Alex,
> Here are my notes.
Reply "approve 3fa9c1" or "deny 3fa9c1".
```

### When a text has a code

A code is offered only when the text shows everything the request would send. Agent-written content can hide data in characters the phone does not display, in headers the text leaves out, or in layout that imitates the trusted fields. So anything AgentGate cannot show completely gets no code.

- **Read requests** (Gmail, GitHub or Google Calendar read) always get a code.
- **Email sends** get a code only when the text can show them exactly: at least one To, Cc, or Bcc address, the subject, and a plain-text body. A From line is optional. These block a code and send the request to the dashboard instead:
  - attachments, HTML bodies, or Reply-To headers
  - replies in an existing thread (`In-Reply-To` or `References` headers), or any header other than From, To, Cc, Bcc, Subject, Date, Message-ID, MIME-Version, Content-Type, and Content-Transfer-Encoding
  - repeated headers other than To, Cc, and Bcc
  - display names on any recipient
  - a From name with anything beyond ASCII letters, digits, spaces, and `.`, `'`, or `-`
  - subjects written as encoded words (`=?...?=`)
  - a charset other than UTF-8 or US-ASCII
  - a base64 or quoted-printable body that does not decode exactly one way
  - invisible, control, or right-to-left characters, two or more blank lines together (also at the end), and long bodies
- **GitHub issue creation** gets a code only when the owner and repository are plain names and the title and body can be shown as written.
- **A GitHub comment** gets a code only when the text can show all of it: the account that posts, the repository, the number and the whole comment as written.
- **Everything else** gets `AgentGate approval needed from AGENT: open the AgentGate dashboard to review it.` with no code.
- **Long requests** get `AgentGate approval needed from AGENT: too long to review by text — open the AgentGate dashboard.` with no code. The limit is 300 characters of header lines or 200 characters of body.

Body lines are always prefixed with `> `, so agent text cannot pose as the trusted lines. Double quotes in a subject or title are left out of the text.

Approvals wait for your answer. A request an agent left with its [job](jobs.md#requests-that-wait) waits for up to 24 hours and is not texted between 10 at night and 8 in the morning. For all others, with the background service, the wait is 300 seconds (`ESCALATION_TIMEOUT_SECONDS=300` in its definition), after which they are denied. If you run the broker with `--app` yourself, the wait follows your `ESCALATION_TIMEOUT_SECONDS` setting, and `0` waits indefinitely. A start without a terminal, or with the Keychain helper, requires a positive value. See [Approval modes](../README.md#approval-modes).

## Troubleshooting

- **"macOS is not letting AgentGate read Messages."** Full Disk Access is missing for the Python that runs AgentGate. See [After a Python update](#after-a-python-update).
- **Pairing does nothing.** The text must be exactly `/agent pair AG-XXXXXX` as shown in the app. Check that the code has not expired, and that you sent it in your own self-chat.
- **Approval replies are ignored.** Check that **Approve from iMessage** is on and iMessage is enabled. Put the code in plain text: `approve 3fa9c1`, with no quotes. Quoted text is not read as an approval, and a message without `/agent` that is not a valid reply gets no response.
- **"No pending approval matches that code."** The request timed out, was already approved or denied (in the dashboard or by an earlier reply), or you unpaired or re-paired after the text arrived. Check the dashboard's Approvals view.
- **Text says "open the AgentGate dashboard to review it".** This text has no code by design. Approve or deny it in the dashboard.
- **"AgentGate has answered as many texts as it may in an hour."** Your command or approval was not processed. Answer a waiting request in the dashboard.
- **"The on-device model is unavailable."** Turn on Apple Intelligence in System Settings, then refresh.
- **"The Messages database looked different."** Pair again. Changes to the Messages database disable iMessage until you pair.
- **"The paired agent was revoked."** Pair an active agent to continue.

If iMessage is on but stops working, every screen of the app shows a warning with the reason, and the iMessage view shows how to fix blocked access. AgentGate keeps retrying a lost connection, waiting up to 5 minutes between attempts. It does not retry when the on-device model or a helper was unavailable at startup, or when iMessage turned itself off. Fix the cause, then restart AgentGate, or use **Enable iMessage** (after **Disable iMessage** if it is still on). AgentGate writes one line to its error output when the reason changes; the background service keeps that in `broker.stderr.log`. Agents' requests still wait in the dashboard.

### After a Python update

macOS gives Full Disk Access to one exact Python file, not to AgentGate. A Homebrew Python update installs a new file, so the permission can be lost without a prompt.

1. In **System Settings → Privacy & Security → Full Disk Access**, click **+**, press Command-Shift-G and paste the path shown in the iMessage view. To find it yourself, run this in the project folder: `.venv/bin/python -c 'import os, sys; print(os.path.realpath(sys.executable))'`.
2. Restart AgentGate. In **AgentGate.app**, choose **Disable automatic startup…**, then **Enable automatic startup**. If you started it in Terminal, stop it there and start it again.
3. Remove entries for old Python versions that nothing else uses.

The permission covers everything that runs with that Python. To choose when this happens, hold the version with `brew pin python@3.15` (use your version). A held Python gets no security fixes, so run `brew unpin` and update it regularly.

## Controls

These are the iMessage view controls:

- **Start pairing** and **Cancel pairing**: create or cancel a pairing code.
- **Enable iMessage** and **Disable iMessage**: turn the command loop on or off. Disabling keeps the pairing.
- **Approve from iMessage**: announce pending approvals by text and accept replies.
- **Job and morning texts**: send [one text](jobs.md#one-text) when jobs finish and [in the morning](jobs.md#in-the-morning) if the night left something to tell, and accept [answers](jobs.md#questions) to the questions in it. Off after pairing and after unpairing.
- **Unpair…**, then **Unpair**: stop answering and turn approvals and job texts off. **Keep paired** cancels. Pending requests stay in the dashboard.
- **Reset style**: clears the learned texting style. It appears only after some style has been learned.

## Privacy

- Only messages in your paired self-chat are processed. The bridge subscribes to that chat only, and other messages are dropped before the command loop sees them. During pairing, AgentGate reads metadata for up to 25 chats the helper lists, and reads up to 10 messages only from one-to-one self-chats.
- Replies and approval texts are ordinary messages in your self-chat. They stay in Messages history, and if Messages in iCloud is on, they sync to your other Apple devices. Replies can quote email senders, subjects, and bodies, and approval texts show email details. Job texts show job titles and open questions, and in the morning how many things agents did. To remove them, delete the conversation in Messages.
- The iMessage code logs only a fixed reason code when iMessage stops working or recovers, never message content. The ledger stores keyed HMAC digests of message identifiers, plus timestamps and outcomes, not text. The audit log records the agent, a label such as `imessage:gmail_search`, and the decision. Approvals by text are audited as agent `operator` with policy `imessage-approval`.
- The texting style keeps counts such as message length and capitalization, never message text.
- Conversation memory is kept only in memory. Disabling or stopping iMessage clears it.
- The settings file, `imessage.json` in your configuration directory, is owner-only.
- AgentGate's own texts come back in the chat as if you had sent them. Before it sends one, it keeps a keyed digest of its letters and digits for 30 days, in `imessage-sent.sqlite3` next to your agent identities, and never acts on a text that matches. That also holds for approvals and answers. Replies also never start with `/agent` and never consist of `go` or `cancel` alone.
