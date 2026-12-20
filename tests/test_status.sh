#!/usr/bin/env bash
# Hermetic tests for `skillbox status [--json]` and OSS docs hygiene.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
source "$(dirname "$0")/lib/sandbox.sh"

sb_setup
trap sb_teardown EXIT
echo "sandbox: $SB_TMP"

# 1. Clean empty roots: status exits 0 and prints summary
out=$(sb_skillbox status)
sb_contains "status reports present roots" "$out" "roots:    4/4 present"
sb_contains "status reports configured sources" "$out" "sources:  3 configured"
sb_contains "status reports 0 installed on empty roots" "$out" "skills:   0 installed"
sb_contains "status reports parity ok" "$out" "parity:   ok"

# 2. Install alpha + shared (creates 1 shadow) and verify JSON payload
sb_skillbox add alpha >/dev/null
sb_skillbox add shared >/dev/null
json_out=$(sb_skillbox status --json)
if python3 - "$json_out" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["roots_total"] == 4, d
assert d["roots_present"] == 4, d
assert d["sources_count"] == 3, d
assert d["skills_installed"] == 2, d
assert d["shadows"] == 1, d
assert d["blocking_problems"] == 0, d
assert d["parity_ok"] is True, d
assert d["healthy"] is True, d
assert len(d["sources"]) == 3, d
assert all(r["exists"] is True for r in d["roots"].values()), d
PY
then
  _sb_pass "status --json reports exact counts and healthy=true"
else
  _sb_fail "status --json mismatch"
fi

# 3. Induce drift (unlink alpha from agents) -> status exits 1 and stays read-only
rm "$SB_TMP/roots/agents/alpha"
sb_fails "status exits non-zero on drift" sb_skillbox status
drift_out=$(sb_skillbox status 2>&1 || true)
sb_contains "status text names blocking problem on drift" "$drift_out" "blocking problem"
if [ ! -e "$SB_TMP/roots/agents/alpha" ]; then
  _sb_pass "status is read-only (does not recreate missing symlink)"
else
  _sb_fail "status mutated symlink"
fi

sb_fails "status --json exits non-zero on drift" sb_skillbox status --json
drift_json=$(sb_skillbox status --json || true)
if python3 - "$drift_json" <<'PY'
import json, sys
d = json.loads(sys.argv[1])
assert d["healthy"] is False, d
assert d["parity_ok"] is False, d
assert d["blocking_problems"] >= 1, d
PY
then
  _sb_pass "status --json reports healthy=false and parity_ok=false on drift"
else
  _sb_fail "status --json drift mismatch"
fi

# 4. Unknown option rejected
sb_fails "status --bogus rejected" sb_skillbox status --bogus

# 5. OSS docs hygiene: SECURITY.md & CONTRIBUTING.md exist and contain zero em dashes
[ -f "$REPO_ROOT/SECURITY.md" ] && _sb_pass "SECURITY.md exists" || _sb_fail "SECURITY.md missing"
[ -f "$REPO_ROOT/CONTRIBUTING.md" ] && _sb_pass "CONTRIBUTING.md exists" || _sb_fail "CONTRIBUTING.md missing"
if grep -q "—" "$REPO_ROOT/SECURITY.md" "$REPO_ROOT/CONTRIBUTING.md"; then
  _sb_fail "SECURITY.md or CONTRIBUTING.md contains em dash"
else
  _sb_pass "SECURITY.md and CONTRIBUTING.md contain zero em dashes"
fi

sb_report
