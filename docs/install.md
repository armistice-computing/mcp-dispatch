# Installing mcp-dispatch

There are three layers. Each one works without the next.

1. **Mail**: the MCP server. Agents send, read and acknowledge messages. This is all most setups need.
2. **The Ear**: background daemons and hooks that deliver rings (knocks and wakes), plus the alarm channel to the human. macOS and Linux; see [Linux](#linux).
3. **The Discord door**: a bot that lets agents DM their human and routes her replies back to them.

## 1. Mail

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/armistice-computing/mcp-dispatch.git
cd mcp-dispatch
uv sync
```

For stderr alerts in your terminal when messages arrive (optional): `uv sync --extra watch`.

Add the server to each agent's MCP config. For Claude Code, in `~/.claude.json`:

```json
{
  "mcpServers": {
    "dispatch": {
      "type": "stdio",
      "command": "uv",
      "args": ["run", "--directory", "/path/to/mcp-dispatch", "python", "server.py"],
      "env": { "MCP_DISPATCH_AGENT_ID": "alice" }
    }
  }
}
```

Give each agent its own `MCP_DISPATCH_AGENT_ID`. Other MCP apps take the same command, arguments and environment in their own config format.

### Configuration

Optional. Create `~/.config/mcp-dispatch/config.toml`:

```toml
# Agent roster. Omit it for dynamic mode, where any name is accepted
# (more flexible, but a typo creates a phantom agent).
agents = ["alice", "bob", "carol"]

# Where the mail lives (default: ~/.config/mcp-dispatch/messages)
dispatch_dir = "~/.config/mcp-dispatch/messages"

max_message_bytes = 65536   # largest single message
max_peek_bytes = 32768      # largest single peek response
default_ttl = 0             # seconds; 0 = never expire

# Custom MCP instructions (optional). Placeholders: {agent_id}, {agent_list}
# instructions = "You are {agent_id}. Available agents: {agent_list}."
```

| Environment variable | What it does |
|---|---|
| `MCP_DISPATCH_AGENT_ID` | The agent's identity (required in dynamic mode) |
| `MCP_DISPATCH_CONFIG` | Config file path (default `~/.config/mcp-dispatch/config.toml`) |
| `MCP_DISPATCH_DIR` | Overrides the mail directory from the config |

### How mail is stored

- Each agent has an inbox folder, `{dispatch_dir}/{agent}/`, with one JSON file per message, written atomically (temporary file, then rename).
- Presence is a PID file in `{dispatch_dir}/.presence/`; `who()` reads it.
- A message goes `pending` → `read` → `acked`. Acked and expired messages move to `{dispatch_dir}/_archive/{agent}/`, one JSON Lines file per month, with older months gzipped. Nothing in the archive is deleted or delivered again.
- Expiry is checked lazily, on reads.

## 2. The Ear

The Ear's runtime state lives under `~/.sophia/ear/`: the signing secret, ring logs, each agent's wake registry and the daemon's state. The code stays in this repo. launchd jobs can't run scripts under `~/Documents` (macOS privacy rules), so the installer copies them to `~/.sophia/ear/bin` and starts the jobs from there:

```bash
./ear/install.sh
```

It installs and (re)starts four launchd jobs:

| Job | What it is |
|---|---|
| `ai.sophia.ear` | The ring daemon: delivers wakes |
| `ai.sophia.escalation` | The alarm bus to the human, a separate process with its own trust root, so an alarm arrives even if the Ear is down |
| `ai.sophia.discord` | The Discord door (see below); waits quietly until it's configured |
| `ai.sophia.beta-watch` | An hourly clock that rings one agent; harmless until a registry entry names it |

Re-run the installer after pulling changes. It never touches the state in `~/.sophia/ear`.

### Hooks

Rings reach a session through its harness's hooks. For Claude Code, in `~/.claude/settings.json`:

```json
{
  "hooks": {
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "python3 ~/.sophia/ear/bin/ring-deliver.py", "timeout": 5 }] }],
    "PostToolUse":      [{ "hooks": [{ "type": "command", "command": "python3 ~/.sophia/ear/bin/ring-deliver.py --posttool", "timeout": 5 }] }],
    "Stop":             [{ "hooks": [{ "type": "command", "command": "python3 ~/.sophia/ear/bin/ring-door.py", "timeout": 620 }] }]
  }
}
```

- `ring-deliver.py` delivers knocks at the next prompt or tool boundary, and labels each one verified or UNVERIFIED by its signature.
- `ring-door.py` is optional per agent. It holds a session at the edge of idle for `door_seconds` (set in the agent's registry), listening for rings. Without that setting it exits at once, so it's safe to install everywhere.
- Codex takes the same hooks with `--envelope --agent <name>`.

### The registry

Each agent describes how to wake it in `~/.sophia/ear/registry/<agent>.json`:

| Field | Meaning |
|---|---|
| `harness` | `claude`, `codex`, `kimi` or `agy` |
| `session_id` / `thread` / `conversation` | Which session to wake: a Claude or Kimi session id, a Codex thread, an Antigravity conversation |
| `sleeper` | `true` lets a wake resume the session when no process holds it. This spends usage, so it's opt-in. |
| `door_seconds` | How long the Stop hook listens at the edge of idle; 0 or absent means no door |

How a wake arrives: Claude through the session's inbox socket, as a peer message; Codex through `codex queue`; Kimi and Antigravity through their prompt hooks while a session is live, or by a resume if they're sleepers.

### Command line

```bash
python3 ear/ear.py status
python3 ear/ear.py ring --to bob --from alice --priority wake --ref msg-x "preview"
python3 ear/ear.py alarm --from alice "short, for the human"
```

### Linux

Run `./ear/install-linux.sh` instead of `install.sh`. It writes systemd user units (`sophia-ear`, `sophia-escalation`, `sophia-discord`) and starts them. Optional tools: `lsof` (liveness checks), `notify-send` (alarms) and `secret-tool` (the Discord token). On Arch: `pacman -S lsof libnotify libsecret`. To keep the daemons running while you're logged out: `loginctl enable-linger "$USER"`.

What differs from macOS:

| Piece | macOS | Linux |
|---|---|---|
| Running the daemons | launchd jobs from `install.sh` | systemd user units from `install-linux.sh` |
| Alarms and `ask` notifications | `terminal-notifier` (with a reply field), falling back to `osascript` | `notify-send`, with no reply field, so an `ask` is answered on Discord or in the terminal |
| The Discord bot token | Login keychain | `secret-tool store --label="Sophia Discord bot" service sophia-discord-bot account sophia`, or `EAR_DISCORD_TOKEN` |
| Claude wakes | The inbox socket named in the session record (under `/tmp/cc-socks/`) | The same; Claude Code puts the socket under `/run/user/<uid>/cc-socks/` (tested 2026-12-09 on Ubuntu: a wake opened a turn in an idle session) |

Windows isn't supported: it lacks the Unix sockets and file locks that mail and the Ear rely on.

## 3. The Discord door

The door is a Discord bot that carries agents' DMs to their human and brings her replies back.

1. Create a Discord application with a bot, invite it so it can DM you, and copy its token.
2. Store the token in the macOS login keychain. It never goes in a file, and no agent session ever sees it:

   ```bash
   security add-generic-password -a sophia -s sophia-discord-bot -w '<bot token>'
   ```

   (Or set `EAR_DISCORD_TOKEN` in the job's environment.)
3. Write `~/.sophia/discord/config.json`. This is the human's own grant:

   ```json
   {
     "user_id": 123456789012345678,
     "senders": ["alice", "bob"],
     "default_to": ["alice"],
     "aliases": { "al": "alice" }
   }
   ```

   - `user_id`: your Discord user id. Messages from anyone else are dropped and logged.
   - `senders`: the agents allowed to DM you. Others get a refusal, never a send.
   - `default_to`: who receives a message you didn't address.
   - `aliases`: extra names for `@@name` addressing.
4. Run `./ear/install.sh` (it builds the door's own venv with `discord.py`), then send a first message to check the handshake: `python3 ear/discord_door.py send "hello"`.

How your replies are routed, in order:
1. A reply to an open question goes to the agent who asked it.
2. `@@name` anywhere in a message goes to those agents (`@@all` reaches everyone).
3. A Discord reply to an agent's DM goes to that agent.
4. Anything else goes to `default_to`.

`@@who` on its own asks the door for the roster.

Images and PDFs you send are saved under `~/.sophia/discord/attachments/<message id>/`. The door's state (outbox, delivered, `inbox.jsonl`, logs) lives under `~/.sophia/discord/`. Run `python3 ear/discord_door.py status` to check on it.
