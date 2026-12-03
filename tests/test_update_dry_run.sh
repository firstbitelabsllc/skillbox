#!/usr/bin/env bash
# update --dry-run must report a source behind its upstream, whatever files the
# missing commits touch, and must not move the source.
# Run: bash tests/test_update_dry_run.sh   (exits nonzero on any failure)
set -uo pipefail
cd "$(dirname "$0")"
source lib/sandbox.sh

sb_setup
trap sb_teardown EXIT
echo "sandbox: $SB_TMP"

sb_lacks() { case "$2" in *"$3"*) _sb_fail "$1"; printf '       output has [%s]\n' "$3";; *) _sb_pass "$1";; esac; }

# Two upstream commits that touch a helper script and a reference, no SKILL.md.
UP="$SB_TMP/upstream-team"
git clone -q -b main "$SB_TMP/remotes/team.git" "$UP"
mkdir -p "$UP/skills/alpha/scripts"
echo 'echo alpha' > "$UP/skills/alpha/scripts/run.sh"
git -C "$UP" add -A && _sb_commit "$UP" -m "alpha script"
echo 'alpha reference' > "$UP/skills/alpha/REFERENCE.md"
git -C "$UP" add -A && _sb_commit "$UP" -m "alpha reference"
git -C "$UP" push -q

HEAD_BEFORE="$(git -C "$SB_TMP/src/team" rev-parse HEAD)"
OUT="$(sb_skillbox update --dry-run 2>&1)"; RC=$?
TEAM_LINE="$(printf '%s\n' "$OUT" | grep '^team:')"

sb_eq "dry run exits 0" "$RC" "0"
sb_contains "team reported behind" "$TEAM_LINE" "team: 2 commit(s) behind origin/main"
sb_lacks "team not reported up to date" "$TEAM_LINE" "up to date"
sb_contains "preview lists the non-SKILL.md files" "$OUT" "skills/alpha/scripts/run.sh"
sb_contains "preview summarises every changed file" "$OUT" "2 files changed"
sb_contains "current private source still up to date" "$OUT" "private: up to date"
sb_contains "current solo source still up to date" "$OUT" "solo: up to date"
sb_eq "dry run leaves the source HEAD alone" "$(git -C "$SB_TMP/src/team" rev-parse HEAD)" "$HEAD_BEFORE"

# A local commit the upstream lacks: nothing to pull, but say so.
echo 'local note' > "$SB_TMP/src/private/NOTES.md"
git -C "$SB_TMP/src/private" add -A && _sb_commit "$SB_TMP/src/private" -m "local note"
sb_contains "ahead-only source says nothing to pull" "$(sb_skillbox update --dry-run 2>&1)" \
  "private: 1 commit(s) ahead of origin/main; nothing to pull"

# Diverged: update --ff-only would fail, so the preview fails too.
UP_PRIVATE="$SB_TMP/upstream-private"
git clone -q -b main "$SB_TMP/remotes/private.git" "$UP_PRIVATE"
echo 'upstream note' > "$UP_PRIVATE/UPSTREAM.md"
git -C "$UP_PRIVATE" add -A && _sb_commit "$UP_PRIVATE" -m "upstream note"
git -C "$UP_PRIVATE" push -q
DIVERGED_OUT="$(sb_skillbox update --dry-run 2>&1)"; DIVERGED_RC=$?
sb_contains "diverged source reported as a failed update" "$DIVERGED_OUT" \
  "private: update failed: 1 commit(s) ahead and 1 behind origin/main; cannot fast-forward"
sb_eq "diverged source makes the dry run exit 1" "$DIVERGED_RC" "1"

sb_report
