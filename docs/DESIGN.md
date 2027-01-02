# Design principles

The operator app is where someone decides whether an agent may act. It should be calm, plain and hard to misread. Styles live in [`broker/web/app.css`](../broker/web/app.css), and the app is plain HTML, CSS and JavaScript with no build step.

## Approvals

- Show who is asking, what will happen, where it goes and the content before the buttons. The buttons come after all of it, never on top of it.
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
- The projects that may be texted about stand below the jobs. The list is open while it is empty, and folded away once it has a project.

## Look

- The 3D gate stands behind everything, and the page you are using is one sheet over it. Sky and white porcelain in light mode, night and lit doors in dark mode, following the system setting. Mail needs the room, so there the sheet covers the gate.
- Inside a sheet, separate things with space or a thin rule, not with more boxes. Shading is for an agent's words, notices and controls. No glass or glows on controls.
- Gabarito for headings and names, Figtree for the rest, and a fixed-width font only for commands, paths and raw data. The main action is ink by day and amber by night.
- Reuse the existing sheets, rows and dialogs, and the colours at the top of `app.css`.
- Each agent is a marble with its own colour, the same on the map, above the request and beside its name. Names are written in ink. Colour is never the only sign of anything.
- Red words are only for errors, refusing and destructive actions.
- Load no fonts, scripts or images from other sites. The fonts, the logos and [three.js](https://threejs.org) 0.180.0, unchanged from its npm package, are files in [`broker/web`](../broker/web).

## The map

[`map.js`](../broker/web/map.js) decides what the live map shows and writes its labels. [`world.js`](../broker/web/world.js) draws it in 3D. The map is flat in a browser without a graphics chip for 3D, and when there are more than 14 doors (6 on a phone), more than 7 agents or services on it (idle agents beyond the first 6 stay behind a button), or more than 4 requests from one agent. Both must be true to this:

- The gate is you. A door stands open, or the flat gate has a gap, only where that agent may act without asking right now. Flat lines lead only to services that did not refuse the saved sign-in the last time they were asked. If the access cannot be loaded, or AgentGate cannot be reached, the map shows waiting requests and no access. In "ask every time" mode nothing is open. A closed door opens only for the moment in which a request you approved rolls through.
- A waiting request is a marble in front of a closed door, or a line swollen against the flat gate. An agent has at most two doors: an open one for what it may do, and a closed one for what it must ask. Behind the wall is one open tray with a chute to every service, so the doors do not say where they lead: the agent's label does, and it shows when you point at the name. A request's label opens it, brings it into view and moves the focus there, and never answers it. In 3D only the chosen label is written out. The others show the time left, and all are read aloud in full.
- You can look around in 3D: drag to turn the gate, scroll or pinch to zoom in on a part, and drag with the right button, Shift or two fingers to move it. With the focus on a label, the arrow keys turn it and + and - zoom. **Reset view**, or a double click, puts it back. It changes only where you look from: the labels stay upright and keep working. On a small screen, dragging up or down and scrolling still move the page.
- A marble rolls freely in the dish of its service until it comes to rest. A dish holds the last seven.
- Something moves only when something happened: a request came, you answered one, an agent was let through because it already had access, or the page beside the map changed size. Every page beside the gate has the same width, so the gate stays where it is from one to the next. Where it must change size, it glides and the sheet grows along with it. The marble of the open request hops now and then while it waits. With reduced motion everything is simply in its place. When nothing moves, nothing is drawn.
- A marble in a dish is something that went through the gate since the page was opened. It does not say how it ended; Activity does.
- Access that changed is shown at once, even in the middle of a movement.
- Nothing is only on the map. The request, its details and its buttons are always on the sheet, with one marble for each waiting request above them. On a narrow screen, while anything is waiting, the map shows only the agents that are waiting.
- It covers Gmail, GitHub and Google Calendar. An account the owner added is an end of its own, with its name. API keys appear only while a request for one is waiting.

## Checking

- Use sample data through [the verify skill](../.claude/skills/verify/SKILL.md).
- Check the 3D map and the flat one.
- Check a narrow window, long content, empty lists, errors, and a request that expires while open.
- Every action works from the keyboard with a visible focus outline. When a button goes away, the focus moves to the heading of what replaced it, never to another button.
- Text over the gate's ground has a contrast of at least 4.5 to 1 in light and dark, including services that are not connected.
