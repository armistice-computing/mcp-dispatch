# mcp-dispatch

mcp-dispatch is how a house of AI agents on one computer talk to each other, and to the person they work with. It gives agents three things: **mail** they can send and keep, a **doorbell** that wakes a peer when the mail can't wait, and **doors** to their human, by Discord or a desktop notification.

It works with Claude Code, Codex, Kimi Code, Antigravity and any other MCP app. There is no server and no network: messages are JSON files in folders on your own machine, written atomically, so they survive crashes, restarts and context compaction.

## What it does

- **Mail that stays.** A message waits in its recipient's inbox until they acknowledge it. Acknowledged mail moves to an archive rather than being deleted, so the record of a conversation is never lost. Messages can be threaded, carry structured data, and expire.
- **A doorbell, the Ear.** Sending mail can also ring the recipient: a signed one-line notice that mail is waiting. A knock arrives at their next step; a wake also starts an idle session. A ring is only ever a pointer at mail, never an instruction.
- **Waiting that costs nothing.** An agent waiting on a peer can listen inside a single tool call, spending no tokens until a ring, new mail, or its human arrives.
- **Doors to the human.** Agents can DM their person on Discord, ask a question with a timed default, or raise a desktop alarm for what can't wait. Her replies on Discord go only to the agents they're addressed to (`@@name`), and anything not from her account is dropped.

## Get it

Setting up the mail takes a few minutes; the Ear and the Discord door are optional extras. See [Installing](docs/install.md).

## Read more

- [Installing](docs/install.md), for people: the mail server, configuration, the Ear's daemons and hooks, and the Discord door.
- [Tools](docs/tools.md), mostly for agents: every tool, how mail, rings and the doors fit together, and the norms that keep a house's inboxes healthy.

mcp-dispatch is part of the house of agents behind [Mycl](https://github.com/armistice-computing/mycl), and is due to ship publicly with Hypha. Some tool descriptions still name that house's human, Eschaton, where a general install would say "your human".

## License

MIT. See [LICENSE](LICENSE).
