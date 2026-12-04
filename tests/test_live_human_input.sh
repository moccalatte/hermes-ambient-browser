#!/usr/bin/env bash
# Live checks for human_input.py v1.2.0 `key` — run ON potion.
# Safe by design: only --dry-run plans, `where`, and a single harmless
# Escape press (no focus change, no text typed, no click). Invalid key
# specs must fail with a clear error and a non-zero exit.
# Usage: bash tests/test_live_human_input.sh /path/to/human_input.py
set -u
HI="${1:-$HOME/.local/share/browser-tools/human_input.py}"
# Run via python3 explicitly: the repo copy is not +x (the deployed
# copy is chmod +x at install time).
HI_CMD=(python3 "$HI")
fail=0
say() { printf '%s: %s\n' "$1" "$2"; }

v=$("${HI_CMD[@]}" --version 2>&1); echo "version: $v"
case "$v" in *1.2.0*) say PASS "version is 1.2.0";; *) say FAIL "version: $v"; fail=1;; esac

out=$("${HI_CMD[@]}" key Tab Tab Return --dry-run 2>&1); rc=$?
echo "$out" | head -3
case "$out" in *"Tab"*Return*) say PASS "key dry-run plans Tab Tab Return";; *) say FAIL "dry-run: $out"; fail=1;; esac
[ "$rc" = 0 ] || { say FAIL "dry-run rc=$rc"; fail=1; }

out=$("${HI_CMD[@]}" key foo 2>&1); rc=$?
case "$out" in *"unknown key"*) say PASS "invalid key refused with clear error";; *) say FAIL "invalid key: $out"; fail=1;; esac
[ "$rc" != 0 ] || { say FAIL "invalid key exited 0"; fail=1; }

out=$("${HI_CMD[@]}" where 2>&1); rc=$?
echo "where: $out"
case "$out" in *" "*) say PASS "where prints X Y";; *) say FAIL "where: $out"; fail=1;; esac

out=$("${HI_CMD[@]}" key Escape 2>&1); rc=$?
echo "key Escape: $out (rc=$rc)"
[ "$rc" = 0 ] && { say PASS "live key Escape exits 0"; } || { say FAIL "live key Escape rc=$rc: $out"; fail=1; }

# Existing commands still work (dry-run only — nothing moves).
"${HI_CMD[@]}" move 800 400 --click --dry-run >/dev/null 2>&1 && say PASS "move --dry-run still works" || { say FAIL "move --dry-run"; fail=1; }
"${HI_CMD[@]}" type "hi" --dry-run >/dev/null 2>&1 && say PASS "type --dry-run still works" || { say FAIL "type --dry-run"; fail=1; }
"${HI_CMD[@]}" scroll down 3 --dry-run >/dev/null 2>&1 && say PASS "scroll --dry-run still works" || { say FAIL "scroll --dry-run"; fail=1; }

echo "LIVE-HUMAN-INPUT TEST: $([ "$fail" = 0 ] && echo ALL PASS || echo FAILURES PRESENT)"
exit "$fail"
