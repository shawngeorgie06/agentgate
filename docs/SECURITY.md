# Threat model

AgentGate runs on one person's computer. It assumes an agent may be careless, or tricked by something it read.

## What we protect

- Account sign-ins and API keys in the vault
- The person's say over what is sent or created in their name
- Private mail, events and messages

## Who we defend against

| Threat | Defence that must stay |
| --- | --- |
| An agent acts beyond its permission | Per-agent rules, checked again just before the call |
| An agent pretends to be another | Identity comes only from its bearer token, never from what it says |
| An agent approves its own request | Agent tokens cannot use the operator API |
| Text in an email or page carries instructions | It is data. It cannot change a rule or approve anything |
| A website reaches the local broker through the browser | Host and Origin checks, and no third-party scripts. Email is shown as text |
| Someone copies the vault file | Argon2id and AES-256-GCM under the master password |
| Another account on this computer | Files are `0600` and folders `0700` |
| Two brokers write at once | One broker per store, enforced with a lock |

## Accepted risks

- **Other programs running as the same user.** They can reach what the user can.
- **An unlocked broker.** It must hold credentials in memory to use them.
- **An approved action.** Once approved, it happens. The approval screen is the control.

Known gaps are in the [roadmap](roadmap.md#security-hardening). The main one: an API key not [linked to its API](api-keys.md) is still handed to an approved agent.

## Rules

- Keep the broker local. Never put it behind a public address or proxy.
- The audit log holds no credentials or email content.
- If a check fails or cannot run, deny.
- Ask the owner before adding an action that skips approval, a new outside service, or a new way to read a stored credential.
