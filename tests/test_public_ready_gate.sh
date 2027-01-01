#!/usr/bin/env bash
# The public-ready gate must fail on a planted leak, and never print a private name.
# Everything here is made up, and each planted text is split so this file stays clean.
set -uo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
tmp="$(mktemp -d "${TMPDIR:-/tmp}/skillbox-gate.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT
unset SKILLBOX_PRIVATE_NAMES
export SKILLBOX_PRIVATE_NAMES_OPTIONAL=1
export HOME="$tmp/home"
fails=0

fresh() {
  rm -rf "$tmp/repo" "$HOME"
  mkdir -p "$tmp/repo/tests" "$tmp/repo/docs" "$HOME/.skillbox"
  cp "$here/test_public_ready.sh" "$tmp/repo/tests/"
  echo "# Demo" >"$tmp/repo/README.md"
  echo "<p>Demo</p>" >"$tmp/repo/docs/index.html"
  git -C "$tmp/repo" init -q
}

# check <label> <pass|fail> <text the output must contain>
check() {
  git -C "$tmp/repo" add -A
  out=$(bash "$tmp/repo/tests/test_public_ready.sh" 2>&1) && got=pass || got=fail
  if [ "$got" = "$2" ] && [[ "$out" == *"$3"* ]]; then
    echo "ok   $1"
  else
    echo "FAIL $1: wanted $2 with '$3', got $got: $out"
    fails=$((fails + 1))
  fi
}

# hidden <label>: the last output must not repeat the private pattern
hidden() {
  if [[ "$out" == *"$SKILLBOX_PRIVATE_NAMES"* ]]; then
    echo "FAIL the output shows $1"
    fails=$((fails + 1))
  else
    echo "ok   keeps $1 out of the output"
  fi
}

fresh
check "clean without a list when that is allowed, and says so" pass "private names NOT checked"
unset SKILLBOX_PRIVATE_NAMES_OPTIONAL
check "stops without a list" fail "no private word list"
export SKILLBOX_PRIVATE_NAMES_OPTIONAL=1

for planted in "/Us""ers/someone/x" "/ho""me/someone/x" "box.tail""12ab.ts.net" \
  "acme.sen""try.io" "linear.a""pp/acme" "FB""L-12" "someone@""corp.net"; do
  fresh
  echo "see $planted" >"$tmp/repo/notes.md"
  check "finds $planted" fail "notes.md:1"
done

fresh
echo "git@github.com:a/b.git and me@example.com" >"$tmp/repo/notes.md"
check "allows example addresses" pass "clean"

fresh
echo "ask zeb""racorp" >"$tmp/repo/notes.md"
export SKILLBOX_PRIVATE_NAMES="zeb""racorp"
check "finds a name from the variable" fail "notes.md:1"
hidden "a found name"

fresh
echo "# zeb""racorp" >>"$tmp/repo/tests/test_public_ready.sh"
check "finds a name in the gate itself" fail "tests/test_public_ready.sh:"

fresh
export SKILLBOX_PRIVATE_NAMES="zeb(racorp"
check "stops on a pattern it cannot read" fail "cannot be read"
hidden "a pattern it cannot read"
unset SKILLBOX_PRIVATE_NAMES

fresh
printf '# comment\n\nzeb''racorp\n' >"$HOME/.skillbox/private-names.txt"
check "blank lines and comments match nothing" pass "clean"
echo "ask Zeb""racorp" >"$tmp/repo/LICENSE"
check "finds a name from the file, in any case and any text file" fail "LICENSE:1"

export SKILLBOX_PRIVATE_NAMES="# only a comment"
check "a variable with no words does not hide the file" fail "LICENSE:1"
unset SKILLBOX_PRIVATE_NAMES

fresh
printf 'a\0ask zeb''racorp\n' >"$tmp/repo/blob.bin"
printf 'zeb''racorp\n' >"$HOME/.skillbox/private-names.txt"
check "finds a name in a binary file" fail "blob.bin"

fresh
printf '\\bzeb''racorp\\b\n' >"$HOME/.skillbox/private-names.txt"
check "stops on a backslash code" fail "backslash code"

fresh
ln -s "$tmp/gone" "$HOME/.skillbox/private-names.txt"
check "stops on a list that is a broken link" fail "private-names.txt"

fresh
git -C "$tmp/repo" config color.grep always
echo "git@github.com:a/b.git" >"$tmp/repo/notes.md"
check "allows example addresses with colour forced on" pass "clean"

fresh
printf 'a\0zeb''racorp \377\376\n' >"$tmp/repo/blob.bin"
printf 'zeb''ra[- ]?corp\n' >"$HOME/.skillbox/private-names.txt"
check "finds a pattern among bytes that are not text" fail "blob.bin"

fresh
printf 'caf\303\211 zeb''racorp\n' >"$tmp/repo/notes.md"
printf 'caf\303\251 zeb''racorp\n' >"$HOME/.skillbox/private-names.txt"
LC_ALL=en_US.UTF-8 check "ignores case in accented letters" fail "notes.md:1"

fresh
mkdir "$HOME/.skillbox/private-names.txt"
check "stops on a list that is a folder" fail "not a readable plain text file"

fresh
printf 'z\0e\0b\0\n\0' >"$HOME/.skillbox/private-names.txt"
check "stops on a list that is not plain text" fail "not a readable plain text file"

fresh
printf '\\`zeb''racorp\\'"'"'\n' >"$HOME/.skillbox/private-names.txt"
check "stops on a buffer anchor" fail "backslash code"

fresh
printf 'zeb''ra\\.corp\n' >"$HOME/.skillbox/private-names.txt"
echo "ask zeb""ra.corp" >"$tmp/repo/notes.md"
check "reads an escaped dot" fail "notes.md:1"

fresh
echo "[host](/etc/hosts)" >"$tmp/repo/README.md"
check "rejects absolute path escaping the repository" fail "escapes repository"

fresh
echo "secret" >"$tmp/outside.txt"
echo "[outside](../outside.txt)" >"$tmp/repo/README.md"
check "rejects parent traversal escaping the repository" fail "escapes repository"
rm -f "$tmp/outside.txt"

fresh
echo "[missing](../nope.md)" >"$tmp/repo/docs/reference.md"
check "finds broken local link in docs/reference.md" fail "missing local target"

fresh
echo "[readme](../README.md \"Main readme\")" >"$tmp/repo/docs/reference.md"
check "allows valid relative link with title in docs/reference.md" pass "clean"

for doc in README.md docs/index.html; do
  fresh
  rm "$tmp/repo/$doc"
  check "requires $doc" fail "missing required document: $doc"
done

[ "$fails" -eq 0 ] && echo "public-ready gate test: ok"
exit "$((fails > 0))"
