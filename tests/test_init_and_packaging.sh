#!/usr/bin/env bash
# Hermetic tests for `skillbox init`, 6-host detection, and Python packaging.
# Never touches real $HOME or ~/.skillbox.
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
source "$SCRIPT_DIR/lib/sandbox.sh"

SB_TMP="$(mktemp -d "${TMPDIR:-/tmp}/skillbox-init-pkg.XXXXXX")"
SB_TMP="$(cd "$SB_TMP" && pwd -P)"
export SKILLBOX_STATE_DIR="$SB_TMP/state"
mkdir -p "$SKILLBOX_STATE_DIR" && chmod 700 "$SKILLBOX_STATE_DIR"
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

# A string `license` needs setuptools 77 (PEP 639), so the build must ask for it.
sb_ok "build-system requires setuptools >= 77" python3 -c '
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    requires = tomllib.load(f)["build-system"]["requires"]
assert "setuptools>=77" in requires, requires
' "$REPO_ROOT/pyproject.toml"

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

# ── 5. The README quickstart, typed into a real installed package ───────────
# Laid out the way pipx does it: the launcher lives in its own environment and
# PATH finds it through a link in ~/.local/bin. The commands come from README.md.
PKG_SRC="$SB_TMP/pkg-src"
mkdir -p "$PKG_SRC"
cp -R "$REPO_ROOT/pyproject.toml" "$REPO_ROOT/README.md" "$REPO_ROOT/LICENSE" \
      "$REPO_ROOT/bin" "$REPO_ROOT/skillbox" "$PKG_SRC/"
VENV="$SB_TMP/pkg-venv"
PIP_LOG="$SB_TMP/pip.log"
pip_install() { "$VENV/bin/python" -m pip install -q --disable-pip-version-check --no-deps "$@" "$PKG_SRC" >>"$PIP_LOG" 2>&1; }
# pip downloads setuptools to build the package. Offline, use this Python's own copy.
install_package() {
  python3 -m venv "$VENV" && pip_install && return
  python3 -m venv --clear --system-site-packages "$VENV" && pip_install --no-build-isolation
}

if install_package; then
  _sb_pass "package installs into a fresh environment"
  sb_eq "installed console script --version matches" "$("$VENV/bin/skillbox" --version)" "$bin_ver"

  HOME_QS="$SB_TMP/home-quickstart"
  mkdir -p "$HOME_QS/.claude" "$HOME_QS/.agents" "$HOME_QS/.cursor" "$HOME_QS/.local/bin" "$HOME_QS/src/my-skills/skills"
  ln -s "$VENV/bin/skillbox" "$HOME_QS/.local/bin/skillbox"
  _sb_mkskill "$HOME_QS/src/my-skills/skills" hello
  _sb_initrepo "$HOME_QS/src/my-skills"
  qs() { env -u SKILLBOX_MANIFEST -u SKILLBOX_STATE_DIR HOME="$HOME_QS" PATH="${QS_PATH:-$HOME_QS/.local/bin}:/usr/bin:/bin" "$@"; }

  steps="$(awk '/^### 2\. /{on=1} /^Example output/{on=0} on && /^skillbox /{sub(/ *#.*/, ""); print}' "$REPO_ROOT/README.md")"
  sb_eq "README quickstart still has five steps" "$(printf '%s\n' "$steps" | wc -l | tr -d ' ')" "5"
  while IFS= read -r step; do
    sb_ok "README step works: $step" qs sh -c "$step"
  done <<< "$steps"
  for r in .claude .agents .cursor; do
    sb_link "hello linked in ~/$r/skills" "$HOME_QS/$r/skills/hello" "$HOME_QS/src/my-skills/skills/hello"
  done
  sb_eq "strict doctor ends the way the README shows" "$(qs skillbox doctor --strict)" "doctor: clean (1 skills across 3 runtimes)"
  # -P: do not import the skillbox folder of the checkout this test may run in.
  sb_ok "python -m skillbox knows its own launcher" qs "$VENV/bin/python" -P -m skillbox doctor --strict

  # The unrelated npm program of the same name, first and then second on PATH.
  mkdir -p "$SB_TMP/npm-bin"
  printf '#!/bin/sh\necho npm skillbox\n' > "$SB_TMP/npm-bin/skillbox"
  chmod +x "$SB_TMP/npm-bin/skillbox"
  QS_PATH="$SB_TMP/npm-bin:$HOME_QS/.local/bin"
  sb_eq "with the npm program first, typing skillbox starts it" "$(qs skillbox)" "npm skillbox"
  sb_fails "strict doctor blocks while the npm program comes first" qs "$HOME_QS/.local/bin/skillbox" doctor --strict
  sb_contains "and names it" "$(qs "$HOME_QS/.local/bin/skillbox" doctor --strict)" "$SB_TMP/npm-bin/skillbox"
  QS_PATH="$HOME_QS/.local/bin:$SB_TMP/npm-bin"
  sb_ok "strict doctor passes once ours comes first" qs skillbox doctor --strict
else
  _sb_fail "package does not install (this test needs a network connection or a local setuptools)"
  tail -20 "$PIP_LOG"
fi

sb_report
