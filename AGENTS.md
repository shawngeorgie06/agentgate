# AgentGate

A local broker that lets AI agents use your accounts without seeing the sign-ins, and asks you before they send mail, create a GitHub issue or comment, add, change or cancel a calendar event, invite guests to one, or answer an invitation. Gmail drafts and API keys have [their own rules](docs/PRODUCT.md#principles).

Read before changing:

- what agents can do, or when approval is needed: [docs/PRODUCT.md](docs/PRODUCT.md)
- the operator app: [docs/DESIGN.md](docs/DESIGN.md)
- the vault, identity, permissions, approvals, logging or network: [docs/SECURITY.md](docs/SECURITY.md)
- a new service: [docs/connectors.md](docs/connectors.md)

These say what must stay true. If one disagrees with the code, find out which is wrong and fix it in the same change.

To test a change, follow [the verify skill](.claude/skills/verify/SKILL.md). A live broker may be running on port 8765 with real accounts. Do not stop it, call it, or touch `~/.config/agentgate`.
