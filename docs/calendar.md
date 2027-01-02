# Google Calendar integration

AgentGate connects Google Calendar with Google OAuth. This page is about your main account; you can [add others](accounts.md). Calendar has its own sign-in, separate from Gmail. You can connect a different Google account for each service, and disconnecting one does not touch the other. Both use the same OAuth client file.

The scopes are `calendar.readonly` and `calendar.events`. Tokens, the connected account, and the event-attempt ledger are stored in the encrypted credential store. MCP's `credential.request` cannot export the reserved `__agentgate:` entries.

## Google setup

1. In [Google Cloud Console](https://console.cloud.google.com/), open the project that holds your Gmail OAuth client, or follow steps 1, 3 and 4 of [Gmail setup](gmail.md#google-setup) to create one.
2. Enable the **Google Calendar API** for that project. Connecting fails until it is enabled.
3. If the consent screen lists scopes, add `calendar.readonly` and `calendar.events`. While the app is in Testing, your account must be a test user.
4. Open the AgentGate app, go to **Connections**, and select **Connect** on the Google Calendar card. Finish the Google sign-in in your browser.

The app looks for the client file at `GMAIL_CLIENT_PATH`, or `oauth-client.json` next to the credential store. The browser flow listens on a random loopback port, checks OAuth state, and uses PKCE. The app shows the connected calendar account but never the tokens. Disconnecting removes only the local credential; revoke access in your Google account settings if you also want Google to forget it.

## Tools

| Tool | Resource | Purpose |
| --- | --- | --- |
| `calendar.calendars` | `calendar:read` | Calendars the account can see, up to 250 per page |
| `calendar.events` | `calendar:read` | Events between two times, recurring events expanded and sorted by start. `my_response` is your own answer to an invitation, and `event_type` tells ordinary events from focus time, birthdays and similar. Up to 100 per page, over a range of at most 366 days |
| `calendar.freebusy` | `calendar:read` | Busy intervals for up to 20 calendars over at most 62 days |
| `calendar.create_event` | `calendar:write` | Create one event, and [invite up to 20 guests](#inviting-guests) to it. Always needs approval |
| `calendar.change_event` | `calendar:write` | Change the title, time, location or description of one event. Always needs approval |
| `calendar.cancel_event` | `calendar:write` | Cancel one event. Always needs approval |
| `calendar.answer_invitation` | `calendar:write` | Answer one invitation: `accepted`, `declined` or `tentative`. Always needs approval |

Times are RFC 3339 with an offset, such as `2026-11-20T09:00:00-05:00` or `2026-11-20T14:00:00Z`. For an all-day event, give `start` and `end` as `YYYY-MM-DD`. The end date is exclusive, so a one-day event on 20 November ends on `2026-11-21`. `time_zone` is optional and takes an IANA name such as `America/New_York`. An event can last at most 31 days.

Results contain only the fields an agent needs: ID, status, title, location, link, times, organizer and attendee responses. Descriptions are cut to 2,000 characters. Conference details and other metadata are left out. The result of creating an event leaves out the organizer if that is your own account.

## Event creation

Every event needs your approval, in AUTO and MANUAL mode alike. The approval card shows the connected Google account, the exact calendar, everything in the event, and every guest. Changing the request after it is submitted has no effect. If Google Calendar is reconnected or disconnected after you approve, the event is not created.

For an event without guests, and for changed and cancelled events, AgentGate passes `sendUpdates=none`, so Google emails nobody. New events turn off the calendar's default reminders (`reminders.useDefault: false`), because those can include email notifications.

Each request needs a stable `request_id` of 16–128 letters, numbers, underscores or hyphens. AgentGate derives the Google event ID from the agent and request ID, and records a hashed attempt in the encrypted ledger just before the single request goes to Google. If the result is uncertain, for example because the connection dropped, check Google Calendar first. The ledger refuses that request ID from then on, even after a restart, and Google rejects a duplicate event ID. If the event is there, you are done. If you have confirmed it is not, submit it again with a new request ID. Do not use a new ID while the outcome is still unknown, because that could create a duplicate. Failures before the request goes out, such as an expired Google sign-in, are not recorded, so the same ID still works. One exception is access changing in the instant the attempt is being recorded. Nothing is sent, but the ID is used up, so confirm the event is missing and submit a new ID. AgentGate never retries event creation on its own.

### Inviting guests

An agent can name up to 20 guests for a new event. Google then emails each of them an invitation from your account (`sendUpdates=all`), so the approval is as strict as for sending mail: it is asked every time, the card lists every address, and exactly those are invited. Like every calendar change, it cannot be approved by text message.

- **Guests see the whole event:** title, times, location, description and the other guests. Google lets them invite others too, as with any event you create yourself. A description can contain HTML, which Google may show formatted; the card shows it as it was written.
- **A guest is a plain email address,** without a name and in unaccented letters, so that nothing on the card can pass for somebody else. An address can still be a group. AgentGate cannot tell, and then everyone in it may be invited.
- **Only from the account's main calendar.** From a shared one, the invitation would go out in someone else's name.
- **Afterwards, the event involves other people,** so an agent can neither change nor cancel it, nor add guests to an event that exists. Do that in Google Calendar.

## Changing and cancelling

AgentGate looks the event up first, and the approval card shows its title, times, location, description, attachment names, and whether it has a video call or reminders of its own. For a change, each new value stands beside the one it replaces. Only the fields the agent named are sent. An empty location or description removes it, and the reminders stay as they are, so an email reminder on a moved event comes at its new time.

- **If the event is edited while you decide**, nothing is changed. AgentGate looks at the event again just before sending and stops if it is different. It also tells Google which version you approved, so that Google can refuse any other. Google documents that check for cancelling but not for changing, so an edit in the moment between AgentGate's look and a change might not be noticed. When AgentGate or Google does notice, the agent has to ask again.
- **Events with other people are refused:** any event with a guest, or that someone else organizes. The change would reach their calendars. People you share a whole calendar with will see every change in it, and Google may notify them if they turned that on. The card says so.
- **For a repeating event**, only a single date can be changed or cancelled, and the card says so. The whole series cannot.
- The time of an event that has no end time set cannot be changed.
- Birthdays, focus time, out of office and similar entries are refused.
- Google keeps a cancelled event in the calendar's bin for about 30 days.

These tools take a `request_id` like event creation does, and use the same record: one ID is sent at most once. When Google says that nothing was changed, the reply says that too; ask again with a new ID. The reply never contains the event itself, because the agent may not be allowed to read your calendar. An agent that may write but not read can still learn from a refusal that an event exists and why it was refused, but only if it already has the event's ID.

## Answering invitations

The approval card shows the event as above, who organizes it, your answer now and the new one. It gives the number of guests when Google lists them all, and otherwise says that it does not. If the invitation went to another address of yours, it shows that too.

- **Only your own answer is sent.** AgentGate uses the form of the request that Google documents for updating one participant's response (`attendeesOmitted`), so the rest of the guest list stays as it is. A note you left with an earlier answer is kept and shown. An agent cannot write one.
- **Others see it.** Your answer goes to the organizer. Other guests may see it too, depending on the event: an organizer can hide the guest list, and Google does not pass answers on to every guest when there are more than 200. AgentGate passes `sendUpdates=externalOnly`, because an organizer who does not use Google Calendar hears of it only by email.
- **Only on the account's main calendar.** On a calendar someone shares with you, it would answer for them.
- **For a repeating event**, only a single date can be answered, and the card says so. Answer the whole series in Google Calendar.
- **Refused without asking you:** events you organize, events where you are invited only through a group, and private copies of an event, because Google passes no answer on from those.
- **An answer you have already given** still asks you. Refusing it would tell an agent that may not read your calendar what you answered.
- **If the event is edited while you decide**, the same applies as for a [change](#changing-and-cancelling): when AgentGate or Google notices, your answer stays as it was and the agent has to ask again. Another guest's answer can count as an edit.
- If Google neither confirms the new answer nor refuses it, the result is reported as uncertain, and Activity shows **Not certain**.

## Agent commands

```bash
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar calendars
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar events 2026-11-20T00:00:00-05:00 2026-11-27T00:00:00-05:00
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar freebusy 2026-11-20T09:00:00-05:00 2026-11-20T18:00:00-05:00
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar create-event 'Dentist' \
  2026-11-20T09:00:00-05:00 2026-11-20T10:00:00-05:00 --request-id dentist-2026-11-20-0900
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar create-event 'Team lunch' \
  2026-11-20T12:00:00-05:00 2026-11-20T13:00:00-05:00 --guest sam@example.com --guest kim@example.com --request-id team-lunch-2026-11-20
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar change-event EVENT_ID \
  --start 2026-11-21T09:00:00-05:00 --end 2026-11-21T10:00:00-05:00 --request-id dentist-move-to-the-21st
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar cancel-event EVENT_ID --request-id dentist-cancel-0001
.venv/bin/python -m cli.agent --token-file /private/path/agent.token calendar answer EVENT_ID accepted --request-id team-lunch-yes-0001
```

`change-event` takes `--summary`, `--start` and `--end`, `--time-zone`, `--location`, `--description-file` and `--calendar-id`. `create-event` also takes `--time-zone`, `--location`, `--description-file`, `--calendar-id` and `--guest`, which can be repeated. `events` and `freebusy` take `--calendar-id`; `freebusy` accepts it more than once.

## Permissions

In **Permissions**, choose Google Calendar to set an agent's Read access to allow, ask or deny, and its Write access to ask or deny. Temporary access can grant `calendar:read` as allow or ask, and `calendar:write` as ask only. See [permissions](permissions.md).
