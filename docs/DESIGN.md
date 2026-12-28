# Design principles

The operator app is where someone decides whether an agent may act. It should be calm, plain and hard to misread. Styles live in [`broker/web/app.css`](../broker/web/app.css), and the app is plain HTML, CSS and JavaScript with no build step.

## Approvals

- Show who is asking, what will happen, where it goes and the content before the buttons.
- Never shorten the text that will be sent. Everything attached or embedded is listed by name and type, even without a name. Approvals also show Reply-To and every header, including those of a forwarded message. Bytes that are not text appear as `\xNN`, and characters that are invisible or reorder text appear as `[U+NNNN]`. If something will be sent but cannot be shown, list that it is there.
- Approve and deny look different, and their labels say what they do.
- If a request has a time limit, show when it expires. An expired one cannot be approved.
- If a result is uncertain, say so and say what to check. Do not show it as a success or failure.

## Look

- System font, soft off-white page, white panels, thin borders, and one dark green for the main action.
- Reuse the existing cards, pills, rows and dialogs.
- Red is only for errors and destructive actions, always with words.
- Load no fonts, scripts or images from other sites.

## Checking

- Use sample data through [the verify skill](../.claude/skills/verify/SKILL.md).
- Check a narrow window, long content, empty lists, errors, and a request that expires while open.
- Every action works from the keyboard with a visible focus outline. The [roadmap](roadmap.md) lists known accessibility gaps.
