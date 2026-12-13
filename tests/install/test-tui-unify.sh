#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# Host test for the TUI-unify shell side: bline-ctl.sh launch --dry-run, bline-ctl.sh status --watch (bounded by
# BLINE_WATCH_COUNT), the usage line, and scripts/launch.sh appending --bline-home for a B-Line install (suppressed
# by --env, --standalone and a --bline-home of the caller's own). Everything runs inside one mktemp folder, removed
# on exit; the real
# ~/.local/share/bline is never touched. No build (the launcher is a stub that prints its arguments), no GPU, no
# network, no sudo.   tests/install/test-tui-unify.sh
set -euo pipefail
REPO=$(cd "$(dirname "$0")/../.." && pwd)
W=$(mktemp -d); W=$(realpath "$W"); trap 'rm -rf "$W"' EXIT
pass=0; fail=0
chk() { local n=$1; shift; if "$@"; then pass=$((pass + 1)); echo "ok    $n"; else fail=$((fail + 1)); echo "FAIL  $n"; fi; }
# has STRING : STRING is in the last command's output ($OUT)
has() { grep -qF -- "$1" <<<"$OUT"; }
# mkhome DIR : a B-Line home with a minimal layout, in the syntax bline-ctl.sh parses
mkhome() {
  mkdir -p "$1"
  printf 'repo=%s\nmodel_kind=qwen4\ncopy watchtest 0 39217\n' "$REPO" > "$1/layout"
}

# 1. bline-ctl.sh launch --dry-run: the resolved command, printed even without a build
H=$W/home1; mkhome "$H"
OUT=$(BLINE_HOME=$H "$REPO/scripts/bline-ctl.sh" launch --dry-run --check 2>&1) && rc=0 || rc=$?
chk "launch --dry-run exits 0 without build/xenithium-launch" test "$rc" = 0
chk "launch --dry-run prints exactly one line" test "$(wc -l <<<"$OUT")" = 1
chk "launch --dry-run names --bline-home and the temp home" bash -c 'grep -qF -- "--bline-home" <<<"$1" && grep -qF -- "$2" <<<"$1"' _ "$OUT" "$H"
chk "launch --dry-run names --root" has "--root"
chk "launch --dry-run forwards the arguments after --dry-run" has "--check"

# 2. bline-ctl.sh status --watch: one refresh (BLINE_WATCH_COUNT=1); under timeout when there is one, so it cannot hang
H=$W/home2; mkhome "$H"
if command -v timeout >/dev/null 2>&1; then
  OUT=$(BLINE_HOME=$H BLINE_WATCH_COUNT=1 BLINE_WATCH_INTERVAL=1 timeout 30 "$REPO/scripts/bline-ctl.sh" status --watch 2>&1) && rc=0 || rc=$?
else
  OUT=$(BLINE_HOME=$H BLINE_WATCH_COUNT=1 BLINE_WATCH_INTERVAL=1 "$REPO/scripts/bline-ctl.sh" status --watch 2>&1) && rc=0 || rc=$?
fi
chk "status --watch with BLINE_WATCH_COUNT=1 exits with the status code (0 or 1)" bash -c 'test "$1" = 0 || test "$1" = 1' _ "$rc"
chk "status --watch printed the status lines" bash -c 'grep -q "supervisor" <<<"$1" && grep -q "watchtest" <<<"$1"' _ "$OUT"

# 3. the usage line lists every real subcommand
H=$W/home3; mkhome "$H"
OUT=$(BLINE_HOME=$H "$REPO/scripts/bline-ctl.sh" bogus-cmd 2>&1) && rc=0 || rc=$?
chk "an invalid command exits 2" test "$rc" = 2
chk "usage: is a single line" test "$(wc -l <<<"$OUT")" = 1
chk "usage: lists models, launch and status [--watch]" bash -c 'grep -qF -- "usage:" <<<"$1" && grep -qF -- "models" <<<"$1" && grep -qF -- "launch" <<<"$1" && grep -qF -- "status [--watch]" <<<"$1"' _ "$OUT"

# 4. scripts/launch.sh appends --bline-home for a B-Line install; the stub launcher prints one argument per line
mkdir -p "$W/lrepo/scripts" "$W/lrepo/build" "$W/lhome"
cp "$REPO/scripts/launch.sh" "$W/lrepo/scripts/launch.sh"
cat > "$W/lrepo/build/xenithium-launch" <<'X'
#!/usr/bin/env bash
for a in "$@"; do printf '%s\n' "$a"; done
X
chmod +x "$W/lrepo/build/xenithium-launch"
printf 'repo=%s\n' "$W/lrepo" > "$W/lhome/layout"
OUT=$(BLINE_HOME="$W/lhome" "$W/lrepo/scripts/launch.sh" --check 2>&1) && rc=0 || rc=$?
chk "launch.sh runs the stub launcher" test "$rc" = 0
EXP=$(printf '%s\n' --check --bline-home "$W/lhome")
chk "launch.sh appends --bline-home <home> after the caller's arguments, in order" test "$OUT" = "$EXP"
OUT=$(BLINE_HOME="$W/lhome" "$W/lrepo/scripts/launch.sh" --env "$W/lhome/server.env" --check 2>&1) && rc=0 || rc=$?
EXP=$(printf '%s\n' --env "$W/lhome/server.env" --check)
chk "launch.sh with --env does not append --bline-home" test "$OUT" = "$EXP"
OUT=$(BLINE_HOME="$W/lhome" "$W/lrepo/scripts/launch.sh" --standalone --check 2>&1) && rc=0 || rc=$?
EXP=$(printf '%s\n' --standalone --check)
chk "launch.sh with --standalone does not append --bline-home" test "$OUT" = "$EXP"
# 5. a --bline-home of the caller's own is never followed by a second one (the launcher takes the first it sees)
OUT=$(BLINE_HOME="$W/lhome" "$W/lrepo/scripts/launch.sh" --bline-home "$W/myhome" --check 2>&1) && rc=0 || rc=$?
EXP=$(printf '%s\n' --bline-home "$W/myhome" --check)
chk "launch.sh with the caller's --bline-home DIR does not append a second --bline-home" test "$OUT" = "$EXP"
OUT=$(BLINE_HOME="$W/lhome" "$W/lrepo/scripts/launch.sh" --bline-home="$W/myhome2" --check 2>&1) && rc=0 || rc=$?
EXP=$(printf '%s\n' --bline-home="$W/myhome2" --check)
chk "launch.sh with the caller's --bline-home=DIR does not append a second --bline-home" test "$OUT" = "$EXP"
OUT=$(BLINE_HOME="$W/lhome" "$W/lrepo/scripts/launch.sh" --env "$W/lhome/server.env" --bline-home "$W/myhome3" --check 2>&1) && rc=0 || rc=$?
EXP=$(printf '%s\n' --env "$W/lhome/server.env" --bline-home "$W/myhome3" --check)
chk "launch.sh with --env and the caller's --bline-home appends nothing" test "$OUT" = "$EXP"
chk "the caller's --bline-home appears exactly once" bash -c 'test "$(grep -c -e "^--bline-home$" -e "^--bline-home=" <<<"$1")" = 1' _ "$OUT"

echo
if [ "$fail" = 0 ]; then echo "test-tui-unify: all $pass checks passed"; exit 0; fi
echo "test-tui-unify: $fail of $((pass + fail)) checks FAILED"
exit 1
