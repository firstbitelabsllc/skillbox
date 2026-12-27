#!/usr/bin/env bash
# Hermetic tests for `skillbox init`, 6-host detection, and Python packaging.
# Never touches real $HOME or ~/.skillbox.
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
source "$SCRIPT_DIR/lib/sandbox.sh"

SB_TMP="$(mktemp -d "${TMPDIR:-/tmp}/skillbox-init-pkg.XXXXXX")"
SB_TMP="$(cd "$SB_TMP" && pwd -P)"
trap 'rm -rf "$SB_TMP"' EXIT
echo "sandbox: $SB_TMP"

# ── 1. 6-host auto-detection with --dry-run & --json ────────────────────────
HOME_ALL="$SB_TMP/home-all"
mkdir -p \
  "$HOME_ALL/.claude/skills" \
  "$HOME_ALL/.agents/skills" \
  "$HOME_ALL/.cursor/skills" \
  "$HOME_ALL/.gemini/config/skills" \
  "$HOME_ALL/.grok/skills" \
  "$HOME_ALL/.hermes/skills"
MANIFEST_ALL="$HOME_ALL/.skillbox/skills.toml"

dry_out="$(HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" sb_skillbox init --dry-run 2>&1)"
sb_eq "init --dry-run exits 0" "$?" "0"
sb_eq "init --dry-run writes no manifest" "$( [ -e "$MANIFEST_ALL" ] && echo yes || echo no )" "no"
sb_contains "dry-run detects claude" "$dry_out" 'claude = "~/.claude/skills"'
sb_contains "dry-run detects codex" "$dry_out" 'codex = "~/.agents/skills"'
sb_contains "dry-run detects cursor" "$dry_out" 'cursor = "~/.cursor/skills"'
sb_contains "dry-run detects antigravity" "$dry_out" 'antigravity = "~/.gemini/config/skills"'
sb_contains "dry-run detects grok" "$dry_out" 'grok = "~/.grok/skills"'
sb_contains "dry-run detects hermes" "$dry_out" 'hermes = "~/.hermes/skills"'

json_out="$(HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" sb_skillbox init --dry-run --json 2>&1)"
sb_eq "init --dry-run --json exits 0" "$?" "0"
sb_ok "init --dry-run --json payload matches all 6 hosts" python3 -c '
import json, sys
data = json.loads(sys.argv[1])
expected = ["claude", "codex", "cursor", "antigravity", "grok", "hermes"]
assert data["detected_hosts"] == expected, data["detected_hosts"]
assert list(data["roots"].keys()) == expected, data["roots"]
assert data["dry_run"] is True
assert data["exists"] is False
assert data["would_write"] is True
assert data["used_fallback"] is False
assert "[roots]" in data["toml"]
' "$json_out"
sb_eq "init --dry-run --json writes no manifest" "$( [ -e "$MANIFEST_ALL" ] && echo yes || echo no )" "no"

# ── 2. Write manifest with --source, refuse overwrite without --force ───────
SRC_ONE="$SB_TMP/src-one/skills"
mkdir -p "$SRC_ONE/demo-skill"
printf -- '---\nname: demo-skill\ndescription: init smoke\n---\n# demo-skill\n' > "$SRC_ONE/demo-skill/SKILL.md"

write_out="$(HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" sb_skillbox init --source "$SRC_ONE" 2>&1)"
sb_eq "init --source writes manifest" "$?" "0"
sb_eq "manifest created at SKILLBOX_MANIFEST" "$( [ -f "$MANIFEST_ALL" ] && echo yes || echo no )" "yes"
sb_contains "init output lists all 6 hosts" "$write_out" "claude, codex, cursor, antigravity, grok, hermes"

# Generated manifest must parse cleanly under list and doctor --json
list_out="$(HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" sb_skillbox list 2>&1)"
sb_eq "skillbox list succeeds on generated manifest" "$?" "0"
sb_ok "skillbox doctor --json parses generated manifest" bash -c '
  HOME="$1" SKILLBOX_MANIFEST="$2" python3 "$3" doctor --json >/dev/null
' _ "$HOME_ALL" "$MANIFEST_ALL" "$SKILLBOX_BIN"

# Refusal without --force must leave existing manifest untouched
before_content="$(cat "$MANIFEST_ALL")"
sb_fails "init refuses overwrite without --force" env HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" python3 "$SKILLBOX_BIN" init
after_content="$(cat "$MANIFEST_ALL")"
sb_eq "manifest unchanged after refused overwrite" "$after_content" "$before_content"

refuse_json="$(HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" sb_skillbox init --json 2>&1)"
refuse_rc="$?"
sb_eq "init --json without --force exits 1" "$refuse_rc" "1"
sb_ok "init --json refusal reports written=false and error" python3 -c '
import json, sys
data = json.loads(sys.argv[1])
assert data["exists"] is True
assert data["written"] is False
assert "--force" in data["error"]
' "$refuse_json"

# A misplaced short option must not turn into a source path, even with --force.
mkdir -p "$SB_TMP/refusal-state"
sb_fails "init refuses a short option as --source" env HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" \
  SKILLBOX_STATE_DIR="$SB_TMP/refusal-state" python3 "$SKILLBOX_BIN" init --force --source -n
sb_eq "invalid source leaves manifest unchanged" "$(cat "$MANIFEST_ALL")" "$before_content"
sb_ok "invalid source takes no lock" test ! -e "$SB_TMP/refusal-state/.skillbox-mutation.lock"

# --force overwrites with new source
SRC_TWO="$SB_TMP/src-two/skills"
mkdir -p "$SRC_TWO"
sb_ok "init --force --source overwrites manifest" env HOME="$HOME_ALL" SKILLBOX_MANIFEST="$MANIFEST_ALL" python3 "$SKILLBOX_BIN" init --force --source "$SRC_TWO"
sb_contains "overwritten manifest points to new source" "$(cat "$MANIFEST_ALL")" "$SRC_TWO"

# ── 3. Subset host detection and empty-HOME fallback ────────────────────────
HOME_SUB="$SB_TMP/home-subset"
mkdir -p "$HOME_SUB/.claude" "$HOME_SUB/.gemini/config"
sub_json="$(HOME="$HOME_SUB" SKILLBOX_MANIFEST="$HOME_SUB/.skillbox/skills.toml" sb_skillbox init --dry-run --json)"
sb_ok "subset detection picks only claude + antigravity" python3 -c '
import json, sys
data = json.loads(sys.argv[1])
assert data["detected_hosts"] == ["claude", "antigravity"], data["detected_hosts"]
assert list(data["roots"].keys()) == ["claude", "antigravity"], data["roots"]
assert data["used_fallback"] is False
' "$sub_json"

HOME_EMPTY="$SB_TMP/home-empty"
mkdir -p "$HOME_EMPTY"
empty_json="$(HOME="$HOME_EMPTY" SKILLBOX_MANIFEST="$HOME_EMPTY/.skillbox/skills.toml" sb_skillbox init --dry-run --json)"
sb_ok "empty HOME falls back to starter hosts" python3 -c '
import json, sys
data = json.loads(sys.argv[1])
assert data["detected_hosts"] == []
assert list(data["roots"].keys()) == ["claude", "codex", "cursor"], data["roots"]
assert data["used_fallback"] is True
' "$empty_json"

# ── 4. Package wrapper (`python3 -m skillbox`) + README em-dash gate ────────
bin_ver="$(sb_skillbox --version)"
mod_ver="$(PYTHONPATH="$REPO_ROOT" python3 -m skillbox --version)"
sb_eq "python3 -m skillbox --version matches bin/skillbox.py" "$mod_ver" "$bin_ver"

mod_help="$(PYTHONPATH="$REPO_ROOT" python3 -m skillbox --help)"
sb_contains "python3 -m skillbox --help documents init" "$mod_help" "skillbox init"

sb_ok "README.md contains zero em dashes" python3 -c '
from pathlib import Path
import sys
text = Path(sys.argv[1]).read_text(encoding="utf-8")
assert "\u2014" not in text, "README.md contains an em dash"
' "$REPO_ROOT/README.md"

# ── 5. Optional offline wheel/console-script smoke if setuptools is present ─
if python3 -c 'import setuptools, pip' >/dev/null 2>&1; then
  PKG_SRC="$SB_TMP/pkg-src"
  mkdir -p "$PKG_SRC"
  cp -R "$REPO_ROOT/pyproject.toml" "$REPO_ROOT/README.md" "$REPO_ROOT/LICENSE" \
        "$REPO_ROOT/bin" "$REPO_ROOT/skillbox" "$PKG_SRC/"
  VENV="$SB_TMP/pkg-venv"
  python3 -m venv --system-site-packages "$VENV"
  sb_ok "pip install --no-build-isolation --no-deps . succeeds" \
    "$VENV/bin/python" -m pip install -q --no-build-isolation --no-deps "$PKG_SRC"
  installed_ver="$("$VENV/bin/skillbox" --version)"
  sb_eq "installed console script --version matches" "$installed_ver" "$bin_ver"
  installed_init="$(HOME="$HOME_ALL" SKILLBOX_MANIFEST="$SB_TMP/venv-skills.toml" "$VENV/bin/skillbox" init --dry-run --json)"
  sb_contains "installed console script init detects antigravity" "$installed_init" '"antigravity"'
else
  printf '  SKIP pip/setuptools wheel smoke (setuptools not installed in local python)\n'
fi

sb_report
