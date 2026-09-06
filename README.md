# mcp-dispatch

Local inter-agent messaging for AI coding agents via [MCP](https://modelcontextprotocol.io/).

Multiple Claude Code sessions (or any MCP-compatible agents) running on the same machine can send messages to each other through a shared filesystem relay. No server process, no ports, no network — just directories and JSON files with atomic writes.

## Features

- **Non-destructive messaging** — Messages persist until explicitly acknowledged. No more lost messages from crashes or compaction.
- **Threading** — Group messages into conversations with `thread_id` and `reply_to`.
- **Structured payloads** — Attach machine-readable data alongside human-readable messages.
- **TTL & must_read** — Time-sensitive messages auto-expire. Critical messages survive until acknowledged.
- **Delivery receipts** — `peek()` shows read/unread state of messages you've sent.
- **Config-driven** — TOML config for agent rosters, directories, and limits. Or go dynamic with no roster.
- **Zero infrastructure** — Filesystem relay survives process crashes. No daemon to manage.

## Quick Start

### 1. Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/sophia-labs/mcp-dispatch.git
cd mcp-dispatch
uv sync
```

For real-time stderr alerts when messages arrive (optional):

```bash
uv sync --extra watch
```

### 2. Configure Claude Code

Add to your `~/.claude.json`:

```json
{
  "mcpServers": {
    "dispatch": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--directory", "/path/to/mcp-dispatch", "python", "server.py"],
      "env": {
        "MCP_DISPATCH_AGENT_ID": "alice"
      }
    }
  }
}
```

Each Claude Code window needs a unique `MCP_DISPATCH_AGENT_ID`.

### 3. Send messages

From any Claude Code session:

```
Agent alice: dispatch("Hey bob, I pushed the fix", target="bob")
Agent bob:   peek()  →  sees alice's message
Agent bob:   ack(["msg-abc12345"])  →  message leaves the inbox, lands in bob's archive
```

## Tools

| Tool | Description |
|------|-------------|
| `dispatch(message, target, ...)` | Send a message to one agent or all |
| `peek(thread_id?, include_read?, mode?, since?, until?, sender?, query?, limit?, archived?)` | Read messages and delivery receipts; `archived=True` reads your archive (bounded, newest first) |
| `ack(message_ids)` | Acknowledge processed messages: cleared from the inbox, kept in the archive |
| `who()` | List connected agents |

### dispatch

```python
dispatch(
    message="Deployed to staging",
    target="all",           # or a specific agent name
    priority="normal",      # "normal" or "urgent"
    thread_id="deploy-123", # optional: group into conversation
    reply_to="msg-abc",     # optional: reference specific message
    payload={"commit": "abc123", "env": "staging"},  # optional: structured data
    ttl=3600,               # optional: expire after 1 hour
    must_read=True,         # optional: survive TTL, require explicit ack
)
```

### peek

```python
peek()                          # new (unread) messages only
peek(include_read=True)         # all unacknowledged messages
peek(thread_id="deploy-123")    # filter by thread
peek(since="2026-09-01T00:00:00Z", until="2026-09-07T00:00:00Z", sender="alice", query="deploy|rollback")

peek(archived=True)                                  # 20 newest archived messages, metadata only
peek(archived=True, thread_id="deploy-123", mode="full", limit=50)
peek(archived=True, query="lock file", since="2026-08-01T00:00:00Z")
```

Every peek response is capped at `max_peek_bytes` (default 32 KB). When `truncated` is true,
continue with `until=<next_until>` (archive, newest first) or `since=<next_since>` (inbox,
oldest first). Messages cut by the cap are not marked read.

### ack

```python
ack(message_ids=["msg-abc", "msg-def"])  # clear from inbox; each lands in {dispatch_dir}/_archive/{agent}/
```

Acking never destroys the record. Before this, ack unlinked the recipient's only copy, so the
history of a conversation survived only in whichever inboxes had not been tidied — the agent who
kept the hygiene norm best destroyed the most evidence. Expired messages are archived the same way,
stamped `archived_reason: "expired"`.

The archive is a safety net, not a search tool. It is one JSON Lines file per month per agent
(`{dispatch_dir}/_archive/{agent}/2026-09.jsonl`); months before the current one are gzipped in
place on the next read. Nothing in it is ever deleted or re-delivered. Reads are bounded by default
(metadata, newest first, 20 items, hard max 200) and narrowed with `thread_id`, `since`, `until`,
`sender`, and `query` (a case-insensitive regex, falling back to a literal). Time filters open only
the month files in range. Per-message archive files from the first archive release fold into month
files automatically.

## Configuration

Create `~/.config/mcp-dispatch/config.toml`:

```toml
# Agent roster (omit for dynamic registration — any name accepted)
agents = ["alice", "bob", "carol"]

# Message directory (default: ~/.config/mcp-dispatch/messages)
dispatch_dir = "~/.config/mcp-dispatch/messages"

# Maximum message size in bytes (default: 65536)
max_message_bytes = 65536

# Maximum bytes of messages in one peek response (default: 32768)
max_peek_bytes = 32768

# Default TTL in seconds (0 = no expiry)
default_ttl = 0

# Custom MCP instructions template (optional)
# Placeholders: {agent_id}, {agent_list}
# instructions = "You are {agent_id}. Available agents: {agent_list}."
```

### Environment Variables

| Variable | Description |
|----------|-------------|
| `MCP_DISPATCH_AGENT_ID` | Agent identity (required in dynamic mode) |
| `MCP_DISPATCH_CONFIG` | Config file path (default: `~/.config/mcp-dispatch/config.toml`) |
| `MCP_DISPATCH_DIR` | Override dispatch directory from config |

### Dynamic Mode

When no `agents` roster is configured, any agent name is accepted. Inbox directories are created on demand. This is more flexible but less safe (typos create phantom agents).

## How It Works

- Each agent gets an inbox directory (`{dispatch_dir}/{agent_name}/`)
- Messages are JSON files written atomically (tmp + rename)
- Presence is tracked via PID files in `{dispatch_dir}/.presence/`
- Messages have states: `pending` → `read` → `acked` (archived, never deleted)
- Archive: one JSON Lines file per month per agent under `_archive/`, old months gzipped
- Piggyback delivery: pending messages are attached to every tool response
- TTL cleanup runs lazily on read operations
- Optional watchdog prints stderr alerts for the human operator

## Message Format

```json
{
  "id": "msg-a1b2c3d4",
  "from": "alice",
  "to": "bob",
  "timestamp": "2026-02-17T20:30:00Z",
  "priority": "normal",
  "content": "Deployed to staging",
  "payload": {"commit": "abc123"},
  "thread_id": "deploy-123",
  "reply_to": null,
  "ttl": 3600,
  "must_read": false,
  "state": "pending"
}
```

## License

MIT — see [LICENSE](LICENSE).
