#!/usr/bin/env bash
# Public-ready content gate: blocks employer traces, personal machine paths,
# internal infrastructure/tracker refs, em dashes in public docs, and broken
# local links in tracked files before merge.
# This gate file is excluded from pattern matching because it defines the patterns.
set -euo pipefail
cd "$(dirname "$0")/.."

offenders=0

while IFS= read -r -d '' file; do
  case "$file" in
    tests/test_public_ready.sh) continue ;;
  esac
  case "$file" in
    *.py|*.md|*.sh|*.txt|*.toml|*.json|*.yaml|*.yml|*.zsh|*.bash|*.js|*.ts|*.html|*.css|*.example) ;;
    *) continue ;;
  esac

  hits=$(grep -nEi \
    'sc-corp\.net|snapchat\.com|lkwan@snap|(^|@)[^@[:space:]]*\.snap([[:space:]]|$)|/Users/[A-Za-z0-9._-]+|/home/leokwan|Development/worktrees|Development/skillbox-sources|mac-studio|\.tail[0-9a-z]+\.ts\.net|firstbitelabs\.sentry\.io|linear\.app/firstbitelabs|captain sync\.sh|leo-overlay|\*-leo|"-leo"|'\''-leo'\''|\bFBL-[0-9]+\b' \
    "$file" | head -5 || true)
  if [ -n "$hits" ]; then
    printf 'LEAK [%s]:\n%s\n' "$file" "$hits" >&2
    offenders=$((offenders + 1))
  fi
done < <(git ls-files -z)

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
echo "public-ready gate: clean"
