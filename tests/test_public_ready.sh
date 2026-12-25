#!/usr/bin/env bash
# Public-ready content gate: blocks personal machine paths, private addresses,
# private names, em dashes in public docs, and broken local links in tracked
# files before merge.
#
# The private names are never written here. They come from
# $SKILLBOX_PRIVATE_NAMES or ~/.skillbox/private-names.txt, one extended regular
# expression per line. Without a list, the last line says they were not checked.
set -euo pipefail
cd "$(dirname "$0")/.."

offenders=0

# search <git grep arguments>: matches in tracked text files, this one included.
# A pattern that cannot be read stops the gate instead of passing it.
search() {
  local rc=0
  git grep -nIE "$@" || rc=$?
  [ "$rc" -le 1 ] || { echo "public-ready gate: could not search, stopping" >&2; return 2; }
}

shapes=$(search -i \
  -e '/Users/[A-Za-z0-9._-]+' \
  -e '/home/[A-Za-z0-9._-]+' \
  -e '\.tail[0-9a-z]+\.ts\.net' \
  -e '[a-z0-9-]+\.sentry\.io' \
  -e 'linear\.app/[a-z0-9-]+' \
  -e '(^|[^A-Za-z0-9])FBL-[0-9]+')
emails=$(search -o -e '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' |
  { grep -vE ':(git@github\.com|[^:]*@example\.(com|net|org))$' || true; })
for hits in "$shapes" "$emails"; do
  if [ -n "$hits" ]; then
    printf 'LEAK:\n%s\n' "$hits" >&2
    offenders=$((offenders + 1))
  fi
done

list="${SKILLBOX_PRIVATE_NAMES:-}"
if [ -z "$list" ] && [ -e "$HOME/.skillbox/private-names.txt" ]; then
  list=$(cat "$HOME/.skillbox/private-names.txt")
fi
# An empty line would match everything, so drop blanks and comments.
list=$(printf '%s\n' "$list" | { grep -vE '^[[:space:]]*(#|$)' || true; })
names_note=" (private names NOT checked: no list)"
if [ -n "$list" ]; then
  names_note=""
  # Say where, not what: this output can end up in a public log. Git repeats a
  # pattern it cannot read in its error, so that is hidden too.
  hits=$(search -i -f <(printf '%s\n' "$list") 2>/dev/null | cut -d: -f1,2) || {
    echo "public-ready gate: a private pattern cannot be read, stopping" >&2
    exit 2
  }
  if [ -n "$hits" ]; then
    printf 'PRIVATE NAME at:\n%s\n' "$hits" >&2
    offenders=$((offenders + 1))
  fi
fi

# Public docs and examples must contain zero em dashes.
for doc in README.md SECURITY.md CONTRIBUTING.md docs/reference.md docs/index.html skills.toml.example; do
  if [ -f "$doc" ] && grep -n '—' "$doc" >/dev/null 2>&1; then
    printf 'EM-DASH [%s]:\n' "$doc" >&2
    grep -n '—' "$doc" | head -5 >&2
    offenders=$((offenders + 1))
  fi
done

# Verify every local asset or doc link in README.md and docs/index.html exists.
python3 - <<'PY' || offenders=$((offenders + 1))
import re
import sys
from pathlib import Path

bad = []

def check_links(file_path: Path, base_dir: Path, patterns: list[str]) -> None:
    text = file_path.read_text(encoding="utf-8")
    for pattern in patterns:
        for match in re.findall(pattern, text):
            target = match.split("#", 1)[0].split("?", 1)[0].strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "data:")):
                continue
            resolved = (base_dir / target).resolve()
            if not resolved.exists():
                bad.append(f"{file_path}: missing local target {target!r}")

check_links(
    Path("README.md"),
    Path("."),
    [r'!\[[^\]]*\]\(([^)]+)\)', r'\[[^\]]+\]\(([^)]+)\)', r'\b(?:src|href)="([^"]+)"'],
)
check_links(
    Path("docs/index.html"),
    Path("docs"),
    [r'\b(?:src|href)="([^"]+)"'],
)

if bad:
    for item in bad:
        print(f"BROKEN-LINK: {item}", file=sys.stderr)
    sys.exit(1)
PY

if [ "$offenders" -gt 0 ]; then
  echo "public-ready gate: $offenders check(s) failed" >&2
  exit 1
fi
echo "public-ready gate: clean$names_note"
