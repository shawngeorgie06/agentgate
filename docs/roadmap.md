# Roadmap

Candidate work, most valuable first within each group. Nothing here is promised or started unless it says so.
Size is a rough guide: S is one small PR, M is one normal feature PR, L needs a design first.

## Now: finish what is already shipped

| Item | Why | Size |
|---|---|---|
| Finish checking Google Calendar against a live account | Sign-in, listing, creating, changing and cancelling events, and accepting an invitation have worked on real accounts. Free/busy, inviting guests, answering no or maybe, and the "result uncertain" path have only run against fakes | S |
| Run the macOS checks on a real Mac | The Keychain, Apple Intelligence, Messages and LaunchAgent paths need hardware that CI may not provide | S |

## Later: more capability

| Item | Why | Size |
|---|---|---|
| Hold a job's requests until morning | A job that needs an approval at night is refused after five minutes | M |
| Answer a job's question by text | Questions are in the text, but need the app to answer | S |
| Slack | The [shared connector layer](connectors.md) is ready for it. Posting a message needs approval, like Gmail send | M |

## Code health

- Add a systemd unit so Linux has a background service like macOS.

## Not planned

- **Forgetting old request IDs.** Each one stops a write from happening twice. Keeping 10,000 of them takes under 1 MB and about 20 ms per write, so an age limit would give up safety for nothing.
- **Automatic retry of sends, issues or events.** The broker cannot tell a lost reply from a failed request, and a duplicate email is worse than a manual check.
- **Remote access to the operator app.** It is built for the local machine only.
