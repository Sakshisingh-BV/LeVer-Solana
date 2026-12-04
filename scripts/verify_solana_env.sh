#!/usr/bin/env bash
# Verifies the Codespaces Solana toolchain independently of LeVer's own code.
#
#   bash scripts/verify_solana_env.sh          # versions + `anchor build` (program .so + IDL)
#   bash scripts/verify_solana_env.sh --test   # also runs `anchor test`
#
# Expected versions are NOT written here: they come from the environment that
# .devcontainer/Dockerfile sets (RUST_VERSION, SOLANA_VERSION, ANCHOR_VERSION).
# A throw-away Anchor project is created in a temp directory and deleted
# afterwards. No file in this repository is read or modified.
set -uo pipefail

RUN_TEST=0
[ "${1:-}" = "--test" ] && RUN_TEST=1

PASS=0; FAIL=0
ok()   { printf '  [PASS] %s\n' "$*"; PASS=$((PASS+1)); }
bad()  { printf '  [FAIL] %s\n' "$*"; FAIL=$((FAIL+1)); }
info() { printf '  [INFO] %s\n' "$*"; }

check_version() {  # name, actual-output, expected, env-var-name
  if [ -z "$3" ]; then
    bad "$1: $4 is not set (open a new terminal, or Rebuild Container so the Dockerfile ENV applies). Found: ${2:-<not found>}"
  elif printf '%s' "$2" | grep -qF "$3"; then
    ok "$1 = $3"
  else
    bad "$1: expected $3 (from \$$4), got: ${2:-<not found>}"
  fi
}

echo "== 1. Toolchain versions =="
check_version "rustc"  "$(rustc --version 2>&1)"  "${RUST_VERSION:-}"   RUST_VERSION
check_version "solana" "$(solana --version 2>&1)" "${SOLANA_VERSION:-}" SOLANA_VERSION
check_version "anchor" "$(anchor --version 2>&1)" "${ANCHOR_VERSION:-}" ANCHOR_VERSION
node_v="$(node --version 2>&1)";  printf '%s' "$node_v" | grep -q '^v20\.'   && ok "node = $node_v"    || bad "node: expected v20.x, got $node_v"
py_v="$(python3 --version 2>&1)"; printf '%s' "$py_v"  | grep -q ' 3\.11\.' && ok "python3 = $py_v" || bad "python3: expected 3.11.x, got $py_v"
if command -v cargo-kani >/dev/null 2>&1; then
  info "Kani installed: $(cargo kani --version 2>&1 | head -n1)"
else
  info "Kani not installed (only needed for the lean/full modes)"
fi

echo "== 2. anchor init + anchor build (temp project) =="
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

BUILD_OK=0
if (cd "$WORK" && anchor init verify_prog --no-git >"$WORK/init.log" 2>&1); then
  ok "anchor init"
  cd "$WORK/verify_prog" || exit 1
  echo "  building with: $(rustc --version) / $(cargo --version)"
  anchor build && BUILD_OK=1
  [ "$BUILD_OK" = 1 ] || echo "  build failed. Report the first 'error:' line above."
else
  bad "anchor init failed:"; tail -n 20 "$WORK/init.log" | sed 's/^/    /'
fi

SO="$(ls "$WORK"/verify_prog/target/deploy/*.so 2>/dev/null | head -n1)"
IDL="$(ls "$WORK"/verify_prog/target/idl/*.json 2>/dev/null | head -n1)"
if [ "$BUILD_OK" = 1 ] && [ -n "$SO" ];  then ok "program built: $(basename "$SO")"; else bad "anchor build failed or no .so produced"; fi
if [ "$BUILD_OK" = 1 ] && [ -n "$IDL" ]; then ok "IDL built: $(basename "$IDL")";     else bad "no IDL produced (target/idl/*.json)"; fi

if [ "$RUN_TEST" = 1 ]; then
  echo "== 3. anchor test =="
  if [ "$BUILD_OK" = 1 ] && (cd "$WORK/verify_prog" && timeout 900 anchor test); then
    ok "anchor test passed"
  else
    bad "anchor test failed, timed out, or build did not succeed"
  fi
fi

echo
echo "Result: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
