#!/usr/bin/env bash
# capture_cfr.sh — go/no-go labelled CFR capture (zero-install on the router).
#
# Runs on your workstation, drives the router over ssh. Arms method-0 CFR on
# the configured peer, drains cfr_capture0 for a fixed wall-clock window with a
# BusyBox loop (no python needed on the router), always disarms, then pulls the
# .bin back.
#
# Why a drain loop and not `cat`: relay_file_read() returns 0 (not blocking)
# when the ring is momentarily empty, so a single `cat` exits at the first
# drain. Looping `cat` with a 1 s pace re-drains; relay tracks consumed
# subbufs across reopen, so records stream. ~80 rec/s << 255-subbuf ring
# (~3.2 s headroom) => the 1 s pace never overflows.
#
# Usage:   bash capture_cfr.sh <label> [seconds]
# Example: bash capture_cfr.sh active 180
#          bash capture_cfr.sh empty  180        # run this one at midnight
set -euo pipefail

LABEL="${1:?usage: capture_cfr.sh <label> [seconds]}"
SECONDS_WANTED="${2:-180}"

ROUTER="${ROUTER:?set ROUTER=root@<router-ip> (the router running the CFR build)}"
PHY="${PHY:-phy0}"
NETDEV="${NETDEV:-phy0-mesh0}"
PEER="${PEER:?set PEER=<peer-mac> — a mains-powered, always-on station (no power save)}"
PERIOD="${PERIOD:-10}"                    # ms, must be a multiple of 10
STAMP="$(date +%Y%m%d-%H%M%S)"
REMOTE="/tmp/cfr-${LABEL}-${STAMP}.bin"
OUTDIR="$(cd "$(dirname "$0")" && pwd)/data"
LOCAL="${OUTDIR}/cfr-${LABEL}-${STAMP}.bin"
mkdir -p "$OUTDIR"

echo ">> capture label='${LABEL}' ${SECONDS_WANTED}s  peer=${PEER}  ${PHY}/${NETDEV} period=${PERIOD}ms"
echo ">> remote file ${REMOTE}"

# The remote script: disarm-then-arm (avoids the re-arm no-op), timed drain
# loop, guaranteed disarm on any exit.
ssh -o BatchMode=yes "$ROUTER" \
  PDEV="/sys/kernel/debug/ieee80211/${PHY}/ath11k" \
  STA="/sys/kernel/debug/ieee80211/${PHY}/netdev:${NETDEV}/stations/${PEER}/cfr_capture" \
  OUT="$REMOTE" DUR="$SECONDS_WANTED" PERIOD="$PERIOD" 'sh -s' <<'REMOTE_EOF'
set -eu
RELAY="${PDEV}/cfr_capture0"

disarm() {
  echo "0 0 0 0" > "$STA" 2>/dev/null || true
  echo 0 > "${PDEV}/enable_cfr" 2>/dev/null || true
}
trap disarm EXIT INT TERM

[ -e "$STA" ] || { echo "!! peer node missing: $STA"; echo "   (peer offline? check: ls $(dirname "$(dirname "$STA")")/stations/)"; exit 3; }

# clean start (M1: writing identical params is a no-op, so force 0 first)
disarm
echo 1 > "${PDEV}/enable_cfr"
echo "1 0 ${PERIOD} 0" > "$STA"          # "<enable> <bw> <periodicity> <method>"

: > "$OUT"
END=$(( $(date +%s) + DUR ))
# prime: one immediate drain, then paced drains
while [ "$(date +%s)" -lt "$END" ]; do
  cat "$RELAY" >> "$OUT" 2>/dev/null || true
  sleep 1
done
cat "$RELAY" >> "$OUT" 2>/dev/null || true   # final sweep

SZ=$(wc -c < "$OUT")
# each record = 2168 B for 80MHz/2-chain; count start-magics instead of dividing
echo ">> captured bytes=${SZ}  approx_records=$(( SZ / 2168 ))"
REMOTE_EOF

echo ">> pulling to ${LOCAL}"
ssh -o BatchMode=yes "$ROUTER" "cat '${REMOTE}'" > "$LOCAL"
ssh -o BatchMode=yes "$ROUTER" "rm -f '${REMOTE}'" || true

SZ=$(wc -c < "$LOCAL" | tr -d ' ')
echo ">> local ${LOCAL}  bytes=${SZ}  approx_records=$(( SZ / 2168 ))"
command -v shasum >/dev/null && shasum -a 256 "$LOCAL"
echo ">> done. analyze with:  python3 $(dirname "$0")/gonogo.py --${LABEL} '${LOCAL}'"
