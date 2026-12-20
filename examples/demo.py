#!/usr/bin/env python3
"""Run a self-contained Skillbox demo in a temporary directory.

Never reads or modifies your real manifest, home directory, or agent skill roots.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LAUNCHER = Path(__file__).resolve().parents[1] / "bin" / "skillbox.py"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Skillbox Demo",
            "-c",
            "user.email=demo@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main() -> int:
    if sys.version_info < (3, 11):
        sys.exit("This demo requires Python 3.11 or later.")

    with tempfile.TemporaryDirectory(prefix="skillbox-demo-") as directory:
        root = Path(directory).resolve()
        roots = {name: root / "roots" / name for name in ("claude", "codex", "cursor")}
        for folder in roots.values():
            folder.mkdir(parents=True)

        source_repo = root / "skills-repo"
        source_skills = source_repo / "skills"
        source_skills.mkdir(parents=True)

        has_git = shutil.which("git") is not None
        if has_git:
            bare_remote = root / "origin.git"
            subprocess.run(
                ["git", "init", "--bare", "-q", str(bare_remote)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _git(source_repo, "init", "-q", "-b", "main")
            (source_repo / "README.md").write_text("# Demo skills\n", encoding="utf-8")
            _git(source_repo, "add", "README.md")
            _git(source_repo, "commit", "-q", "-m", "init demo skills repo")
            _git(source_repo, "remote", "add", "origin", str(bare_remote))
            _git(source_repo, "push", "-q", "-u", "origin", "main")

        manifest = root / "skills.toml"
        manifest.write_text(
            "[roots]\n"
            + "\n".join(
                f"{name} = {json.dumps(str(folder))}" for name, folder in roots.items()
            )
            + "\n\n[sources.demo]\n"
            + f"path = {json.dumps(str(source_skills))}\npriority = 1\n",
            encoding="utf-8",
        )

        # Isolate PATH to standard system bins so another installed `skillbox` cannot shadow this run.
        env = {
            **os.environ,
            "SKILLBOX_MANIFEST": str(manifest),
            "SKILLBOX_STATE_DIR": str(root / "state"),
            "PATH": "/usr/bin:/bin",
        }
        (root / "state").mkdir(mode=0o700)

        def run(*args: str) -> None:
            print("\n$ skillbox " + " ".join(args), flush=True)
            subprocess.run([sys.executable, str(LAUNCHER), *args], env=env, check=True)

        print("One Git-backed skill folder. Three isolated agent roots.", flush=True)
        run("new", "hello", "--repo", "demo")
        run("status")

        source_file = source_skills / "hello" / "SKILL.md"
        for name, folder in roots.items():
            link = folder / "hello"
            assert link.is_symlink(), f"{name} did not receive a symlink"
            assert (link / "SKILL.md").samefile(source_file), f"{name} reads a different inode"

        source_file.write_text(
            source_file.read_text(encoding="utf-8")
            + "\nAlways explain the next step in one sentence.\n",
            encoding="utf-8",
        )
        for name, folder in roots.items():
            assert "Always explain" in (folder / "hello" / "SKILL.md").read_text(encoding="utf-8"), name
        print("\nEdited source/hello/SKILL.md once. All 3 runtimes read the exact same inode.", flush=True)

        if has_git:
            _git(source_repo, "add", "-A")
            _git(source_repo, "commit", "-q", "-m", "add hello skill")
            _git(source_repo, "push", "-q")
            run("log", "hello")
            run("doctor", "--strict")
        else:
            run("doctor")

        print("\nDemo passed. Temporary workspace removed on exit.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
