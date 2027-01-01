# Design principles

The operator app is where someone decides whether an agent may act. It should be calm, plain and hard to misread. Styles live in [`broker/web/app.css`](../broker/web/app.css), and the app is plain HTML, CSS and JavaScript with no build step.

## Approvals

- Show who is asking, what will happen, where it goes and the content before the buttons.
- Put a name an agent wrote in quotes, so that it cannot pass for the app's own words.
- Never shorten the text that will be sent. Everything attached or embedded is listed by name and type, even without a name. Approvals also show Reply-To and every header, including those of a forwarded message. Bytes that are not text appear as `\xNN`, and characters that are invisible or reorder text appear as `[U+NNNN]`; text typed to look like that has its first bracket shown as `[U+005B]`. If something will be sent but cannot be shown, list that it is there.
- Approve and deny look different, and their labels say what they do.
- If a request has a time limit, show when it expires. An expired one cannot be approved.
- If a result is uncertain, say so and say what to check. Do not show it as a success or failure.

## Jobs

- Questions for the owner come first, each with the agent's suggestion and an answer box.
- An agent's words stand in a shaded box, and the title it gave a job in quotes. What AgentGate found stands outside it, and starts with Confirmed, Look at this or Not confirmed.
- A result without anything to look up says so.
- A change the agent asked for is listed in AgentGate's own words with how it ended. It is approved only in Approvals, where the card says which job it is from.

## Look

- One sky behind everything, and one sheet of paper on it for the page you are using. Dawn in light mode, night in dark mode, following the system setting.
- Inside a sheet, separate things with a thin rule and space, not with more boxes. No glass, glows or gradients on controls.
- Schibsted Grotesk for all text; a fixed-width font only for commands, paths and raw data. Ink for the main action.
- Reuse the existing sheets, rows and dialogs, and the colours at the top of `app.css`.
- Each agent has its own colour, the same on the map and beside its name. Colour is never the only sign of anything.
- Red is only for errors, refusing and destructive actions, always with words.
- Load no fonts, scripts or images from other sites. The font, the sky and the logos are files in [`broker/web`](../broker/web).

## The map

[`map.js`](../broker/web/map.js) draws the live map beside Approvals, Activity and the agent pages. Everything on it must be true:

- The gate is you. A line has a gap in the gate only where that agent may act without asking right now, and leads only to services that did not refuse the saved sign-in the last time they were asked. If the access cannot be loaded, or AgentGate cannot be reached, the map shows waiting requests and no access. In "ask every time" mode there are no gaps.
- A waiting request swells its line up against the gate. Its label opens the request, brings it into view and moves the focus there, and never answers it.
- Something moves only when something happened: you answered a request, or an agent was let through because it already had access.
- Nothing is only on the map. The request, its details and its buttons are always on the sheet, which also goes through the waiting requests one by one. On a narrow screen, while anything is waiting, the map beside Approvals shows only the agents that are waiting.
- It covers Gmail, GitHub and Google Calendar. An account the owner added is an end of its own, with its name. API keys appear only while a request for one is waiting.

## Checking

- Use sample data through [the verify skill](../.claude/skills/verify/SKILL.md).
- Check a narrow window, long content, empty lists, errors, and a request that expires while open.
- Every action works from the keyboard with a visible focus outline. When a button goes away, the focus moves to the heading of what replaced it, never to another button.
- Text over the sky has a contrast of at least 4.5 to 1 in light and dark, apart from a few stars, including services that are not connected.
