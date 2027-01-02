# Threat model

AgentGate runs on one person's computer. It assumes an agent may be careless, or tricked by something it read.

## What we protect

- Account sign-ins and API keys in the vault
- The person's say over what is sent or created in their name
- Private mail, events and messages

## Who we defend against

| Threat | Defence that must stay |
| --- | --- |
| An agent acts beyond its permission | Per-agent rules. Connected accounts and linked APIs check them again just before the call |
| An agent uses one account's permission on another | Each added account has permission names, a sign-in and a send record of its own. A request that names an account that does not exist is refused, never sent to the main one. Signing in to a Google account that another name of the same service already uses is refused, so a denied agent cannot reach it that way. So is signing in while the address of another one is not known. GitHub tokens are not compared, because one login can need several. Removing an account deletes its rules and grants, so a later one with the same name starts without them |
| An agent asks for a key by a name that reads like an action, such as `gmail:send` | Names of actions and rule changes are reserved. No stored key is released under one, so approving an action never hands over a key |
| An agent pretends to be another | Over HTTP, identity comes from its bearer token, never from what it says. Over STDIO it is set by whoever launches the process, and revoking an agent in the app does not reach it |
| An agent approves its own request | Agent tokens cannot use the operator API |
| An agent leaves a request for later and its rights change meanwhile | Only changes that always need approval can wait. They run the ordinary tools, which check the agent's identity and permission again just before the change. Changing the mode, revoking the agent, giving it a new credential or removing the job refuses what waits. It is kept in memory, so stopping AgentGate ends it |
| Text in an email or page carries instructions | It is data. It cannot change a rule or approve anything |
| An agent reports work that it did not do, or hides a problem | Its report is shown as its word. AgentGate looks up the pull requests itself, accepts only links of the form `https://github.com/OWNER/REPO/pull/NUMBER`, and only reads. What it finds goes to the owner, never to the agent, because it uses the owner's GitHub sign-in whatever that agent may read. In texts, an agent's words are one quoted line without links, and a question can be answered by text only if it is shown as written |
| A project, a package or a page leads a [texted job](jobs.md#text-a-job) astray | Claude Code runs in its own sandbox, which is required to start: no reading in the home folder outside the copy and Node.js, no writing outside it except to temporary folders, and no network but two package registries. It is given no key and no sign-in. Git's data is out of its reach, and AgentGate runs git with settings and hooks of its own and without the owner's, so files left in the copy cannot run there. AgentGate refuses changes to what runs on GitHub, submodules, and what looks like a key. The result is a pull request from a new branch, which the owner reads |
| A website reaches the local broker through the browser | Host and Origin checks, and no third-party scripts. Email is shown as text |
| Another program takes AgentGate's port | AgentGate.app and a Mac notification open the page with a one-time proof, never the operator key, and only after the broker has proved itself. The link that a broker started in a terminal opens does hold the key |
| Someone copies the vault file | Argon2id and AES-256-GCM under the master password |
| Someone edits the vault file | Each entry is sealed with its name. One that was changed, renamed or swapped does not open, and the broker refuses to start. Removing an entry, or putting back an older copy of the file or of the same entry, is not detected. A file from before this format has no such seal until AgentGate has converted it, which it does at startup unless the file cannot be saved |
| Someone edits the audit log | Each record is numbered and sealed with a key kept in the vault. [Checking the log](../README.md#checking-for-changes) shows records that were changed, added or removed. It does not prevent the change, and an older copy of the whole log put back while AgentGate is stopped is not detected |
| Another account on this computer | Files holding secrets or private content are created `0600`, and the vault never takes on its folder's macOS access list. An audit log, vault or folder that already exists keeps its permissions. The broker refuses to start with a vault others can read, through its permissions or a macOS access list, and the terminal prints the command that fixes it. [Correct an old one by hand](background.md#build-and-install). The file recording AUTO or MANUAL is not secret and uses the system default |
| Two brokers write at once | One broker per store, enforced with a lock |

## Accepted risks

- **Other programs running as the same user.** They can reach what the user can.
- **An unlocked broker.** It must hold credentials in memory to use them.
- **An approved action.** The approval screen is the control. Nothing undoes an action after it is sent.
- **An approved policy.** An agent can propose a rule. If you approve it, it goes ahead of your existing rules, except a deny it overlaps in both scope and hours: a proposed rule can never override a deny. It can still replace a rule that asks. Read the agent, credential and effect before approving.
- **Texted jobs.** Claude Code's makers do not call its sandbox a security boundary. A project that means harm may get around it and then reach what the user can, so the owner chooses the projects. Whether a command in it could open another app on a Mac, outside the sandbox, is [not settled yet](jobs.md#text-a-job). Anyone who can send from their Apple ID into the paired self-chat can start a job for one of them. Branches and pull requests are made with the sign-in gh has on this computer, which AgentGate uses for nothing else.
- **Approving by text.** If the owner turns it on, anyone who can send from their Apple ID into the paired self-chat can approve. The texts also sync to their other Apple devices. A request the text cannot show in full must be decided in the [dashboard](imessage.md#when-a-text-has-a-code).

The main known gap: by default, an API key not [linked to its API](api-keys.md) is handed to an agent that a rule or the owner allows. Linking a key, or turning on [Never give keys to agents](api-keys.md#never-give-keys-to-agents), stops that from then on, but a key an agent has already seen must also be replaced at its provider.

## Rules

- Keep the broker local. Never put it behind a public address or proxy.
- The audit log holds no credentials or email content.
- If a check fails or cannot run, deny or ask the owner. Never allow.
- Ask the owner before adding an action that skips approval, a new outside service, or a new way to read a stored credential.
