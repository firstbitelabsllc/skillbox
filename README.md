<img src="docs/cover.png" width="1280" alt="Skillbox. One skill folder. Every tool.">

# Skillbox

**One skill folder. Every tool.**

Link your skills into Claude Code, Codex, Cursor, Antigravity, Grok, and Hermes.
Edit the source once. Each tool reads the same files.

![A native Claude Code session demonstrating Skillbox in isolated folders](docs/skillbox-agent-demo.png)

[Watch the Claude Code demo](docs/skillbox-agent-demo.mp4) · [Command reference](docs/reference.md) · [MIT license](LICENSE)

## See it with your coding agent

Clone Skillbox into a disposable workspace, open that workspace in Claude Code
or Codex, and give it this prompt:

> Show me how Skillbox shares one skill with Claude Code and Codex. Use isolated
> example folders, edit the source, and prove both tools see the change.

The useful proof is concrete: one source `SKILL.md`, links in temporary Claude
Code and Codex skill folders, then one source edit visible through both links.
Keep the manifest and state directory inside the example folder via
`SKILLBOX_MANIFEST` and `SKILLBOX_STATE_DIR`; this leaves your installed skills
and configuration untouched. Skillbox creates the links. It does not start or
configure either coding agent.

## Preview the linking behavior

Python 3.11 or later, on macOS or Linux.

```sh
git clone https://github.com/firstbitelabsllc/skillbox.git
cd skillbox
python3 examples/demo.py
```

This local preview creates one skill and links it into two temporary folders.
It checks that both links read the same file, edits that file, and checks that
both see the new instruction. The temporary folders are removed when it
finishes. `SOURCE-NOT-GIT` is expected because its temporary source is a plain
folder; use a Git clone for skills you want to version and share.

For the full command reference, read [docs/reference.md](docs/reference.md).

## Install and initialize

Install with `pipx`, `uvx`, or `pip` (Python 3.11+ stdlib only, zero runtime
dependencies):

```sh
pipx install git+https://github.com/firstbitelabsllc/skillbox.git
# or run without installing globally:
uvx --from git+https://github.com/firstbitelabsllc/skillbox.git skillbox --help
# or install from a local clone:
pip install .
```

You can also symlink `bin/skillbox.py` directly from a local clone:

```sh
mkdir -p ~/.local/bin
ln -s "$PWD/bin/skillbox.py" ~/.local/bin/skillbox
export PATH="$HOME/.local/bin:$PATH"
```

Auto-detect your installed agent skill roots (`claude`, `codex`, `cursor`,
`antigravity`, `grok`, `hermes`) and generate `~/.skillbox/skills.toml`:

```sh
skillbox init --dry-run                       # preview detected roots and manifest
skillbox init --source ~/src/my-skills/skills # write ~/.skillbox/skills.toml
```

Or create `~/.skillbox/skills.toml` manually with the folders you use:

```toml
[roots]
claude = "~/.claude/skills"
codex = "~/.agents/skills"
cursor = "~/.cursor/skills"
antigravity = "~/.gemini/config/skills"
grok = "~/.grok/skills"
hermes = "~/.hermes/skills"

[sources.personal]
path = "~/src/my-skills/skills"
priority = 1
```

Point `path` at your existing source folder. It should contain one directory
per skill, each with a `SKILL.md`. Then link and check:

```sh
skillbox sync --no-pull
skillbox doctor --strict --json
```

Read the source before mounting it. Skillbox checks links and source health;
it does not vet what a skill tells an agent to do. Existing real folders are
preserved, but symlinks in configured skill slots may be replaced.
`sync --no-pull` checks declared Git source health before changing links; if a
clone has uncommitted work or differs from its upstream, reconcile it first.
Plain non-Git folders still work for this local setup; `doctor --strict` is the
clean, branch-backed production check.

## Everyday commands

```sh
skillbox init --dry-run              # preview detected hosts and starter manifest
skillbox status --json               # read-only summary of roots, skills, and parity
skillbox new explain --repo personal # create a skill and link it
skillbox list                        # show skills and their source
skillbox doctor --strict --json      # check links and source health
skillbox update --dry-run            # fetch and preview source changes
```

An npm package also uses the name `skillbox`. If the command looks different,
check `command -v skillbox` and put `~/.local/bin` first on PATH.

[More commands and configuration](docs/reference.md) · [Security boundaries](SECURITY.md) · [Contributing](CONTRIBUTING.md)

For a bug report, include the command, its output, and the smallest manifest
that reproduces the problem. [Open an issue](https://github.com/firstbitelabsllc/skillbox/issues).
Run the existing checks with `bash tests/run_all.sh`.
