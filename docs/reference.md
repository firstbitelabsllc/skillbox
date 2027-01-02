# Skillbox Reference

[Back to README](../README.md)

## Commands

```text
skillbox init [--dry-run] [--force] [--json] [--source PATH]
                                    detect installed agent roots, create their missing skills folders
                                    and write ~/.skillbox/skills.toml
skillbox status [--json]            read-only summary of roots, sources, skill count, and parity health
skillbox list                       installed skills and the source repo each link resolves from
skillbox new <name> [--repo ID]     scaffold a new skill and link it into target runtimes
skillbox add <name> [--source ID]   link an existing source skill into target runtimes
skillbox rm <name>                  unlink symlinks in named runtime slots; leave the source untouched;
                                    a later sync can link it again unless every source that has it
                                    excludes it
skillbox retire <name> --source ID  atomically park globally or host-excluded mounts outside runtime roots
skillbox promote <name> --to ID     move a skill to another source repo and relink (reversible)
skillbox promote <name> --to org    emit a plugin manifest and print a DRAFT PR command (never sends)
skillbox scrub [<name>] [--to ID] [--dry-run] [--json]
                                    audit private-boundary skills that would leak on promote
skillbox source add <id> <path> [--priority N]
                                    register a local source repo (lowest precedence by default);
                                    the next sync links its skills; a shared name goes to the
                                    lower priority number
skillbox source rm <id>             remove a source block from the manifest (preserves mounts and comments)
skillbox diff <name>                show uncommitted Git diff for the skill folder, new files included
skillbox log <name>                 show recent Git commit history for the skill folder
skillbox doctor [--json] [--strict] check mount parity and Git source health; strict refuses warnings too
skillbox sync [--no-pull]           pull Git sources unless --no-pull, preflight health, relink, and prune
skillbox update [--dry-run]         pull Git sources; --dry-run fetches and previews incoming commits and files
skillbox --version                  print CLI version without reading a manifest
skillbox --help | <cmd> --help      print usage without reading a manifest or acquiring a lock
```

Options may come before or after the names. An unknown option, an extra word, a missing name or an option that takes a value given twice is refused before the manifest is read or the mutation lock is taken.

## First run

- **Folders:** `init` creates every skills folder it writes into `[roots]` (for example `~/.claude/skills` when only `~/.claude` exists). `init --dry-run` prints the manifest and lists those folders as comments, and changes nothing.
- **Source:** `--source` takes a folder of skills or a repository root that contains `skills/`. An empty folder is accepted, and `init` says that it found no skills there. A badly named skill folder stops `init` before it writes, and so does a value that starts with `-` (write `./-name` for such a folder).
- **Existing manifest:** `init` refuses to replace one. `init --force` first copies it to `$SKILLBOX_STATE_DIR` as `skills.toml.bak1`, `skills.toml.bak2` and so on, readable only by you. A manifest that is a symlink stays a symlink, and the file it points to gets the new text. It refuses the same links as `source add` and `source rm`, such as one that leads out of your home folder from inside it.
- **Afterwards:** `sync` creates no skills folders. When it runs, it names every configured skills folder that is missing and every slot where a real file or folder is in the way.

## Source precedence and sharing model

A skill's sharing tier is simply **which source repository holds the folder**, shown in every `list` row (for example `deploy  team`).

- **First-wins overlay:** Sources are ordered by ascending `priority` (lower number wins name collisions). A lower-priority source still contributes every skill name not defined by a higher-priority source.
- **Explicit creation and promotion:** `new` writes into `$SKILLBOX_DEFAULT_SOURCE` (default `personal`). `promote <name> --to <id>` is the single deliberate sharing command; it moves the folder between repos, relinks every target runtime, and prints the exact reverse command. It never auto-commits either Git repository.
- **What `sync` links:** every skill in every source, minus `exclude`, `external` and names a higher-priority source already provides. `add` links one skill right away. A later `sync` can undo `rm`; to keep a skill out, list it in `exclude` in every source that has it.
- **Single-skill sources:** Set `single_skill = "<name>"` on a source whose repository root directly contains `SKILL.md`.

## Host scoping and native plugin coexistence

- **Per-source host targeting:** Set `hosts = ["cursor"]` in `[sources.<id>]` to mount that source only in the listed `[roots]` keys. Host names must be distinct existing `[roots]` entries; an empty list is rejected. Omitting `hosts` targets every configured root.
- **Native plugin boundaries:** Set top-level `external = ["plugin-skill"]` above `[roots]` for links owned by another installer (such as a native plugin manager). `sync` skips those names even if a local source also ships them, `prune` never deletes them, `retire` refuses them, and `doctor` ignores them.
- **Symlink replacement contract:** Skillbox keeps no separate symlink provenance database. `add` and `sync` replace any symlink in a configured `<root>/<name>` slot whose target differs from the resolved winner, and `rm` unlinks any symlink in that slot. A real file or directory is always refused and left untouched.
- **Safe dangling-link pruning:** `sync` prunes a dangling symlink only when its target falls inside a configured source for that host and that source's root directory currently exists. Unrelated dangling symlinks or links into a transiently unmounted source are preserved.

## Fail-closed Git preflight and doctor diagnostics

`update` and the default `sync` run `git pull --ff-only` against each distinct Git checkout. `update --dry-run` runs `git fetch` to preview incoming commits and changed files without modifying the working tree. Use `sync --no-pull` for a local-only relink and prune pass.

Before `sync` migrates recovery journals, relinks, or prunes, it checks every declared Git source and re-checks after computing the mount plan. A refusal says what stopped it. Plain non-Git folders remain usable for local experiments; `doctor --strict` flags them as `SOURCE-NOT-GIT`.

| Diagnostic kind | Default `doctor` | `doctor --strict` | Meaning |
| --- | --- | --- | --- |
| `BROKEN` | Blocking | Blocking | Dangling symlink in a runtime root |
| `MISSING` | Blocking | Blocking | Installed skill is absent from one or more target runtimes |
| `DRIFTED` | Blocking | Blocking | Symlink target disagrees with the winning source or targets an excluded host |
| `MISSING-ROOT` | Blocking | Blocking | Configured `[roots]` directory does not exist |
| `PARITY` | Blocking | Blocking | `SKILL.md` SHA-256 differs across mounted runtimes |
| `OCCUPIED` | Blocking | Blocking | Real file or directory blocks a skill mount |
| `LEGACY-RECOVERY` | Blocking | Blocking | Legacy in-root recovery directory remains; run `skillbox sync --no-pull` |
| `UNMANAGED` | Informational | Blocking | Symlink in a runtime root is not owned by any source or `external` |
| `SHADOWED` | Informational | Blocking | Multiple sources define the same skill name |
| `PATH-SHADOW` | Informational | Blocking | Typing `skillbox` starts a different program, because that one comes first on `PATH`. A wrapper script that starts Skillbox, such as a pyenv shim, is reported too |
| `SOURCE-MISSING` | Blocking | Blocking | Configured source path does not exist or is not a directory |
| `SOURCE-NOT-GIT` | Informational | Blocking | Source path is not inside a Git clone |
| `SOURCE-DIRTY` | Informational | Blocking | Git source has uncommitted or untracked changes |
| `SOURCE-DETACHED` | Informational | Blocking | Git source is on a detached `HEAD` |
| `SOURCE-WORKTREE` | Informational | Blocking | Git source is a linked worktree rather than a normal clone |
| `SOURCE-NO-UPSTREAM` | Informational | Blocking | Git branch has no tracking upstream configured. `sync --no-pull` still links a clean local clone; `sync` with pull and `doctor --strict` refuse it |
| `SOURCE-AHEAD` | Informational | Blocking | Local branch has unpushed commits ahead of upstream |
| `SOURCE-BEHIND` | Informational | Blocking | Local branch is behind its upstream ref |
| `SOURCE-DIVERGED` | Informational | Blocking | Local branch is both ahead of and behind upstream |

`doctor` source checks are completely read-only and offline, comparing `HEAD` against the local remote-tracking ref. Run `skillbox update --dry-run` first when you need a fresh network observation.

## Atomic retirement and out-of-root recovery journals

To retire a skill alias without deleting its source directory:

1. Add `exclude = ["old-alias"]` to `[sources.<id>]` (or narrow `hosts = [...]`).
2. Run `skillbox retire old-alias --source <id>`.
3. Run `skillbox sync --no-pull` and `skillbox doctor --strict`.

Safety guarantees enforced by `retire` and mutating commands:

- **Cooperative locking:** Every mutating command acquires an exclusive non-blocking `flock` on `$SKILLBOX_STATE_DIR/.skillbox-mutation.lock` (`O_NOFOLLOW | O_CLOEXEC`, `0600`) before reading the manifest, serializing concurrent Skillbox invocations.
- **Strict ownership preflight:** `retire` parks only symlinks that resolve to the exact named source leaf. It refuses `external` names, real files or directories, foreign symlinks, or any active source that could repopulate a retiring root on `sync`. Aliased runtime roots pointing to the same physical directory are parked once.
- **Kernel no-replace moves:** Runtime slot removal and retirement use directory file descriptors (`O_DIRECTORY | O_NOFOLLOW`) with macOS `renameatx_np(RENAME_EXCL)` or Linux `renameat2(RENAME_NOREPLACE)`. A non-cooperating process racing a slot with a real file or directory is captured and preserved rather than overwritten or deleted.
- **Out-of-root recovery root:** Retired links are moved to private `0700` journals under `$SKILLBOX_STATE_DIR/recovery` (typically `~/.skillbox/recovery`). Skillbox verifies the recovery root sits strictly outside every configured runtime root so recursive compatibility loaders cannot rediscover parked `SKILL.md` files.
- **Relative symlink rebasing and receipts:** Each journal stores `origin.json` (original slot and raw target). If a retired symlink had a relative target, the original spelling is preserved as `raw-mount` and `mount` is rewritten to the verified absolute target.
- **Legacy migration:** `sync --no-pull` relocates legacy v1.0.0 in-root recovery journals into `$SKILLBOX_STATE_DIR/recovery`, refusing if verification fails.

## Private-boundary scrub and org marketplace off-ramp

Before a skill moves to another source or emits an org plugin manifest, `scrub` checks three boundary markers:

1. **Content markers in `SKILL.md`:** `KEEP-PRIVATE`, `keep-private: true`, or `visibility: private` (case-insensitive).
2. **Marker file:** `.keep-private` inside the skill folder.
3. **Private name suffixes:** Configured via top-level `private_suffixes = [...]` in `skills.toml` or `$SKILLBOX_PRIVATE_SUFFIXES` (comma-separated). Defaults to `["-private", "-local"]`.

`skillbox scrub` prints every matching skill and path, exiting `1` unless `--dry-run` is passed. `skillbox promote` refuses any blocked skill.

`skillbox promote <name> --to org` writes `.claude-plugin/plugin.json` into the skill folder (preserving an existing version if present) and prints the `marketplace.json` snippet plus a `gh pr create --draft` command for `$SKILLBOX_ORG_REPO`. Skillbox never opens, pushes, or publishes that pull request.

## Runtime roots

| Root | Runtime |
| --- | --- |
| `~/.claude/skills` | Claude Code |
| `~/.agents/skills` | Codex canonical skill directory |
| `~/.cursor/skills` | Cursor |
| `~/.gemini/config/skills` | Antigravity |
| `~/.grok/skills` | Grok CLI |
| `~/.hermes/skills` | Hermes |
| `~/.codex/skills` | Optional legacy compatibility directory (not scanned by Codex) |

## Environment variables

| Env var | Purpose |
| --- | --- |
| `SKILLBOX_MANIFEST` | Path to the manifest (default `~/.skillbox/skills.toml`) |
| `SKILLBOX_STATE_DIR` | Lock and recovery directory (default: manifest parent directory); set this when reading a manifest from a version-controlled repository |
| `SKILLBOX_DEFAULT_SOURCE` | Default source ID for `skillbox new` (default `personal`) |
| `SKILLBOX_PRIVATE_SUFFIXES` | Comma-separated private skill suffixes overriding manifest `private_suffixes` (default `-private,-local`) |
| `SKILLBOX_ORG_REPO` | `owner/repo` of your Claude Code plugin marketplace for `promote --to org` |

See [skills.toml.example](../skills.toml.example) for the complete manifest layout.

## Uninstall

Unmounting removes only symlinks from runtime roots. Source skill folders and Git repositories are never deleted.

```sh
# 1. Unmount skills from runtime roots (optional)
skillbox list
skillbox rm <name>

# 2. Remove the CLI package or symlink and optional config
pipx uninstall skillbox 2>/dev/null || pip uninstall -y skillbox 2>/dev/null || true
readlink ~/.local/bin/skillbox
test -L ~/.local/bin/skillbox && rm ~/.local/bin/skillbox
rm -f ~/.skillbox/skills.toml
rmdir ~/.skillbox 2>/dev/null || true
```
