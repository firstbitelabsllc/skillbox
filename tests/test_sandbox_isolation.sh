#!/usr/bin/env bash
# Hermeticity test for tests/lib/sandbox.sh:
# - isolates SKILLBOX_STATE_DIR so locks/journals never touch caller state
# - isolates HOME and Git global/system config so host hooks/settings never bleed
# - clears caller SKILLBOX_PRIVATE_SUFFIXES, SKILLBOX_DEFAULT_SOURCE, SKILLBOX_ORG_REPO
set -uo pipefail
cd "$(dirname "$0")"
source lib/sandbox.sh

HOSTILE_TMP="$(mktemp -d "${TMPDIR:-/tmp}/skillbox-hostile.XXXXXX")"
HOSTILE_TMP="$(cd "$HOSTILE_TMP" && pwd -P)"
trap 'sb_teardown; rm -rf "$HOSTILE_TMP"' EXIT

HOSTILE_STATE="$HOSTILE_TMP/state"
HOSTILE_HOME="$HOSTILE_TMP/home"
HOSTILE_HOOKS="$HOSTILE_TMP/hooks"
mkdir -p "$HOSTILE_STATE" "$HOSTILE_HOME" "$HOSTILE_HOOKS"

cat > "$HOSTILE_HOOKS/pre-commit" <<'HOOK'
#!/usr/bin/env bash
echo "hostile pre-commit hook leaked into sandbox" >&2
exit 99
HOOK
chmod +x "$HOSTILE_HOOKS/pre-commit"

cat > "$HOSTILE_HOME/.gitconfig" <<GITCFG
[core]
	hooksPath = $HOSTILE_HOOKS
[commit]
	gpgsign = true
GITCFG

export SKILLBOX_STATE_DIR="$HOSTILE_STATE"
export HOME="$HOSTILE_HOME"
export SKILLBOX_PRIVATE_SUFFIXES="alpha"
export SKILLBOX_DEFAULT_SOURCE="nonexistent-source"
export SKILLBOX_ORG_REPO="hostile/org"

sb_setup
echo "sandbox: $SB_TMP"

sb_eq "SKILLBOX_STATE_DIR redirected inside sandbox" "$SKILLBOX_STATE_DIR" "$SB_TMP/state"
sb_eq "HOME redirected inside sandbox" "$HOME" "$SB_TMP/home"
sb_eq "GIT_CONFIG_GLOBAL disabled" "${GIT_CONFIG_GLOBAL:-}" "/dev/null"
sb_eq "GIT_CONFIG_NOSYSTEM enabled" "${GIT_CONFIG_NOSYSTEM:-}" "1"
sb_eq "SKILLBOX_PRIVATE_SUFFIXES cleared" "${SKILLBOX_PRIVATE_SUFFIXES:-}" ""
sb_eq "SKILLBOX_DEFAULT_SOURCE cleared" "${SKILLBOX_DEFAULT_SOURCE:-}" ""
sb_eq "SKILLBOX_ORG_REPO cleared" "${SKILLBOX_ORG_REPO:-}" ""

sb_ok "add alpha succeeds under hostile caller env" sb_skillbox add alpha
sb_ok "sync --no-pull succeeds under hostile caller env" sb_skillbox sync --no-pull
sb_ok "doctor succeeds under hostile caller env" sb_skillbox doctor
sb_ok "status --json succeeds under hostile caller env" sb_skillbox status --json

hostile_entries="$(ls -A "$HOSTILE_STATE")"
sb_eq "hostile SKILLBOX_STATE_DIR remains completely untouched" "$hostile_entries" ""
sb_ok "mutation lock created inside sandbox state dir" test -f "$SB_TMP/state/.skillbox-mutation.lock"

sb_report
