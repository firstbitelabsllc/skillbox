<p align="center">
  <img src="docs/cover.png" width="1280" alt="Skillbox. One skill folder. Every agent runtime.">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-286477?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-18313a?style=flat-square" alt="Zero runtime dependencies">
  <img src="https://img.shields.io/badge/platforms-macOS%20%7C%20Linux-486169?style=flat-square" alt="macOS and Linux">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-286477?style=flat-square" alt="MIT License"></a>
</p>

# Skillbox

**One Git-backed skill folder, symlink-fanned into every AI coding-agent runtime.**

Skillbox maps priority-ordered local `SKILL.md` repositories into **Claude Code, Codex, Cursor, Antigravity, Grok, and Hermes** through one declarative manifest (`~/.skillbox/skills.toml`). Edit a skill once in Git; every runtime immediately reads the same inode, verified with fail-closed source preflight, kernel no-replace safety, and cross-runtime SHA-256 parity checks.

[Live overview](https://firstbitelabsllc.github.io/skillbox/) · [Command reference](docs/reference.md) · [Security model](SECURITY.md) · [Contributing](CONTRIBUTING.md)

---

## Why Skillbox instead of shell symlinks?

Hand-rolled symlink scripts break quietly as soon as you use more than two coding agents, share a team skills repo, or mix native plugins with local skills. Skillbox turns skill distribution into a deterministic, fail-closed local package manager in zero-dependency Python stdlib:

| Failure mode | Shell script / copy-paste | Skillbox |
| --- | --- | --- |
| Dirty or diverged Git clone | Syncs half-edited or unpushed skills across tools | **Fail-closed preflight** blocks `sync` on dirty, detached, worktree, ahead, behind, diverged, or no-upstream clones before touching a link |
| Concurrent edits clobbering a real directory | `rm -rf` or blind `unlink` deletes a raced file | **Cooperative `flock` + FD-anchored `renameatx_np` / `renameat2`** refuses to overwrite or delete real files and directories |
| Retired skill silently reloaded by a dot-folder scan | Parked links inside `~/.claude/skills` get rediscovered | **Out-of-root private recovery journals** (`0700` under `$SKILLBOX_STATE_DIR/recovery`) with rebased absolute links and `origin.json` receipts |
| Silent drift between tools | Claude reads v2 while Codex still reads v1 | **SHA-256 `SKILL.md` parity doctor** (`doctor --strict --json`) catches 19 distinct mount and source failure classes |
| Native plugin manager collisions | Clobbers marketplace-installed plugins on sync | Explicit top-level `external = [...]` boundaries and per-source `hosts = [...]` targeting |
| Accidental private skill leaks | Copying a folder into a shared repo ships private instructions | **`scrub` + `promote` guard** blocks `KEEP-PRIVATE`, `.keep-private`, and configurable private suffixes (`-private`, `-local`) |

## Architecture

```mermaid
flowchart LR
  subgraph Sources["Local Git Skill Sources (priority-ordered)"]
    S1["team (priority 1)"]
    S2["personal (priority 2)"]
    S3["solo (single_skill)"]
  end

  M["~/.skillbox/skills.toml<br/>roots, hosts, exclude, external, private_suffixes"]
  P["Fail-Closed Resolver & Preflight<br/>first-wins overlay + Git health check"]
  L["POSIX Atomic Linker<br/>flock + O_NOFOLLOW + renameatx_np / renameat2"]
  J["Private Recovery Root<br/>$SKILLBOX_STATE_DIR/recovery (0700)<br/>origin.json + raw-mount + mount"]

  subgraph Roots["6 Agent Runtime Roots"]
    R1["Claude Code (~/.claude/skills)"]
    R2["Codex (~/.agents/skills)"]
    R3["Cursor (~/.cursor/skills)"]
    R4["Antigravity (~/.gemini/config/skills)"]
    R5["Grok (~/.grok/skills)"]
    R6["Hermes (~/.hermes/skills)"]
  end

  S1 --> P
  S2 --> P
  S3 --> P
  M --> P
  P --> L
  L --> R1
  L --> R2
  L --> R3
  L --> R4
  L --> R5
  L --> R6
  L -. "retire" .-> J
```

## Quickstart (30 seconds)

Requires **Python 3.11+** on macOS or Linux. Zero third-party runtime dependencies.

### 1. Install

```sh
# Recommended: isolated CLI install with pipx
pipx install git+https://github.com/firstbitelabsllc/skillbox.git

# Or run directly without installing globally
uvx --from git+https://github.com/firstbitelabsllc/skillbox.git skillbox --help

# Or install from a local clone
pip install .
```

You can also symlink the standalone entry point directly from a checkout:

```sh
mkdir -p ~/.local/bin
ln -s "$PWD/bin/skillbox.py" ~/.local/bin/skillbox
export PATH="$HOME/.local/bin:$PATH"
```

### 2. Detect your runtimes and generate a manifest

```sh
skillbox init --dry-run                       # preview detected hosts and manifest
skillbox init --source ~/src/my-skills/skills # write ~/.skillbox/skills.toml
```

`--source` takes your skills folder or the repository root above it. `init` also creates any skills folder a detected runtime does not have yet. Use a Git clone with the skills committed: a local clone with no remote still links under `sync --no-pull`. The strict check in the next step also expects a branch that tracks an upstream, with everything committed and pushed.

### 3. Link and verify parity

```sh
skillbox sync --no-pull
skillbox status
skillbox doctor --strict --json
```

Example output:

```text
$ skillbox status
manifest: ~/.skillbox/skills.toml
roots:    6/6 present (claude, codex, cursor, antigravity, grok, hermes)
sources:  2 configured (team, personal)
skills:   18 installed
parity:   ok

$ skillbox doctor --strict
doctor: clean (18 skills across 6 runtimes)
```

## Try it in an isolated sandbox

Clone the repository and run the self-contained demo. It creates a temporary Git repository and three temporary runtime roots, proves all three read the exact same inode after one edit, passes `doctor --strict`, and removes the temporary workspace on exit.

```sh
git clone https://github.com/firstbitelabsllc/skillbox.git
cd skillbox
python3 examples/demo.py
```

## Supported runtimes

`skillbox init` automatically detects installed runtimes and writes only the roots present on your machine (falling back to `claude`, `codex`, and `cursor` on an empty home directory).

| Manifest key | Runtime | Default skill root |
| --- | --- | --- |
| `claude` | Claude Code | `~/.claude/skills` |
| `codex` | Codex | `~/.agents/skills` |
| `cursor` | Cursor | `~/.cursor/skills` |
| `antigravity` | Antigravity | `~/.gemini/config/skills` |
| `grok` | Grok CLI | `~/.grok/skills` |
| `hermes` | Hermes | `~/.hermes/skills` |

Use `hosts = ["cursor"]` on a `[sources.<id>]` entry to scope a source to specific runtimes, and top-level `external = ["plugin-name"]` to keep Skillbox out of links owned by a native plugin manager.

## Manifest overview

See [skills.toml.example](skills.toml.example) for a complete annotated configuration.

```toml
external = ["native-plugin-skill"]
private_suffixes = ["-private", "-local"]

[roots]
claude      = "~/.claude/skills"
codex       = "~/.agents/skills"
cursor      = "~/.cursor/skills"
antigravity = "~/.gemini/config/skills"
grok        = "~/.grok/skills"
hermes      = "~/.hermes/skills"

[sources.team]
path = "~/src/team-skills/skills"
priority = 1

[sources.personal]
path = "~/src/my-skills/skills"
priority = 2
```

## Command summary

| Command | Mode | Purpose |
| --- | --- | --- |
| `skillbox init [--dry-run] [--force] [--json] [--source PATH]` | Write / Preview | Auto-detect installed runtimes, create their missing skills folders, and generate `~/.skillbox/skills.toml` |
| `skillbox status [--json]` | Read-only | One-screen summary of roots, sources, installed count, and parity |
| `skillbox list` | Read-only | List installed skills alongside the source that actually backs each link |
| `skillbox sync [--no-pull]` | Mutating | Preflight Git sources, pull unless `--no-pull`, relink winners, prune dead links |
| `skillbox doctor [--strict] [--json]` | Read-only | Audit mount drift, SHA-256 parity, PATH shadows, and Git source health |
| `skillbox update [--dry-run]` | Network | Fast-forward Git sources, or fetch and diff incoming commits with `--dry-run` |
| `skillbox new <name> [--repo ID]` | Mutating | Scaffold a new `SKILL.md` in a source repo and mount it across target hosts |
| `skillbox add <name> [--source ID]` | Mutating | Symlink a single skill from a configured source |
| `skillbox rm <name>` | Mutating | Unlink a named skill across runtime roots without touching its source; a later `sync` can link it again unless its source excludes it |
| `skillbox retire <name> --source ID` | Mutating | Atomically park excluded mounts in an out-of-root recovery journal |
| `skillbox promote <name> --to ID\|org` | Mutating | Move a skill between source repos (reversible) or emit a draft org plugin PR |
| `skillbox scrub [<name>] [--to ID] [--dry-run] [--json]` | Read-only | Block private-boundary skills from leaking on `promote` |
| `skillbox source add\|rm ...` | Mutating | Register or remove a local source repository in the manifest; the next `sync` links an added one's skills, and a shared name goes to the lower priority number |
| `skillbox diff\|log <name>` | Read-only | Inspect a skill folder's uncommitted Git diff (new files included) or commit history |

Read [docs/reference.md](docs/reference.md) for full semantics, environment variables, and uninstall steps.

## Security and boundaries

- **Local sources only:** `[sources.*]` entries are local filesystem paths. Skillbox has no background daemon and no remote catalog installer.
- **Read before mounting:** Skillbox verifies symlink integrity and Git source health; it does not audit what a `SKILL.md` instructs an agent to do.
- **Non-destructive by default:** Existing real files and directories in runtime slots are refused and preserved. Only symlinks are replaceable.
- **PATH collision note:** An unrelated npm package also uses the name `skillbox`. When that one comes first on `PATH`, typing `skillbox` runs it instead, and this tool's `doctor --strict` reports `PATH-SHADOW`. Check with `command -v skillbox` and put the folder that holds this tool first on `PATH`.

See [SECURITY.md](SECURITY.md) for the full threat model and vulnerability reporting instructions.

## Development and tests

```sh
bash tests/run_all.sh             # full hermetic suite (shell + unit + scale + public-ready gate)
ruff check bin skillbox examples tests
python3 examples/demo.py
```

All tests isolate state via `SKILLBOX_MANIFEST` and `SKILLBOX_STATE_DIR` and never touch your real skill roots or manifest. See [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request, or [open an issue](https://github.com/firstbitelabsllc/skillbox/issues) with the command, output, and minimal reproducing manifest.
