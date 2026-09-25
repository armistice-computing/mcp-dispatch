#!/usr/bin/env bash
# install.sh — put the Ear's daemons where launchd can run them.
#
# macOS launchd agents run without the privacy grants a terminal has, so a
# script under ~/Documents fails with "Operation not permitted" (measured
# 2026-09-18). The repo is the source; this copies the runtime scripts to
# ~/.sophia/ear/bin, writes plists that point there, and (re)starts both jobs:
#   ai.sophia.ear          the ring daemon (wake adapters)
#   ai.sophia.escalation   Eschaton's bus (own process, own trust root)
#   ai.sophia.discord      the Discord door (her second channel; needs the bot
#                          token in the login keychain and ~/.sophia/discord/config.json;
#                          without them it logs once a minute and waits)
#   ai.sophia.beta-watch   the secretary's clock: rings beta (wake; the watch voice folded back in 2026-09-25) on the
#                          hour 09:00–21:00 and at 21:30; the Ear resumes the sleeper
# Re-run after pulling changes. State in ~/.sophia/ear is never touched.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${EAR_ROOT:-$HOME/.sophia/ear}"
BIN="$ROOT/bin"
AGENTS="$HOME/Library/LaunchAgents"
UID_="$(id -u)"

mkdir -p "$BIN" "$AGENTS"
for f in ear.py escalation.py ring-deliver.py ring-door.py ring_deliver_scope.py discord_door.py beta-watch-clock.sh agy-house-hook.py; do
  install -m 0755 "$HERE/$f" "$BIN/$f"
done

# The Discord door runs from its own venv (discord.py pinned), built once here.
DISCORD_ROOT="${DISCORD_ROOT:-$HOME/.sophia/discord}"
mkdir -p "$DISCORD_ROOT"
if [ ! -x "$DISCORD_ROOT/venv/bin/python" ]; then
  uv venv --quiet "$DISCORD_ROOT/venv"
fi
uv pip install --quiet --python "$DISCORD_ROOT/venv/bin/python" "discord.py==2.7.1"

# ai.sophia.beta-watch is the secretary's clock: harmless until registry/beta-watch.json names a sleeper.
JOBS="ai.sophia.ear ai.sophia.escalation ai.sophia.discord ai.sophia.beta-watch"
for job in $JOBS; do
  sed "s#/Users/eschaton/Documents/GitHub/sophia-dispatch/ear/#$BIN/#g; s#/Users/eschaton/.sophia/ear/#$ROOT/#g; s#/Users/eschaton/.sophia/discord/#$DISCORD_ROOT/#g" \
    "$HERE/$job.plist" > "$AGENTS/$job.plist"
done
for job in $JOBS; do
  launchctl bootout "gui/$UID_/$job" 2>/dev/null || true
done
sleep 1
for job in $JOBS; do
  launchctl bootstrap "gui/$UID_" "$AGENTS/$job.plist"
done
n=0
until [ "$(launchctl print "gui/$UID_/ai.sophia.escalation" 2>/dev/null | grep -c 'state = running')" = "1" ] || [ $n -ge 20 ]; do
  sleep 1; n=$((n+1))
done
for job in $JOBS; do
  printf '%s: %s\n' "$job" "$(launchctl print "gui/$UID_/$job" | grep -E 'state =' | tr -s '\t ' ' ')"
done
printf 'installed %s -> %s\n' "$HERE" "$BIN"
