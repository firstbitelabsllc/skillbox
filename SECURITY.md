# Security

Skillbox is a local package manager for AI-agent skill folders. Sources are paths already on your machine. It has no background fetcher or remote-catalog install path, though the explicit `update` and default `sync` commands do contact configured Git remotes.

## Symlinks and path traversal

- Skill names are restricted to a single safe path segment: letters, digits, `.`, `_`, and `-` up to 64 characters. Names containing `/`, `..`, or absolute paths are refused by `require_name`.
- Mounts are absolute symlinks from each configured runtime root leaf to the resolved source directory. Skillbox maintains no separate provenance database: `add` and `sync` replace any differing symlink in a configured `<root>/<name>` slot, and `rm` unlinks any symlink in that slot.
- Real files and directories are never replaced or deleted. Runtime slot removal and retirement use directory file descriptors (`O_DIRECTORY | O_NOFOLLOW`) with macOS `renameatx_np(RENAME_EXCL)` or Linux `renameat2(RENAME_NOREPLACE)` to prevent TOCTOU clobbering by concurrent writers.
- `sync` prunes a dangling symlink only when its target is inside a configured source for that host and that source's root directory currently exists. Unrelated dangling links are preserved, and source skill folders are never deleted by mount or unmount commands.

## Cooperative locking and recovery isolation

- Mutating commands acquire a private `0600` non-blocking `flock` at `$SKILLBOX_STATE_DIR/.skillbox-mutation.lock` (`O_NOFOLLOW | O_CLOEXEC`) before reading the manifest.
- `skillbox retire` parks excluded symlinks in private `0700` journals under `$SKILLBOX_STATE_DIR/recovery` and refuses to run if that directory sits inside any configured runtime root. This prevents recursive loaders from rediscovering retired skills.

## Local manifests

- The default manifest is `~/.skillbox/skills.toml` (overridable via `$SKILLBOX_MANIFEST`).
- `[sources.*]` entries are **local filesystem paths** only and must be absolute after `~` expansion. Relative paths are refused.
- Malformed or missing manifests fail closed before fleet commands run. `--version` and `--help` do not read a manifest or acquire a lock.

## Network and source trust

- `update` and default `sync` run `git pull --ff-only` for each distinct Git checkout.
- `update --dry-run` runs `git fetch` to inspect incoming commits without modifying the working tree.
- `sync --no-pull` is strictly local and refuses declared Git sources that are missing, dirty, detached, linked worktrees, ahead, behind, diverged, or missing an upstream.
- Mounted skills become immediately visible to configured agent runtimes. Review every local source and its Git remote before mounting or updating it.

## Private-boundary scrub

Before a skill moves between repositories or prepares an org plugin manifest, Skillbox blocks private-boundary leaks:

| Marker | Meaning |
| --- | --- |
| `KEEP-PRIVATE`, `keep-private: true`, or `visibility: private` in `SKILL.md` | Must not promote to another source or org marketplace |
| `.keep-private` file in the skill folder | Same |
| Configured private suffix (`private_suffixes` in `skills.toml` or `$SKILLBOX_PRIVATE_SUFFIXES`; defaults to `-private`, `-local`) | Private overlay naming boundary |

- `skillbox scrub` lists would-leak skills and file paths; without `--dry-run` it exits `1` when findings exist.
- `skillbox promote <name> --to <source-id>` and `promote <name> --to org` refuse any private-boundary skill.
- `promote --to org` only writes a local `.claude-plugin/plugin.json` and prints a draft PR command; it never pushes or opens a pull request.

## Supported versions

Security fixes apply to the latest `1.x` release on `main`.

## Reporting vulnerabilities

If you find a mount, path-traversal, race-condition, network, or private-boundary security bug, report it privately via GitHub Security Advisories: <https://github.com/firstbitelabsllc/skillbox/security/advisories/new>.

For non-security bugs, open a standard issue at <https://github.com/firstbitelabsllc/skillbox/issues>. Do not attach private skill contents or local machine paths in public reports.
