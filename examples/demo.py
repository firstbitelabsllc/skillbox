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

        # A demo launched from a Git hook can inherit another checkout's index.
        # Give both Git and Skillbox the same, isolated environment.
        env = {
            "HOME": str(root),
            "PATH": os.defpath,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "SKILLBOX_MANIFEST": str(root / "skills.toml"),
            "SKILLBOX_STATE_DIR": str(root / "state"),
        }
        if not shutil.which("git", path=env["PATH"]):
            sys.exit("This demo requires Git on the system path.")

        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-c", "user.name=Skillbox Demo", "-c", "user.email=demo@example.com", *args],
                cwd=source_repo, env=env, check=True, stdout=subprocess.DEVNULL,
            )

        source_file = source_skills / "hello" / "SKILL.md"
        source_file.parent.mkdir()
        source_file.write_text("---\nname: hello\ndescription: Greet a developer\n---\n# Hello\n", encoding="utf-8")
        git("init", "-q", "-b", "main")
        git("add", "skills")
        git("commit", "-q", "-m", "add hello skill")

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

        (root / "state").mkdir(mode=0o700)

        def run(*args: str) -> None:
            print("\n$ skillbox " + " ".join(args), flush=True)
            subprocess.run([sys.executable, str(LAUNCHER), *args], env=env, check=True)

        print("One Git-backed skill folder. Three isolated agent roots.", flush=True)
        run("sync", "--no-pull")
        run("status")

        for name, folder in roots.items():
            link = folder / "hello"
            if not link.is_symlink() or not (link / "SKILL.md").samefile(source_file):
                sys.exit(f"{name} does not link to the source skill.")

        source_file.write_text(
            source_file.read_text(encoding="utf-8")
            + "\nAlways explain the next step in one sentence.\n",
            encoding="utf-8",
        )
        for name, folder in roots.items():
            if "Always explain" not in (folder / "hello" / "SKILL.md").read_text(encoding="utf-8"):
                sys.exit(f"{name} did not see the edit.")
        print("\nEdited hello/SKILL.md once. All 3 links point to the same file.", flush=True)

        bare_remote = root / "origin.git"
        git("init", "--bare", "-q", str(bare_remote))
        git("add", "-A")
        git("commit", "-q", "-m", "edit hello skill")
        git("remote", "add", "origin", str(bare_remote))
        git("push", "-q", "-u", "origin", "main")
        run("log", "hello")
        run("doctor", "--strict")

        print("\nDemo passed. Temporary workspace removed on exit.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
