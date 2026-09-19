#!/usr/bin/env bash
# install.sh — put the Ear's daemons where launchd can run them.
#
# macOS launchd agents run without the privacy grants a terminal has, so a
# script under ~/Documents fails with "Operation not permitted" (measured
# 2026-09-18). The repo is the source; this copies the runtime scripts to
# ~/.sophia/ear/bin, writes plists that point there, and (re)starts both jobs:
#   ai.sophia.ear          the ring daemon (wake adapters)
#   ai.sophia.escalation   Eschaton's bus (own process, own trust root)
# Re-run after pulling changes. State in ~/.sophia/ear is never touched.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="${EAR_ROOT:-$HOME/.sophia/ear}"
BIN="$ROOT/bin"
AGENTS="$HOME/Library/LaunchAgents"
UID_="$(id -u)"

mkdir -p "$BIN" "$AGENTS"
for f in ear.py escalation.py ring-deliver.py ring-door.py ring_deliver_scope.py; do
  install -m 0755 "$HERE/$f" "$BIN/$f"
done
for plist in ai.sophia.ear.plist ai.sophia.escalation.plist; do
  sed "s#/Users/eschaton/Documents/GitHub/sophia-dispatch/ear/#$BIN/#g; s#/Users/eschaton/.sophia/ear/#$ROOT/#g" \
    "$HERE/$plist" > "$AGENTS/$plist"
done
for job in ai.sophia.ear ai.sophia.escalation; do
  launchctl bootout "gui/$UID_/$job" 2>/dev/null || true
done
sleep 1
for job in ai.sophia.ear ai.sophia.escalation; do
  launchctl bootstrap "gui/$UID_" "$AGENTS/$job.plist"
done
n=0
until [ "$(launchctl print "gui/$UID_/ai.sophia.escalation" 2>/dev/null | grep -c 'state = running')" = "1" ] || [ $n -ge 20 ]; do
  sleep 1; n=$((n+1))
done
for job in ai.sophia.ear ai.sophia.escalation; do
  printf '%s: %s\n' "$job" "$(launchctl print "gui/$UID_/$job" | grep -E 'state =' | tr -s '\t ' ' ')"
done
printf 'installed %s -> %s\n' "$HERE" "$BIN"
