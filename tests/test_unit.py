#!/usr/bin/env python3
"""Deterministic unit, security, race-safety, and headless scale tests for Skillbox.

Stdlib only (Python 3.11+). Never reads or mutates the caller's real $HOME or
~/.skillbox directory. Run via `python3 tests/test_unit.py` or `bash tests/run_all.sh`.
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BIN_PATH = REPO_ROOT / "bin" / "skillbox.py"


def _load_skillbox_module():
    spec = importlib.util.spec_from_file_location("skillbox_under_test", BIN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Skillbox Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo_with_upstream(repo: Path, remote: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    remote.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")


def _write_skill(parent: Path, name: str, body: str = "") -> Path:
    folder = parent / name
    folder.mkdir(parents=True, exist_ok=True)
    content = (
        f"---\nname: {name}\ndescription: Test skill {name}\n---\n"
        f"# {name}\n{body}\n"
    )
    (folder / "SKILL.md").write_text(content, encoding="utf-8")
    return folder


class SkillboxTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="skillbox-unit-")
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.manifest = self.root / "skills.toml"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(
        self,
        *args: str,
        manifest: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "HOME": str(self.home),
            "SKILLBOX_MANIFEST": str(manifest or self.manifest),
            "SKILLBOX_STATE_DIR": str(self.state),
            "PATH": "/usr/bin:/bin",
        }
        env.pop("SKILLBOX_PRIVATE_SUFFIXES", None)
        env.pop("SKILLBOX_ORG_REPO", None)
        env.pop("SKILLBOX_DEFAULT_SOURCE", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(BIN_PATH), *args],
            env=env,
            capture_output=True,
            text=True,
        )

    def write_manifest(self, text: str) -> Path:
        self.manifest.write_text(text, encoding="utf-8")
        return self.manifest


class TestIdentityAndFailClosedCLI(SkillboxTestCase):
    def test_version_single_source_of_truth(self) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        pkg_version = pyproject["project"]["version"]
        mod = _load_skillbox_module()
        self.assertEqual(mod.VERSION, pkg_version)

        # --version works with no manifest present
        res = self.run_cli("--version", manifest=self.root / "does-not-exist.toml")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), f"skillbox {pkg_version}")

        # Package wrapper version matches too
        mod_res = subprocess.run(
            [sys.executable, "-m", "skillbox", "--version"],
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(mod_res.returncode, 0, mod_res.stderr)
        self.assertEqual(mod_res.stdout.strip(), f"skillbox {pkg_version}")

    def test_require_name_blocks_path_traversal_and_invalid_segments(self) -> None:
        mod = _load_skillbox_module()
        for good in ("alpha", "a1_b.c-d", "A" * 64):
            self.assertEqual(mod.require_name(good), good)
        for bad in ("", "../escape", "/etc/passwd", "a/b", "foo..bar", ".hidden", "-dash", "x" * 65, "a b"):
            with self.assertRaises(SystemExit, msg=f"expected rejection for {bad!r}"):
                mod.require_name(bad)

    def test_unknown_options_and_help_fail_closed_before_manifest(self) -> None:
        missing = self.root / "missing.toml"
        help_res = self.run_cli("--help", manifest=missing)
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("skillbox status [--json]", help_res.stdout)

        sub_help = self.run_cli("doctor", "--help", manifest=missing)
        self.assertEqual(sub_help.returncode, 0)

        for bad_args in (
            ("not-a-verb",),
            ("sync", "--bogus"),
            ("doctor", "--strict", "--unknown"),
            ("new", "alpha", "--repo"),
            ("promote", "alpha", "--to"),
            ("--version", "--extra"),
            ("--help", "--extra"),
        ):
            res = self.run_cli(*bad_args, manifest=missing)
            self.assertNotEqual(res.returncode, 0, f"{bad_args} unexpectedly succeeded")

    def test_manifest_validation_fails_closed(self) -> None:
        r = self.root / "r"
        r.mkdir()
        cases = [
            ("missing roots", "[sources.a]\npath = '/tmp'\n"),
            ("relative source", f"[roots]\nclaude = {json.dumps(str(r))}\n[sources.a]\npath = 'rel/skills'\n"),
            (
                "duplicate exclude",
                f"[roots]\nclaude = {json.dumps(str(r))}\n"
                f"[sources.a]\npath = {json.dumps(str(self.root))}\nexclude = ['x', 'x']\n",
            ),
            (
                "empty hosts",
                f"[roots]\nclaude = {json.dumps(str(r))}\n"
                f"[sources.a]\npath = {json.dumps(str(self.root))}\nhosts = []\n",
            ),
            (
                "unknown host",
                f"[roots]\nclaude = {json.dumps(str(r))}\n"
                f"[sources.a]\npath = {json.dumps(str(self.root))}\nhosts = ['cursor']\n",
            ),
            (
                "bad private_suffixes type",
                f"private_suffixes = '-private'\n[roots]\nclaude = {json.dumps(str(r))}\n",
            ),
            (
                "bad private_suffixes traversal",
                f"private_suffixes = ['../bad']\n[roots]\nclaude = {json.dumps(str(r))}\n",
            ),
        ]
        for label, toml_text in cases:
            self.write_manifest(toml_text)
            res = self.run_cli("list")
            self.assertNotEqual(res.returncode, 0, f"{label} should fail closed")


class TestScrubPromoteSourceAndGitViews(SkillboxTestCase):
    def _setup_two_repos(self) -> tuple[Path, Path, Path, Path]:
        r_claude = self.root / "roots" / "claude"
        r_codex = self.root / "roots" / "codex"
        r_claude.mkdir(parents=True)
        r_codex.mkdir(parents=True)

        team_repo = self.root / "team"
        personal_repo = self.root / "personal"
        _write_skill(team_repo / "skills", "shared-skill")
        _write_skill(personal_repo / "skills", "promotable")
        _write_skill(personal_repo / "skills", "secret-private")
        _write_skill(personal_repo / "skills", "local-only-local")
        _write_skill(personal_repo / "skills", "marked-body", "KEEP-PRIVATE: internal notes")
        dot_priv = _write_skill(personal_repo / "skills", "dot-marked")
        (dot_priv / ".keep-private").write_text("", encoding="utf-8")

        _init_git_repo_with_upstream(team_repo, self.root / "remotes" / "team.git")
        _init_git_repo_with_upstream(personal_repo, self.root / "remotes" / "personal.git")

        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\ncodex = {json.dumps(str(r_codex))}\n\n"
            f"[sources.team]\npath = {json.dumps(str(team_repo / 'skills'))}\npriority = 1\n\n"
            f"[sources.personal]\npath = {json.dumps(str(personal_repo / 'skills'))}\npriority = 2\n"
        )
        return r_claude, r_codex, team_repo, personal_repo

    def test_scrub_and_promote_boundaries(self) -> None:
        r_claude, r_codex, team_repo, personal_repo = self._setup_two_repos()

        # Default scrub blocks -private, -local, KEEP-PRIVATE, and .keep-private
        res = self.run_cli("scrub", "--json")
        self.assertEqual(res.returncode, 1)
        findings = {item["name"]: item["reasons"] for item in json.loads(res.stdout)}
        self.assertEqual(set(findings), {"secret-private", "local-only-local", "marked-body", "dot-marked"})

        # --dry-run exits 0 even with findings
        dry = self.run_cli("scrub", "--dry-run")
        self.assertEqual(dry.returncode, 0)
        self.assertIn("WOULD-LEAK secret-private", dry.stdout)

        # Custom suffix via env var overrides defaults
        custom = self.run_cli(
            "scrub",
            "--json",
            extra_env={"SKILLBOX_PRIVATE_SUFFIXES": "-corp"},
        )
        self.assertEqual(custom.returncode, 1)
        custom_names = {item["name"] for item in json.loads(custom.stdout)}
        self.assertEqual(custom_names, {"marked-body", "dot-marked"})

        # Promote refuses private skill and leaves folder untouched
        blocked = self.run_cli("promote", "secret-private", "--to", "team")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertTrue((personal_repo / "skills" / "secret-private").is_dir())
        self.assertFalse((team_repo / "skills" / "secret-private").exists())

        # Promote moves clean skill personal -> team and relinks both roots, then reverses cleanly
        ok = self.run_cli("promote", "promotable", "--to", "team")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue((team_repo / "skills" / "promotable").is_dir())
        self.assertFalse((personal_repo / "skills" / "promotable").exists())
        self.assertEqual(os.readlink(r_claude / "promotable"), str(team_repo / "skills" / "promotable"))
        self.assertEqual(os.readlink(r_codex / "promotable"), str(team_repo / "skills" / "promotable"))

        rev = self.run_cli("promote", "promotable", "--to", "personal")
        self.assertEqual(rev.returncode, 0, rev.stderr)
        self.assertTrue((personal_repo / "skills" / "promotable").is_dir())
        self.assertEqual(os.readlink(r_claude / "promotable"), str(personal_repo / "skills" / "promotable"))

        # promote --to org requires SKILLBOX_ORG_REPO, blocks private skills, and writes idempotent plugin.json
        no_org = self.run_cli("promote", "promotable", "--to", "org")
        self.assertNotEqual(no_org.returncode, 0)

        org_block = self.run_cli(
            "promote", "marked-body", "--to", "org", extra_env={"SKILLBOX_ORG_REPO": "acme/plugins"}
        )
        self.assertNotEqual(org_block.returncode, 0)

        org_ok = self.run_cli(
            "promote", "promotable", "--to", "org", extra_env={"SKILLBOX_ORG_REPO": "acme/plugins"}
        )
        self.assertEqual(org_ok.returncode, 0, org_ok.stderr)
        self.assertIn("gh pr create --draft --repo acme/plugins", org_ok.stdout)
        plugin_json = personal_repo / "skills" / "promotable" / ".claude-plugin" / "plugin.json"
        self.assertTrue(plugin_json.is_file())
        data = json.loads(plugin_json.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], "0.1.0")
        data["version"] = "0.2.0"
        plugin_json.write_text(json.dumps(data), encoding="utf-8")
        org_again = self.run_cli(
            "promote", "promotable", "--to", "org", extra_env={"SKILLBOX_ORG_REPO": "acme/plugins"}
        )
        self.assertEqual(org_again.returncode, 0)
        self.assertEqual(json.loads(plugin_json.read_text(encoding="utf-8"))["version"], "0.2.0")

    def test_source_add_rm_preserves_comments_and_git_diff_log(self) -> None:
        _, _, _, personal_repo = self._setup_two_repos()

        # diff and log are read-only
        clean_diff = self.run_cli("diff", "promotable")
        self.assertEqual(clean_diff.returncode, 0)
        self.assertIn("no uncommitted changes", clean_diff.stdout)

        (personal_repo / "skills" / "promotable" / "SKILL.md").write_text(
            "---\nname: promotable\ndescription: edited\n---\n# promotable\nedited\n",
            encoding="utf-8",
        )
        dirty_diff = self.run_cli("diff", "promotable")
        self.assertEqual(dirty_diff.returncode, 0)
        self.assertIn("+edited", dirty_diff.stdout)

        log_res = self.run_cli("log", "promotable")
        self.assertEqual(log_res.returncode, 0)
        self.assertIn("init", log_res.stdout)

        # source add + source rm preserves surrounding comments
        extra = self.root / "extra-repo"
        _write_skill(extra / "skills", "bonus")
        add_res = self.run_cli("source", "add", "coworker", str(extra))
        self.assertEqual(add_res.returncode, 0, add_res.stderr)
        self.assertIn("priority 12", add_res.stdout)

        self.manifest.write_text(
            self.manifest.read_text(encoding="utf-8") + "\n# trailing user comment\n",
            encoding="utf-8",
        )
        rm_res = self.run_cli("source", "rm", "coworker")
        self.assertEqual(rm_res.returncode, 0, rm_res.stderr)
        after = self.manifest.read_text(encoding="utf-8")
        self.assertNotIn("[sources.coworker]", after)
        self.assertIn("# trailing user comment", after)

    def test_source_add_rm_preserves_symlinked_manifest(self) -> None:
        import stat

        self._setup_two_repos()
        base_manifest = self.manifest.read_text(encoding="utf-8") + "\n# keep this comment\n"
        extra = self.root / "extra-repo"
        _write_skill(extra / "skills", "bonus")

        # 1. Absolute symlink inside $HOME preserves symlink and safe target permissions (0o644)
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir(parents=True)
        tracked = dotfiles / "skills.toml"
        tracked.write_text(base_manifest, encoding="utf-8")
        os.chmod(tracked, 0o644)

        dot_skillbox = self.home / ".skillbox"
        dot_skillbox.mkdir(parents=True)
        linked = dot_skillbox / "skills.toml"
        linked.symlink_to(tracked)

        add_res = self.run_cli("source", "add", "coworker", str(extra), manifest=linked)
        self.assertEqual(add_res.returncode, 0, add_res.stderr)
        self.assertTrue(linked.is_symlink(), "source add replaced symlink with regular file")
        self.assertEqual(os.readlink(linked), str(tracked))
        self.assertIn("[sources.coworker]", tracked.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(os.lstat(tracked).st_mode), 0o644)
        self.assertEqual(list(dot_skillbox.glob(".skills.toml.tmp.*")), [])
        self.assertEqual(list(dotfiles.glob(".skills.toml.tmp.*")), [])

        rm_res = self.run_cli("source", "rm", "coworker", manifest=linked)
        self.assertEqual(rm_res.returncode, 0, rm_res.stderr)
        self.assertTrue(linked.is_symlink(), "source rm replaced symlink with regular file")
        self.assertEqual(os.readlink(linked), str(tracked))
        tracked_after = tracked.read_text(encoding="utf-8")
        self.assertNotIn("[sources.coworker]", tracked_after)
        self.assertIn("# keep this comment", tracked_after)
        self.assertEqual(stat.S_IMODE(os.lstat(tracked).st_mode), 0o644)

        # 2. Chained relative symlinks inside $HOME preserve every link spelling and target mode (0o600)
        repo_dir = self.home / "repo"
        config_dir = self.home / "config"
        repo_dir.mkdir(parents=True)
        config_dir.mkdir(parents=True)
        rel_target = repo_dir / "skills.toml"
        rel_target.write_text(base_manifest, encoding="utf-8")
        os.chmod(rel_target, 0o600)

        mid_link = config_dir / "skills.toml"
        mid_link.symlink_to(os.path.join("..", "repo", "skills.toml"))
        chained = dot_skillbox / "chained.toml"
        chained.symlink_to(os.path.join("..", "config", "skills.toml"))

        add_chain = self.run_cli("source", "add", "partner", str(extra), manifest=chained)
        self.assertEqual(add_chain.returncode, 0, add_chain.stderr)
        self.assertTrue(chained.is_symlink())
        self.assertTrue(mid_link.is_symlink())
        self.assertEqual(os.readlink(chained), os.path.join("..", "config", "skills.toml"))
        self.assertEqual(os.readlink(mid_link), os.path.join("..", "repo", "skills.toml"))
        self.assertIn("[sources.partner]", rel_target.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(os.lstat(rel_target).st_mode), 0o600)

        rm_chain = self.run_cli("source", "rm", "partner", manifest=chained)
        self.assertEqual(rm_chain.returncode, 0, rm_chain.stderr)
        self.assertTrue(chained.is_symlink())
        self.assertTrue(mid_link.is_symlink())
        self.assertNotIn("[sources.partner]", rel_target.read_text(encoding="utf-8"))

        # 3. Custom SKILLBOX_MANIFEST symlink outside $HOME still works for user-owned targets
        custom_dir = self.root / "tracked-custom"
        custom_dir.mkdir()
        custom_target = custom_dir / "skills.toml"
        custom_target.write_text(base_manifest, encoding="utf-8")
        custom_link = self.root / "custom-link.toml"
        custom_link.symlink_to(custom_target)

        add_custom = self.run_cli("source", "add", "custom", str(extra), manifest=custom_link)
        self.assertEqual(add_custom.returncode, 0, add_custom.stderr)
        self.assertTrue(custom_link.is_symlink())
        self.assertIn("[sources.custom]", custom_target.read_text(encoding="utf-8"))
        rm_custom = self.run_cli("source", "rm", "custom", manifest=custom_link)
        self.assertEqual(rm_custom.returncode, 0, rm_custom.stderr)
        self.assertTrue(custom_link.is_symlink())
        self.assertNotIn("[sources.custom]", custom_target.read_text(encoding="utf-8"))

    def test_source_add_rm_fails_closed_on_broken_looping_and_escaping_manifest_symlinks(self) -> None:
        self._setup_two_repos()
        base_manifest = self.manifest.read_text(encoding="utf-8")
        extra = self.root / "extra-repo"
        _write_skill(extra / "skills", "bonus")
        dot_skillbox = self.home / ".skillbox"
        dot_skillbox.mkdir(parents=True)

        # 1. Symlink inside $HOME escaping outside $HOME must fail closed without touching either path
        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        outside_target = outside_dir / "skills.toml"
        outside_target.write_text(base_manifest, encoding="utf-8")
        escaping = dot_skillbox / "escaping.toml"
        escaping.symlink_to(os.path.relpath(outside_target, dot_skillbox))

        add_esc = self.run_cli("source", "add", "coworker", str(extra), manifest=escaping)
        self.assertNotEqual(add_esc.returncode, 0)
        self.assertIn("escapes home directory", add_esc.stderr)
        self.assertTrue(escaping.is_symlink())
        self.assertEqual(outside_target.read_text(encoding="utf-8"), base_manifest)
        self.assertEqual(list(outside_dir.glob(".skills.toml.tmp.*")), [])

        rm_esc = self.run_cli("source", "rm", "team", manifest=escaping)
        self.assertNotEqual(rm_esc.returncode, 0)
        self.assertIn("escapes home directory", rm_esc.stderr)
        self.assertTrue(escaping.is_symlink())
        self.assertEqual(outside_target.read_text(encoding="utf-8"), base_manifest)

        # 2. Broken/dangling symlink fails closed in both CLI and helper without creating target
        missing_target = self.home / "missing-skills.toml"
        broken = dot_skillbox / "broken.toml"
        broken.symlink_to(missing_target)
        add_broken = self.run_cli("source", "add", "coworker", str(extra), manifest=broken)
        self.assertNotEqual(add_broken.returncode, 0)
        self.assertTrue(broken.is_symlink())
        self.assertFalse(missing_target.exists())

        mod = _load_skillbox_module()
        with self.assertRaises(SystemExit):
            mod._write_manifest_text(broken, base_manifest)
        self.assertTrue(broken.is_symlink())
        self.assertFalse(missing_target.exists())

        # 3. Symlink loop fails closed in both CLI and helper
        loop_a = dot_skillbox / "loop-a.toml"
        loop_b = dot_skillbox / "loop-b.toml"
        loop_a.symlink_to(loop_b)
        loop_b.symlink_to(loop_a)
        add_loop = self.run_cli("source", "add", "coworker", str(extra), manifest=loop_a)
        self.assertNotEqual(add_loop.returncode, 0)
        with self.assertRaises(SystemExit):
            mod._write_manifest_text(loop_a, base_manifest)
        self.assertTrue(loop_a.is_symlink())
        self.assertTrue(loop_b.is_symlink())

        # 4. Symlink to non-regular targets (directory and FIFO) fail closed without opening/blocking
        dir_target = self.home / "manifest-dir"
        dir_target.mkdir()
        dir_link = dot_skillbox / "dir-link.toml"
        dir_link.symlink_to(dir_target)
        with self.assertRaises(SystemExit) as dir_ctx:
            mod._write_manifest_text(dir_link, base_manifest)
        self.assertIn("not a regular file", str(dir_ctx.exception))
        self.assertTrue(dir_link.is_symlink())

        fifo_target = self.home / "manifest.fifo"
        os.mkfifo(fifo_target)
        fifo_link = dot_skillbox / "fifo-link.toml"
        fifo_link.symlink_to(fifo_target)
        with self.assertRaises(SystemExit) as fifo_ctx:
            mod._write_manifest_text(fifo_link, base_manifest)
        self.assertIn("not a regular file", str(fifo_ctx.exception))
        self.assertTrue(fifo_link.is_symlink())

        # 5. World-writable symlink target or target directory fails closed
        ww_dir = self.home / "ww-target-dir"
        ww_dir.mkdir()
        ww_file = ww_dir / "skills.toml"
        ww_file.write_text(base_manifest, encoding="utf-8")
        os.chmod(ww_file, 0o666)
        ww_file_link = dot_skillbox / "ww-file.toml"
        ww_file_link.symlink_to(ww_file)
        try:
            add_ww_file = self.run_cli("source", "add", "coworker", str(extra), manifest=ww_file_link)
            self.assertNotEqual(add_ww_file.returncode, 0)
            self.assertIn("world-writable", add_ww_file.stderr)
            self.assertEqual(ww_file.read_text(encoding="utf-8"), base_manifest)

            os.chmod(ww_file, 0o600)
            os.chmod(ww_dir, 0o777)
            add_ww_dir = self.run_cli("source", "add", "coworker", str(extra), manifest=ww_file_link)
            self.assertNotEqual(add_ww_dir.returncode, 0)
            self.assertIn("world-writable", add_ww_dir.stderr)
            self.assertEqual(ww_file.read_text(encoding="utf-8"), base_manifest)
        finally:
            os.chmod(ww_dir, 0o700)
            os.chmod(ww_file, 0o600)

        # 6. Symlink to another user's file (e.g. /etc/hosts when non-root) fails closed
        etc_hosts = Path("/etc/hosts")
        if os.getuid() != 0 and etc_hosts.is_file():
            foreign_link = self.root / "foreign-link.toml"
            foreign_link.symlink_to(etc_hosts)
            with self.assertRaises(SystemExit) as foreign_ctx:
                mod._write_manifest_text(foreign_link, base_manifest)
            self.assertIn("not owned by the current user", str(foreign_ctx.exception))
            self.assertTrue(foreign_link.is_symlink())

    def test_dotted_source_names_inline_comments_and_hidden_skill_dirs(self) -> None:
        _, _, team_repo, _ = self._setup_two_repos()

        # Dotted source name must be TOML-quoted so load/sync/list/source rm round-trip cleanly
        dotted_repo = self.root / "dotted-repo"
        _write_skill(dotted_repo / "skills", "dotted-skill")
        _write_skill(dotted_repo / "skills", ".hidden-draft")
        _init_git_repo_with_upstream(dotted_repo, self.root / "remotes" / "dotted.git")

        add_res = self.run_cli("source", "add", "my.team", str(dotted_repo))
        self.assertEqual(add_res.returncode, 0, add_res.stderr)
        manifest_text = self.manifest.read_text(encoding="utf-8")
        self.assertIn('[sources."my.team"]', manifest_text)

        sync_res = self.run_cli("sync", "--no-pull")
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
        list_res = self.run_cli("list")
        self.assertEqual(list_res.returncode, 0, list_res.stderr)
        self.assertIn("dotted-skill", list_res.stdout)
        self.assertIn("my.team", list_res.stdout)
        self.assertNotIn(".hidden-draft", list_res.stdout)
        self.assertFalse((self.root / "roots" / "claude" / ".hidden-draft").exists())

        # source rm handles both quoted headers and inline trailing comments
        self.manifest.write_text(
            manifest_text.replace('[sources."my.team"]', '[sources."my.team"]  # inline comment'),
            encoding="utf-8",
        )
        rm_res = self.run_cli("source", "rm", "my.team")
        self.assertEqual(rm_res.returncode, 0, rm_res.stderr)
        self.assertNotIn('[sources."my.team"]', self.manifest.read_text(encoding="utf-8"))

        # diff and log reject invalid traversal names via require_name
        for verb in ("diff", "log"):
            bad = self.run_cli(verb, "../escape")
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("invalid skill name", bad.stderr)

        # Dangling symlinks in target skill dir or manifest path fail closed cleanly
        dangling_new = team_repo / "skills" / "dangling-new"
        dangling_new.symlink_to(self.root / "no-such-target")
        new_res = self.run_cli("new", "dangling-new", "--repo", "team")
        self.assertNotEqual(new_res.returncode, 0)
        self.assertIn("already exists", new_res.stderr)
        self.assertNotIn("Traceback", new_res.stderr)

        dangling_dest = team_repo / "skills" / "promotable"
        dangling_dest.symlink_to(self.root / "no-such-promo")
        promo_res = self.run_cli("promote", "promotable", "--to", "team")
        self.assertNotEqual(promo_res.returncode, 0)
        self.assertIn("already exists", promo_res.stderr)
        self.assertNotIn("Traceback", promo_res.stderr)

        dangling_manifest = self.root / "dangling-skills.toml"
        dangling_manifest.symlink_to(self.root / "no-such-manifest.toml")
        init_res = self.run_cli("init", manifest=dangling_manifest)
        self.assertNotEqual(init_res.returncode, 0)
        self.assertIn("already exists", init_res.stderr)
        self.assertNotIn("Traceback", init_res.stderr)


class TestPreflightSafetyRecoveryAndLocking(SkillboxTestCase):
    def test_doctor_strict_detects_git_source_and_mount_defects(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_codex = self.root / "roots" / "codex"
        r_claude.mkdir(parents=True)
        r_codex.mkdir(parents=True)

        repo = self.root / "repo"
        _write_skill(repo / "skills", "alpha")
        _init_git_repo_with_upstream(repo, self.root / "remotes" / "repo.git")

        plain = self.root / "plain"
        _write_skill(plain, "plain-skill")

        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\ncodex = {json.dumps(str(r_codex))}\n\n"
            f"[sources.git_src]\npath = {json.dumps(str(repo / 'skills'))}\npriority = 1\n\n"
            f"[sources.plain_src]\npath = {json.dumps(str(plain))}\npriority = 2\n\n"
            f"[sources.gone_src]\npath = {json.dumps(str(self.root / 'missing'))}\npriority = 3\n"
        )

        # Ahead commit -> SOURCE-AHEAD refuses sync --no-pull before touching mounts
        (repo / "note.txt").write_text("ahead\n", encoding="utf-8")
        _git(repo, "add", "note.txt")
        _git(repo, "commit", "-q", "-m", "ahead")
        sync_ahead = self.run_cli("sync", "--no-pull")
        self.assertNotEqual(sync_ahead.returncode, 0)
        self.assertIn("SOURCE-AHEAD", sync_ahead.stderr)
        self.assertFalse((r_claude / "alpha").exists())

        doc = self.run_cli("doctor", "--strict", "--json")
        self.assertEqual(doc.returncode, 1)
        kinds = {p["kind"] for p in json.loads(doc.stdout)["problems"]}
        self.assertTrue({"SOURCE-AHEAD", "SOURCE-NOT-GIT", "SOURCE-MISSING"}.issubset(kinds), kinds)

        # Detached HEAD -> SOURCE-DETACHED
        _git(repo, "checkout", "-q", "--detach", "HEAD")
        doc_det = self.run_cli("doctor", "--strict", "--json")
        kinds_det = {p["kind"] for p in json.loads(doc_det.stdout)["problems"]}
        self.assertIn("SOURCE-DETACHED", kinds_det)

        # Linked worktree -> SOURCE-WORKTREE
        _git(repo, "checkout", "-q", "main")
        wt = self.root / "linked-wt"
        _git(repo, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\ncodex = {json.dumps(str(r_codex))}\n\n"
            f"[sources.wt]\npath = {json.dumps(str(wt / 'skills'))}\npriority = 1\n"
        )
        doc_wt = self.run_cli("doctor", "--strict", "--json")
        kinds_wt = {p["kind"] for p in json.loads(doc_wt.stdout)["problems"]}
        self.assertIn("SOURCE-WORKTREE", kinds_wt)

        # OCCUPIED + BROKEN + PARITY + PATH-SHADOW
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\ncodex = {json.dumps(str(r_codex))}\n\n"
            f"[sources.git_src]\npath = {json.dumps(str(repo / 'skills'))}\npriority = 1\n"
        )
        (r_claude / "alpha").mkdir()
        (r_claude / "dangling").symlink_to(self.root / "no-such-target")
        alt = _write_skill(self.root / "alt", "alpha", "different content")
        (r_codex / "alpha").symlink_to(alt)
        shadow_bin_dir = self.root / "fake-bin"
        shadow_bin_dir.mkdir()
        shadow_bin = shadow_bin_dir / "skillbox"
        shadow_bin.write_text("#!/bin/sh\necho shadow\n", encoding="utf-8")
        shadow_bin.chmod(0o755)

        doc_defects = self.run_cli(
            "doctor",
            "--strict",
            "--json",
            extra_env={"PATH": f"{shadow_bin_dir}:/usr/bin:/bin"},
        )
        kinds_defects = {p["kind"] for p in json.loads(doc_defects.stdout)["problems"]}
        self.assertTrue({"OCCUPIED", "BROKEN", "DRIFTED", "PATH-SHADOW"}.issubset(kinds_defects), kinds_defects)

    def test_remove_slot_symlink_preserves_real_files_and_changed_targets(self) -> None:
        mod = _load_skillbox_module()
        runtime = self.root / "runtime"
        runtime.mkdir()

        # Real directory must be preserved
        real_dir = runtime / "real-skill"
        real_dir.mkdir()
        (real_dir / "SKILL.md").write_text("precious\n", encoding="utf-8")
        state, path = mod._remove_slot_symlink(runtime, "real-skill")
        self.assertEqual(state, "preserved")
        self.assertEqual(path, str(real_dir))
        self.assertEqual((real_dir / "SKILL.md").read_text(encoding="utf-8"), "precious\n")

        # Symlink whose target differs from expected_target must be restored, not deleted
        t1 = self.root / "t1"
        t2 = self.root / "t2"
        t1.mkdir()
        t2.mkdir()
        slot = runtime / "moved"
        slot.symlink_to(t2)
        state, seen = mod._remove_slot_symlink(runtime, "moved", expected_target=str(t1))
        self.assertEqual(state, "changed")
        self.assertEqual(seen, str(t2))
        self.assertTrue(slot.is_symlink())
        self.assertEqual(os.readlink(slot), str(t2))

    def test_legacy_recovery_journal_migrates_out_of_root_with_relative_rebase(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_claude.mkdir(parents=True)
        repo = self.root / "repo"
        skill_dir = _write_skill(repo / "skills", "alpha")
        _init_git_repo_with_upstream(repo, self.root / "remotes" / "repo.git")

        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
            f"[sources.main]\npath = {json.dumps(str(repo / 'skills'))}\npriority = 1\n"
        )

        # Simulate a v1.0.0 in-root legacy recovery journal with a relative mount symlink
        journal_name = ".skillbox-retire-old-" + ("a" * 32)
        legacy = r_claude / journal_name
        legacy.mkdir(mode=0o700)
        rel_target = os.path.relpath(skill_dir, r_claude)
        (legacy / "mount").symlink_to(rel_target)

        doc_before = self.run_cli("doctor", "--json")
        self.assertEqual(doc_before.returncode, 1)
        self.assertIn("LEGACY-RECOVERY", {p["kind"] for p in json.loads(doc_before.stdout)["problems"]})

        synced = self.run_cli("sync", "--no-pull")
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertIn("recovery-migrated=1", synced.stdout)
        self.assertFalse(legacy.exists())

        migrated = self.state / "recovery" / journal_name
        self.assertTrue(migrated.is_dir())
        self.assertEqual(os.readlink(migrated / "raw-mount"), rel_target)
        self.assertEqual((migrated / "mount").resolve(), skill_dir.resolve())

        doc_after = self.run_cli("doctor", "--strict", "--json")
        self.assertEqual(doc_after.returncode, 0, doc_after.stdout)

    def test_mutation_lock_fails_closed_when_held(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_claude.mkdir(parents=True)
        repo = self.root / "repo"
        _write_skill(repo / "skills", "alpha")
        _init_git_repo_with_upstream(repo, self.root / "remotes" / "repo.git")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
            f"[sources.main]\npath = {json.dumps(str(repo / 'skills'))}\npriority = 1\n"
        )

        lock_path = self.state / ".skillbox-mutation.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = self.run_cli("sync", "--no-pull")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("another Skillbox mutation is active", res.stderr)
            self.assertFalse((r_claude / "alpha").exists())
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


class TestHeadlessScaleAndDemo(SkillboxTestCase):
    def test_scale_150_skills_across_6_runtimes_headless(self) -> None:
        host_names = ("claude", "codex", "cursor", "antigravity", "grok", "hermes")
        roots = {h: self.root / "roots" / h for h in host_names}
        for folder in roots.values():
            folder.mkdir(parents=True)

        repo_a = self.root / "repo-a"
        repo_b = self.root / "repo-b"
        for i in range(100):
            _write_skill(repo_a / "skills", f"team-skill-{i:03d}")
        for i in range(50):
            _write_skill(repo_b / "skills", f"personal-skill-{i:03d}")
        _init_git_repo_with_upstream(repo_a, self.root / "remotes" / "repo-a.git")
        _init_git_repo_with_upstream(repo_b, self.root / "remotes" / "repo-b.git")

        manifest_lines = ["[roots]"] + [f"{h} = {json.dumps(str(p))}" for h, p in roots.items()]
        manifest_lines += [
            "",
            "[sources.team]",
            f"path = {json.dumps(str(repo_a / 'skills'))}",
            "priority = 1",
            "",
            "[sources.personal]",
            f"path = {json.dumps(str(repo_b / 'skills'))}",
            "priority = 2",
        ]
        self.write_manifest("\n".join(manifest_lines) + "\n")

        t0 = time.monotonic()
        sync_res = self.run_cli("sync", "--no-pull")
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
        self.assertIn("150 skills resolved · linked=900", sync_res.stdout)

        status_res = self.run_cli("status", "--json")
        self.assertEqual(status_res.returncode, 0, status_res.stderr)
        status = json.loads(status_res.stdout)
        self.assertEqual(status["roots_total"], 6)
        self.assertEqual(status["roots_present"], 6)
        self.assertEqual(status["skills_installed"], 150)
        self.assertTrue(status["healthy"])
        self.assertTrue(status["parity_ok"])

        doc_res = self.run_cli("doctor", "--strict", "--json")
        elapsed = time.monotonic() - t0
        self.assertEqual(doc_res.returncode, 0, doc_res.stdout)
        doc = json.loads(doc_res.stdout)
        self.assertEqual(doc["skills_installed"], 150)
        self.assertEqual(doc["blocking"], 0)
        self.assertEqual(doc["problems"], [])
        self.assertLess(elapsed, 10.0, f"150x6 sync+status+strict doctor took {elapsed:.2f}s")

    def test_sync_no_pull_links_local_git_source_without_upstream(self) -> None:
        source = self.root / "local-skills"
        skills = source / "skills"
        _write_skill(skills, "hello")
        _git(source, "init", "-q", "-b", "main")
        _git(source, "add", "-A")
        _git(source, "commit", "-q", "-m", "seed")

        for relative in (".claude/skills", ".agents/skills", ".cursor/skills"):
            (self.home / relative).mkdir(parents=True)

        init_res = self.run_cli("init", "--source", str(skills))
        self.assertEqual(init_res.returncode, 0, init_res.stderr)
        self.assertIn("no Git upstream", init_res.stdout)

        refused = self.run_cli("sync")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("SOURCE-NO-UPSTREAM", refused.stderr + refused.stdout)

        sync_res = self.run_cli("sync", "--no-pull")
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr + sync_res.stdout)
        self.assertIn("linked=3", sync_res.stdout)
        link = self.home / ".claude" / "skills" / "hello"
        self.assertTrue(link.is_symlink(), link)
        self.assertTrue((link / "SKILL.md").samefile(skills / "hello" / "SKILL.md"))

        status_res = self.run_cli("status")
        self.assertEqual(status_res.returncode, 0, status_res.stderr)
        self.assertIn("skills:   1 installed", status_res.stdout)

        strict = self.run_cli("doctor", "--strict")
        self.assertNotEqual(strict.returncode, 0, strict.stdout)
        self.assertIn("SOURCE-NO-UPSTREAM", strict.stdout)

    def test_examples_demo_end_to_end(self) -> None:
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "examples" / "demo.py")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("doctor: clean (1 skills across 3 runtimes)", res.stdout)
        self.assertIn("Demo passed.", res.stdout)


class TestGitRootAndPruneSafety(SkillboxTestCase):
    def test_symlinked_git_source_enforces_health_and_rejects_non_dir(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_claude.mkdir(parents=True)
        repo = self.root / "repo"
        _write_skill(repo / "skills", "alpha")
        _init_git_repo_with_upstream(repo, self.root / "remotes" / "repo.git")

        skills_link = self.root / "skills-link"
        skills_link.symlink_to(repo / "skills")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
            f"[sources.linked]\npath = {json.dumps(str(skills_link))}\npriority = 1\n"
        )

        # Clean symlinked Git source mounts cleanly and is recognized as Git (not SOURCE-NOT-GIT)
        ok_sync = self.run_cli("sync", "--no-pull")
        self.assertEqual(ok_sync.returncode, 0, ok_sync.stderr)
        ok_doc = self.run_cli("doctor", "--strict", "--json")
        self.assertEqual(ok_doc.returncode, 0, ok_doc.stdout)
        self.assertEqual(json.loads(ok_doc.stdout)["problems"], [])

        # Dirty symlinked Git source must refuse sync --no-pull and surface SOURCE-DIRTY
        (repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        dirty_sync = self.run_cli("sync", "--no-pull")
        self.assertNotEqual(dirty_sync.returncode, 0)
        self.assertIn("SOURCE-DIRTY", dirty_sync.stderr)
        dirty_doc = self.run_cli("doctor", "--strict", "--json")
        dirty_kinds = {p["kind"] for p in json.loads(dirty_doc.stdout)["problems"]}
        self.assertIn("SOURCE-DIRTY", dirty_kinds)
        self.assertNotIn("SOURCE-NOT-GIT", dirty_kinds)

        # Detached symlinked Git source must also refuse sync --no-pull
        (repo / "dirty.txt").unlink()
        _git(repo, "checkout", "-q", "--detach", "HEAD")
        det_sync = self.run_cli("sync", "--no-pull")
        self.assertNotEqual(det_sync.returncode, 0)
        self.assertIn("SOURCE-DETACHED", det_sync.stderr)

        # A symlink inside a Git repo pointing outside to a non-Git dir must not inherit outer repo
        plain = self.root / "plain"
        _write_skill(plain / "skills", "beta")
        escape_link = repo / "plain-link"
        escape_link.symlink_to(plain / "skills")
        mod = _load_skillbox_module()
        self.assertIsNone(mod.git_root(escape_link))

        # A regular file configured as a source path must emit SOURCE-MISSING (not inherit repo)
        file_src = repo / "README.md"
        file_src.write_text("not a dir\n", encoding="utf-8")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
            f"[sources.badfile]\npath = {json.dumps(str(file_src))}\npriority = 1\n"
        )
        file_doc = self.run_cli("doctor", "--strict", "--json")
        self.assertEqual(file_doc.returncode, 1)
        file_probs = json.loads(file_doc.stdout)["problems"]
        missing = [p for p in file_probs if p["kind"] == "SOURCE-MISSING" and p["where"] == "badfile"]
        self.assertEqual(len(missing), 1, file_probs)
        self.assertIn("not a directory", missing[0]["detail"])

    def test_source_git_problems_fails_closed_on_git_status_error(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_claude.mkdir(parents=True)
        repo = self.root / "repo"
        _write_skill(repo / "skills", "alpha")
        _init_git_repo_with_upstream(repo, self.root / "remotes" / "repo.git")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
            f"[sources.main]\npath = {json.dumps(str(repo / 'skills'))}\npriority = 1\n"
        )

        # Corrupt .git/index so `git status --porcelain` exits non-zero
        (repo / ".git" / "index").write_bytes(b"NOT_A_VALID_INDEX")
        raw_status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(raw_status.returncode, 0)

        sync_res = self.run_cli("sync", "--no-pull")
        self.assertNotEqual(sync_res.returncode, 0)
        self.assertIn("SOURCE-DIRTY", sync_res.stderr)

        doc_res = self.run_cli("doctor", "--strict", "--json")
        self.assertEqual(doc_res.returncode, 1)
        probs = json.loads(doc_res.stdout)["problems"]
        dirty = [p for p in probs if p["kind"] == "SOURCE-DIRTY"]
        self.assertEqual(len(dirty), 1, probs)
        self.assertIn("git status failed:", dirty[0]["detail"])

    def test_prune_dangling_protects_nested_single_skill_nested_dir_and_excluded(self) -> None:
        mod = _load_skillbox_module()
        r_claude = self.root / "roots" / "claude"
        r_ag = self.root / "roots" / "antigravity"
        r_claude.mkdir(parents=True)
        r_ag.mkdir(parents=True)

        parent = self.root / "skills"
        _write_skill(parent, "kept-parent-skill")
        role_dir = parent / "role-one"
        nested_dir = parent / "nested-pack"

        roots = {"claude": r_claude, "antigravity": r_ag}
        sources = [
            {
                "id": "parent",
                "path": parent,
                "priority": 1,
                "single_skill": None,
                "exclude": frozenset({"excluded-leaf"}),
                "hosts": frozenset({"claude", "antigravity"}),
            },
            {
                "id": "role-one",
                "path": role_dir,
                "priority": 10,
                "single_skill": "role-one",
                "exclude": frozenset(),
                "hosts": frozenset({"antigravity"}),
            },
            {
                "id": "nested",
                "path": nested_dir,
                "priority": 20,
                "single_skill": None,
                "exclude": frozenset(),
                "hosts": frozenset({"antigravity"}),
            },
        ]

        # Transiently absent nested single_skill and nested dir while parent exists
        (r_ag / "role-one").symlink_to(role_dir)
        (r_claude / "role-one").symlink_to(role_dir)
        (r_ag / "sub-skill").symlink_to(nested_dir / "sub-skill")
        (r_claude / "sub-skill").symlink_to(nested_dir / "sub-skill")
        # Excluded leaf removed from parent must also not be pruned
        (r_claude / "excluded-leaf").symlink_to(parent / "excluded-leaf")
        # Genuinely removed leaf owned by parent MUST still be pruned
        (r_claude / "removed-leaf").symlink_to(parent / "removed-leaf")

        cleaned = mod.prune_dangling(roots, sources, quiet=True)
        self.assertEqual(cleaned, 1)

        self.assertTrue((r_ag / "role-one").is_symlink(), "absent nested single_skill must not be pruned")
        self.assertTrue((r_claude / "role-one").is_symlink(), "host outside nested single_skill.hosts must not prune")
        self.assertTrue((r_ag / "sub-skill").is_symlink(), "absent nested dir source must not be pruned")
        self.assertTrue((r_claude / "sub-skill").is_symlink(), "host outside nested dir hosts must not prune")
        self.assertTrue((r_claude / "excluded-leaf").is_symlink(), "excluded dangling link must not be pruned")
        self.assertFalse((r_claude / "removed-leaf").is_symlink(), "genuinely removed parent leaf must be pruned")

    def test_target_source_prefers_most_specific_and_respects_single_skill_and_exclude(self) -> None:
        mod = _load_skillbox_module()
        parent = self.root / "skills"
        child = parent / "role-one"
        link = self.root / "roots" / "claude" / "role-one"
        sources = [
            {
                "id": "parent",
                "path": parent,
                "priority": 1,
                "single_skill": None,
                "exclude": frozenset(),
                "hosts": frozenset({"claude", "antigravity"}),
            },
            {
                "id": "role-one",
                "path": child,
                "priority": 10,
                "single_skill": "role-one",
                "exclude": frozenset(),
                "hosts": frozenset({"antigravity"}),
            },
        ]
        matched = mod._target_source(link, str(child), sources)
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], "role-one")

        # Same-path tie-break prefers source that claims the slot over one that excludes it
        tie_sources = [
            {
                "id": "excl",
                "path": parent,
                "priority": 1,
                "single_skill": None,
                "exclude": frozenset({"alpha"}),
                "hosts": frozenset({"claude"}),
            },
            {
                "id": "claim",
                "path": parent,
                "priority": 2,
                "single_skill": "alpha",
                "exclude": frozenset(),
                "hosts": frozenset({"claude"}),
            },
        ]
        tie_link = self.root / "roots" / "claude" / "alpha"
        tie_matched = mod._target_source(tie_link, str(parent / "alpha"), tie_sources)
        self.assertIsNotNone(tie_matched)
        self.assertEqual(tie_matched["id"], "claim")


if __name__ == "__main__":
    unittest.main(verbosity=2)
