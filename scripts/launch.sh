#!/usr/bin/env bash
# Starts the interactive launcher (build it first: scripts/build-host.sh xenithium-launch).
# Pick a model, edit the server.env settings, launch xenithium-server and watch it; docs/launcher.md.
# Arguments go to the launcher (--env FILE, --models DIR, --check, --help). When this is a B-Line install (no
# --env and no --standalone, and $BLINE_HOME/layout exists; $BLINE_HOME defaults to ~/.local/share/bline),
# --bline-home "$BLINE_HOME" is appended after the caller's arguments, so the launcher opens this install's
# settings and key file instead of the repo's defaults.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -x build/xenithium-launch ]]; then
  echo "launch: build/xenithium-launch missing; run scripts/build-host.sh xenithium-launch" >&2
  exit 1
fi
args=("$@")
BLH=${BLINE_HOME:-$HOME/.local/share/bline}
want_layout=1
for a in "$@"; do
  case $a in --env|--standalone) want_layout=0 ;; esac
done
if [ "$want_layout" = 1 ] && [ -f "$BLH/layout" ]; then
  args+=(--bline-home "$BLH")
fi
exec ./build/xenithium-launch "${args[@]}"
