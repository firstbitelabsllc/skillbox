#!/usr/bin/env bash
# Public-ready content gate: blocks personal machine paths, private addresses,
# private names, em dashes in public docs, and broken local links in tracked
# files before merge.
#
# The private names are never written here. They come from
# $SKILLBOX_PRIVATE_NAMES or ~/.skillbox/private-names.txt, one extended regular
# expression per line, without backslash codes such as \b. Without a list the
# gate fails, unless SKILLBOX_PRIVATE_NAMES_OPTIONAL=1 (CI and outside
# contributors), and then the last line says the names were not checked.
set -euo pipefail
cd "$(dirname "$0")/.."

offenders=0

# search <git grep arguments>: matches in tracked text files, this one included.
# A pattern that cannot be read stops the gate instead of passing it.
search() {
  local rc=0
  git grep --no-color -nE "$@" || rc=$?
  [ "$rc" -le 1 ] || { echo "public-ready gate: could not search, stopping" >&2; return 2; }
}

shapes=$(search -I -i \
  -e '/Users/[A-Za-z0-9._-]+' \
  -e '/home/[A-Za-z0-9._-]+' \
  -e '\.tail[0-9a-z]+\.ts\.net' \
  -e '[a-z0-9-]+\.sentry\.io' \
  -e 'linear\.app/[a-z0-9-]+' \
  -e '(^|[^A-Za-z0-9])FBL-[0-9]+')
emails=$(search -I -o -e '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' |
  { grep -vE ':(git@github\.com|[^:]*@example\.(com|net|org))$' || true; })
for hits in "$shapes" "$emails"; do
  if [ -n "$hits" ]; then
    printf 'LEAK:\n%s\n' "$hits" >&2
    offenders=$((offenders + 1))
  fi
done

# An empty line would match everything, so drop blanks and comments.
words() { grep -vE '^[[:space:]]*(#|$)' || true; }
list=$(printf '%s\n' "${SKILLBOX_PRIVATE_NAMES:-}" | words)
file="$HOME/.skillbox/private-names.txt"
if [ -z "$list" ] && { [ -e "$file" ] || [ -L "$file" ]; }; then
  # A list that cannot be read, or is not plain text, must not look empty.
  if [ ! -f "$file" ] || [ ! -r "$file" ] ||
    [ "$(wc -c <"$file")" -ne "$(LC_ALL=C tr -d '\000' <"$file" | wc -c)" ]; then
    echo "public-ready gate: private-names.txt is not a readable plain text file, stopping" >&2
    exit 2
  fi
  list=$(words <"$file")
fi
names_note=""
if [ -z "$list" ]; then
  names_note=" (private names NOT checked: no list)"
  if [ "${SKILLBOX_PRIVATE_NAMES_OPTIONAL:-}" != 1 ]; then
    echo "public-ready gate: no private word list; add one, or set SKILLBOX_PRIVATE_NAMES_OPTIONAL=1" >&2
    offenders=$((offenders + 1))
  fi
elif sed 's#\\[].[\(){}*+?|^$/-]##g' <<<"$list" | grep '\\' >/dev/null; then
  # Only escaped punctuation means the same everywhere. Other codes can read as
  # plain characters and find nothing.
  echo "public-ready gate: a private pattern uses a backslash code, stopping" >&2
  exit 2
else
  # Say where, not what: this output can end up in a public log. Git repeats a
  # pattern it cannot read in its error, so that is hidden too. Binary files are
  # searched as well, and twice: byte by byte, because a UTF-8 search gives up on
  # a line with other bytes, and in the usual locale for accented letters.
  hits=$({ search -i -f <(printf '%s\n' "$list") &&
    LC_ALL=C search -i -f <(printf '%s\n' "$list"); } 2>/dev/null |
    LC_ALL=C cut -d: -f1,2 | LC_ALL=C sort -u) || {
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

# Verify every local asset or doc link in public docs stays inside the repo and exists.
python3 - <<'PY' || offenders=$((offenders + 1))
import re
import sys
from pathlib import Path

repo_root = Path(".").resolve()
bad = []
md_patterns = [
    r'!\[[^\]]*\]\(([^)]+)\)',
    r'\[[^\]]+\]\(([^)]+)\)',
    r'\b(?:src|href)="([^"]+)"',
]

def normalize_target(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        target = target[1:target.index(">")].strip()
    elif " " in target:
        target = target.split(None, 1)[0]
    return target.split("#", 1)[0].split("?", 1)[0].strip()

def check_links(file_path: Path, base_dir: Path, patterns: list[str]) -> None:
    if not file_path.exists():
        if file_path in (Path("README.md"), Path("docs/index.html")):
            bad.append(f"missing required document: {file_path}")
        return
    text = file_path.read_text(encoding="utf-8")
    for pattern in patterns:
        for match in re.findall(pattern, text):
            target = normalize_target(match)
            if not target or target.startswith(("http://", "https://", "mailto:", "data:")):
                continue
            if target.startswith("/"):
                bad.append(f"{file_path}: local target escapes repository {target!r}")
                continue
            resolved = (base_dir / target).resolve()
            if not resolved.is_relative_to(repo_root):
                bad.append(f"{file_path}: local target escapes repository {target!r}")
                continue
            if not resolved.exists():
                bad.append(f"{file_path}: missing local target {target!r}")

for doc, base in (
    (Path("README.md"), Path(".")),
    (Path("CONTRIBUTING.md"), Path(".")),
    (Path("SECURITY.md"), Path(".")),
    (Path("docs/reference.md"), Path("docs")),
):
    check_links(doc, base, md_patterns)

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
