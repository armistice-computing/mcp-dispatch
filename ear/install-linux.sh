#!/usr/bin/env bash
# install-linux.sh — the Linux twin of install.sh: put the Ear's daemons where
# systemd --user can run them, and (re)start them.
#
#   sophia-ear          the ring daemon (wake adapters)
#   sophia-escalation   the human's alarm bus (own process, own trust root);
#                       notifications go through notify-send (libnotify)
#   sophia-discord      the Discord door; needs the bot token (secret-tool,
#                       service sophia-discord-bot, account sophia; or
#                       EAR_DISCORD_TOKEN) and ~/.sophia/discord/config.json.
#                       Without them it logs once a minute and waits.
#
# Optional tools: lsof (liveness checks) and notify-send. On Arch:
#   pacman -S lsof libnotify libsecret
# Re-run after pulling changes. State in ~/.sophia/ear is never touched.
# To keep the daemons running while you're logged out: loginctl enable-linger "$USER"
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${EAR_ROOT:-$HOME/.sophia/ear}"
BIN="$ROOT/bin"
DISCORD_ROOT="${DISCORD_ROOT:-$HOME/.sophia/discord}"
ESC_ROOT="$HOME/.sophia/escalation"
UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
PY="$(command -v python3)"

command -v systemctl >/dev/null || { echo "systemctl not found: this installer needs systemd" >&2; exit 1; }
command -v uv >/dev/null || { echo "uv not found: https://docs.astral.sh/uv/" >&2; exit 1; }
for tool in lsof notify-send; do
  command -v "$tool" >/dev/null || echo "note: $tool not found (optional; see the header of this script)"
done

mkdir -p "$BIN" "$UNITS" "$DISCORD_ROOT" "$ESC_ROOT"
for f in ear.py escalation.py ring-deliver.py ring-door.py ring_deliver_scope.py discord_door.py; do
  install -m 0755 "$HERE/$f" "$BIN/$f"
done

# The Discord door runs from its own venv (discord.py pinned), built once here.
if [ ! -x "$DISCORD_ROOT/venv/bin/python" ]; then
  uv venv --quiet "$DISCORD_ROOT/venv"
fi
uv pip install --quiet --python "$DISCORD_ROOT/venv/bin/python" "discord.py==2.7.1"

unit() {  # name, description, python, script, log, restart-delay
  cat > "$UNITS/$1.service" <<EOF
[Unit]
Description=$2

[Service]
ExecStart=$3 $4 daemon
Restart=always
RestartSec=$6
Environment=PATH=$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=EAR_ROOT=$ROOT
StandardOutput=append:$5
StandardError=append:$5

[Install]
WantedBy=default.target
EOF
}
unit sophia-ear        "Sophia Ear: ring daemon"                   "$PY"                         "$BIN/ear.py"          "$ROOT/daemon.log"          5
unit sophia-escalation "Sophia escalation bus: alarms to the human" "$PY"                         "$BIN/escalation.py"   "$ESC_ROOT/daemon.log"      5
unit sophia-discord    "Sophia Discord door"                        "$DISCORD_ROOT/venv/bin/python" "$BIN/discord_door.py" "$DISCORD_ROOT/daemon.log" 30

JOBS="sophia-ear sophia-escalation sophia-discord"
systemctl --user daemon-reload
for job in $JOBS; do
  systemctl --user enable --quiet "$job"
  systemctl --user restart "$job"
done
sleep 2
for job in $JOBS; do
  printf '%s: %s\n' "$job" "$(systemctl --user is-active "$job" || true)"
done
printf 'installed %s -> %s\n' "$HERE" "$BIN"
