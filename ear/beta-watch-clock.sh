#!/bin/bash
# The secretary's clock (Beta, 2026-09-19). launchd runs this on the hour from
# 09:00 to 21:00 and once at 21:30; all it does is RING Beta with a wake.
# The watch voice was folded back into the terminal voice on 2026-09-25, so the
# clock rings "beta" (override with EAR_CLOCK_TO). The file keeps its old name so
# the launchd label does not have to change.
# The Ear daemon owns the one resume path (registry sleeper: true → claude -p
# --resume), so a scheduled wake and a Discord-reply wake can never both resume
# the same transcript: the daemon's live-session guard sees both.
#
# A clock ring is a bell like any other: it carries no instruction. What the
# watch hand does on a wake is its own standing protocol (its birth prompt and
# the Ledger), not this line. Honest bend of the house rule "no ring without
# mail": the clock's mail is the Ledger, the door's mail is inbox.jsonl.
set -euo pipefail
HOUR="$(date +%H)"
MINUTE="$(date +%M)"
case "${HOUR}:${MINUTE}" in
  09:0*) KIND="morning brief" ;;
  21:3*) KIND="evening close" ;;
  *)     KIND="hourly check" ;;
esac
exec /usr/bin/python3 "$HOME/.sophia/ear/bin/ear.py" ring --to "${EAR_CLOCK_TO:-beta}" --from clock --priority wake \
  "${HOUR}:${MINUTE} ${KIND}: read the Ledger and the Discord inbox; send at most one dm or ask if something is due"
