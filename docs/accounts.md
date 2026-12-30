# More than one account

Each service has a main account. You can add up to five more to each of Gmail, GitHub and Google Calendar, for example a work mailbox beside your own.

## Add one

1. In the app, open **Agents → Connections** and choose **Add another account**.
2. Choose the service and a short name, such as `work`. Use lowercase letters, numbers and hyphens. Agents see this name.
3. The account gets a card of its own. Sign in there, as you did for the main one. For Google, choose the other account in the browser window. If your Google sign-in is still in testing, add that address as a test user first, as in the [Gmail setup](gmail.md).

AgentGate refuses a Google account that you already use under another name of the same service. GitHub tokens are not compared, because one login can need a token for each organisation.

## What agents may do with it

Nothing you allowed for your main account counts for another one. Until you choose under **Permissions**, agents ask you each time, unless you have a rule for everything (`*`) or give [temporary access](app.md#using-the-app). Permissions and Temporary access both let you choose the account.

A request names its account on the approval card, the map, in Activity and in notifications: **Gmail (work)**. In your policy file, its permissions are called `gmail.work:read`, `gmail.work:draft` and so on.

## How agents choose it

Every Gmail, GitHub and Calendar tool takes `account`, and `accounts.list` shows the ones an agent may use or ask for. Without `account`, a tool uses the main one. A name that does not exist is refused.

```bash
.venv/bin/python -m cli.agent --token-file <file> accounts
.venv/bin/python -m cli.agent --token-file <file> --account work search "in:inbox"
```

## Change one

Permissions and temporary access belong to the name, not to the person signed in. If you use **Sign in again or change the account** on a card, agents keep the same access and use it on the new sign-in. For a separate start, remove the account and add it again, or use another name.

## Remove one

**Remove** on its card deletes its saved sign-in, its permissions and its temporary access. The permission at Google, or the GitHub token, keeps working until you end it there.

## Limits

- Inbox and Drafts in the app show your main Gmail account only.
- Questions by text (iMessage) read your main accounts only.
- The offline `gmail-connect` command connects the main account.
