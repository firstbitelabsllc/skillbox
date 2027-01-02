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
import resource
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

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


def _child_cpu_seconds() -> float:
    """CPU time used so far by finished child processes, Git included.

    Unlike a clock, it does not grow while a busy machine makes them wait.
    """
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return used.ru_utime + used.ru_stime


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

    def test_what_was_typed_is_used_or_refused_before_anything_is_touched(self) -> None:
        mod = _load_skillbox_module()
        runtime = self.root / "claude"
        runtime.mkdir()
        plain = self.root / "plain"
        _write_skill(plain, "alpha")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(runtime))}\n\n[sources.plain]\npath = {json.dumps(str(plain))}\n"
        )
        before = self.manifest.read_text(encoding="utf-8")
        (runtime / "alpha").symlink_to(plain / "alpha")

        for args, reason in (
            (("rm", "alpha", "beta"), "rm does not take: beta"),
            (("update", "plain"), "update does not take: plain"),
            (("doctor", "srcub"), "doctor does not take: srcub"),
            (("doctor", "scrub"), "doctor does not take: scrub"),
            (("init", str(plain)), f"init does not take: {plain}"),
            (("init", "--force", str(plain)), f"init does not take: {plain}"),
            (("sync", "--no-pull", "alpha"), "sync does not take: alpha"),
            (("source", "rm", "plain", "other"), "source rm does not take: other"),
            (("scrub", "alpha", "beta"), "scrub does not take: beta"),
            (("rm",), "rm needs <name>"),
            (("rm", ""), "empty argument for rm"),
            (("scrub", ""), "empty argument for scrub"),
            (("source", "add", "mate"), "source add needs <path>"),
            (("add", "alpha", "--source", ""), "--source needs a value"),
            (("add", "alpha", "--source", "a", "--source", "b"), "--source is given twice"),
            (("audit",), "unknown or incomplete command: 'audit'"),
        ):
            with self.subTest(args=args):
                res = self.run_cli(*args)
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, "")
                self.assertIn(reason, res.stderr)
                # Refused while reading the command line, not by a later step.
                with self.assertRaises(SystemExit) as refused:
                    mod._parse_args(list(args))
                self.assertIn(reason, str(refused.exception))
                self.assertEqual(self.manifest.read_text(encoding="utf-8"), before)
                self.assertTrue((runtime / "alpha").is_symlink())
        self.assertEqual(list(self.state.iterdir()), [], "a refused command took the lock or wrote state")

        help_res = self.run_cli("source", "--help", manifest=self.root / "missing.toml")
        self.assertEqual(help_res.returncode, 0, help_res.stderr)

    def test_options_work_before_or_after_the_name(self) -> None:
        mod = _load_skillbox_module()
        for before, after in (
            (["new", "--repo", "mate", "a"], ["new", "a", "--repo", "mate"]),
            (["add", "--source", "mate", "a"], ["add", "a", "--source", "mate"]),
            (["retire", "--source", "mate", "a"], ["retire", "a", "--source", "mate"]),
            (["promote", "--to", "org", "a"], ["promote", "a", "--to", "org"]),
            (["scrub", "--json", "--to", "org", "a"], ["scrub", "a", "--to", "org", "--json"]),
            (["source", "add", "--priority", "5", "a", "/p"], ["source", "add", "a", "/p", "--priority", "5"]),
        ):
            self.assertEqual(mod._parse_args(before), mod._parse_args(after))

        plain = self.root / "plain"
        _write_skill(plain, "alpha")
        runtime = self.root / "claude"
        runtime.mkdir()
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(runtime))}\n\n[sources.mate]\npath = {json.dumps(str(plain))}\n"
        )
        added = self.run_cli("add", "--source", "mate", "alpha")
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual(os.readlink(runtime / "alpha"), str(plain / "alpha"))
        for args in (("scrub", "--to", "org", "ghost"), ("scrub", "ghost", "--to", "org")):
            self.assertIn("not found: ghost", self.run_cli(*args).stderr)

    def test_every_command_has_a_handler_and_help_text(self) -> None:
        mod = _load_skillbox_module()
        self.assertLessEqual(mod._MUTATING_COMMANDS, mod._COMMANDS.keys())
        for command, (words, options) in mod._COMMANDS.items():
            help_lines = [line for line in mod.__doc__.splitlines() if line.startswith(f"  skillbox {command} ")]
            self.assertTrue(help_lines, command)
            for token in (*words, *options):
                self.assertIn(token, " ".join(help_lines), command)
            if command != "init":  # init runs before the dispatcher
                self.assertIn(f'command == "{command}"', BIN_PATH.read_text(encoding="utf-8"))

    def test_older_python_gets_a_plain_message(self) -> None:
        # None in sys.modules makes `import tomllib` fail as it does before Python 3.11.
        res = subprocess.run(
            [sys.executable, "-c",
             "import runpy, sys; sys.modules['tomllib'] = None; "
             "runpy.run_path(sys.argv[1], run_name='__main__')", str(BIN_PATH)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("skillbox needs Python 3.11 or newer", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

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

    def test_single_skill_and_relative_roots_fail_closed_before_disk_writes(self) -> None:
        roots_dir = self.root / "roots"
        r_claude = roots_dir / "claude"
        r_claude.mkdir(parents=True)
        solo = self.root / "solo-skill"
        solo.mkdir()
        (solo / "SKILL.md").write_text("---\nname: solo\ndescription: test\n---\n# solo\n", encoding="utf-8")

        # single_skill traversal must fail before sync can write outside runtime root
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
            f"[sources.evil]\npath = {json.dumps(str(solo))}\n"
            "priority = 1\nsingle_skill = '../escaped-slot'\n"
        )
        sync_res = self.run_cli("sync", "--no-pull")
        self.assertNotEqual(sync_res.returncode, 0, "traversal single_skill unexpectedly succeeded")
        self.assertIn("invalid skill name", sync_res.stderr)
        self.assertFalse((roots_dir / "escaped-slot").exists())
        self.assertFalse((roots_dir / "escaped-slot").is_symlink())

        # Empty, absolute, spaced, and non-string single_skill values must all fail closed
        bad_single_skills = [
            ("empty", "''"),
            ("absolute", "'/etc/passwd'"),
            ("spaces", "'bad name'"),
            ("int", "123"),
            ("bool", "true"),
        ]
        for label, raw_val in bad_single_skills:
            self.write_manifest(
                f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
                f"[sources.evil]\npath = {json.dumps(str(solo))}\n"
                f"priority = 1\nsingle_skill = {raw_val}\n"
            )
            res = self.run_cli("list")
            self.assertNotEqual(res.returncode, 0, f"single_skill {label} should fail closed")

        # Direct source_skills helper must also enforce require_name on single_skill
        mod = _load_skillbox_module()
        with self.assertRaises(SystemExit):
            mod.source_skills({"path": solo, "single_skill": "../escaped-slot"})

        # Relative [roots] paths must fail closed
        for label, raw_root in (("relative", "'rel/claude'"), ("dotdot", "'../escaped-root'")):
            self.write_manifest(
                f"[roots]\nclaude = {raw_root}\n\n"
                f"[sources.ok]\npath = {json.dumps(str(solo))}\npriority = 1\nsingle_skill = 'solo'\n"
            )
            res = self.run_cli("list")
            self.assertNotEqual(res.returncode, 0, f"relative root {label} should fail closed")
            self.assertIn("relative path", res.stderr)

    def test_source_skills_rejects_invalid_directory_names(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_claude.mkdir(parents=True)
        src = self.root / "plain-source"
        _write_skill(src, "good-skill")
        # Non-skill folder with spaces (no SKILL.md) must be ignored cleanly
        (src / "my notes").mkdir()
        (src / "my notes" / "README.md").write_text("notes\n", encoding="utf-8")

        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\n\n"
            f"[sources.plain]\npath = {json.dumps(str(src))}\npriority = 1\n"
        )
        ok = self.run_cli("sync", "--no-pull")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertTrue((r_claude / "good-skill").is_symlink())

        # Any folder containing SKILL.md with an invalid skill name must fail closed before mounting
        for bad_name in ("bad name", "-leading-dash", "foo..bar", "x" * 65):
            bad_src = self.root / f"bad-src-{abs(hash(bad_name))}"
            _write_skill(bad_src, "clean-peer")
            _write_skill(bad_src, bad_name)
            bad_root = self.root / f"bad-root-{abs(hash(bad_name))}"
            bad_root.mkdir()
            self.write_manifest(
                f"[roots]\nclaude = {json.dumps(str(bad_root))}\n\n"
                f"[sources.bad]\npath = {json.dumps(str(bad_src))}\npriority = 1\n"
            )
            res = self.run_cli("sync", "--no-pull")
            self.assertNotEqual(res.returncode, 0, f"invalid dir {bad_name!r} should fail closed")
            self.assertIn("invalid skill name", res.stderr)
            self.assertEqual(list(bad_root.iterdir()), [], f"nothing should mount when {bad_name!r} fails")

    def test_case_insensitive_collisions_shadow_without_clobbering_priority(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_codex = self.root / "roots" / "codex"
        r_claude.mkdir(parents=True)
        r_codex.mkdir(parents=True)

        hi_src = self.root / "hi-src"
        lo_src = self.root / "lo-src"
        other_src = self.root / "other-src"
        hi_skill = _write_skill(hi_src, "MySkill", "from high priority")
        _write_skill(lo_src, "myskill", "from low priority")
        _write_skill(lo_src, "myexternal", "should not override external")
        other_src.mkdir()

        self.write_manifest(
            "external = ['MyExternal']\n\n"
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\ncodex = {json.dumps(str(r_codex))}\n\n"
            f"[sources.hi]\npath = {json.dumps(str(hi_src))}\npriority = 1\n\n"
            f"[sources.lo]\npath = {json.dumps(str(lo_src))}\npriority = 10\n\n"
            f"[sources.other]\npath = {json.dumps(str(other_src))}\npriority = 20\n"
        )

        sync_res = self.run_cli("sync", "--no-pull")
        self.assertEqual(sync_res.returncode, 0, sync_res.stderr)
        self.assertIn("1 skills resolved", sync_res.stdout)

        # Winning high-priority target must stay mounted without being clobbered by lower-priority myskill
        for root in (r_claude, r_codex):
            entries = [p.name for p in root.iterdir()]
            self.assertEqual(entries, ["MySkill"])
            self.assertEqual(os.readlink(root / "MySkill"), str(hi_skill))

        # Non-strict doctor must be clean (0 blocking, 0 DRIFTED) while surfacing SHADOWED
        doc_res = self.run_cli("doctor", "--json")
        self.assertEqual(doc_res.returncode, 0, doc_res.stdout)
        doc = json.loads(doc_res.stdout)
        self.assertEqual(doc["blocking"], 0, doc["problems"])
        kinds = {p["kind"] for p in doc["problems"]}
        self.assertNotIn("DRIFTED", kinds)
        shadowed = [p for p in doc["problems"] if p["kind"] == "SHADOWED"]
        self.assertEqual(len(shadowed), 1, doc["problems"])
        self.assertEqual(shadowed[0]["where"], "MySkill")
        self.assertIn("hi wins; shadowed: ['lo']", shadowed[0]["detail"])

        # Promoting the lower-priority mixed-case shadow must also be refused
        promo = self.run_cli("promote", "myskill", "--to", "other")
        self.assertNotEqual(promo.returncode, 0)
        self.assertIn("shadowed across sources", promo.stderr)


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

        # A slot taken by a real folder is named and left alone; the other slot is still relinked.
        (r_claude / "promotable").unlink()
        (r_claude / "promotable").mkdir()
        partly = self.run_cli("promote", "promotable", "--to", "team")
        self.assertEqual(partly.returncode, 0, partly.stderr)
        self.assertIn(f"skip claude/promotable: {r_claude / 'promotable'} is a real file or folder", partly.stdout)
        self.assertFalse((r_claude / "promotable").is_symlink())
        self.assertEqual(os.readlink(r_codex / "promotable"), str(team_repo / "skills" / "promotable"))
        self.assertEqual(self.run_cli("promote", "promotable", "--to", "personal").returncode, 0)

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


class TestMessagesSayWhatHappens(SkillboxTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.runtime = self.root / "roots" / "claude"
        self.runtime.mkdir(parents=True)
        self.repo = self.root / "repo"
        _write_skill(self.repo / "skills", "alpha")
        _init_git_repo_with_upstream(self.repo, self.root / "remotes" / "repo.git")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(self.runtime))}\n\n"
            f"[sources.personal]\npath = {json.dumps(str(self.repo / 'skills'))}\npriority = 1\n"
        )

    def test_source_add_says_the_next_sync_links_everything(self) -> None:
        mate = self.root / "mate"
        _write_skill(mate, "matea")
        _write_skill(mate, "mateb")
        added = self.run_cli("source", "add", "mate", str(mate))
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertIn("the next `skillbox sync` links its skills", added.stdout)
        self.assertIn('exclude = ["skill-name"] under [sources.mate]', added.stdout)
        self.assertEqual(list(self.runtime.iterdir()), [])

        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        self.assertEqual({link.name for link in self.runtime.iterdir()}, {"alpha", "matea", "mateb"})

        dotted = self.run_cli("source", "add", "my.team", str(mate))
        self.assertIn('exclude = ["skill-name"] under [sources."my.team"]', dotted.stdout)

    def test_source_add_and_rm_say_what_happens_to_a_shared_name(self) -> None:
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        own = os.readlink(self.runtime / "alpha")
        mate = self.root / "mate"
        _write_skill(mate, "alpha")
        _write_skill(mate, "only-mate")
        added = self.run_cli("source", "add", "mate", str(mate), "--priority", "0")
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertIn("the lower priority number wins", added.stdout)
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        self.assertEqual(os.readlink(self.runtime / "alpha"), str(mate / "alpha"))

        removed = self.run_cli("source", "rm", "mate")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("moves a name another source also provides to that source", removed.stdout)
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        self.assertEqual(os.readlink(self.runtime / "alpha"), own)
        self.assertEqual(os.readlink(self.runtime / "only-mate"), str(mate / "only-mate"))
        problems = json.loads(self.run_cli("doctor", "--json").stdout)["problems"]
        self.assertEqual([p["where"] for p in problems if p["kind"] == "UNMANAGED"], ["only-mate"])

    def test_rm_succeeds_when_a_source_holds_a_badly_named_folder(self) -> None:
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        mate = self.root / "mate"
        _write_skill(mate, "one")
        self.assertEqual(self.run_cli("source", "add", "mate", str(mate)).returncode, 0)
        _write_skill(mate, "My Skill")  # what a `git pull` of a teammate's folder can bring in

        removed = self.run_cli("rm", "alpha")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse((self.runtime / "alpha").is_symlink())
        self.assertIn("under [sources.personal] in", removed.stdout)
        self.assertIn("could not check whether [sources.mate] links alpha again: invalid skill name", removed.stdout)

    def test_rm_points_to_the_spelling_that_is_linked(self) -> None:
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        if (self.runtime / "ALPHA").is_symlink():
            self.skipTest("this filesystem ignores case, so `rm ALPHA` removes the link itself")
        wrong = self.run_cli("rm", "ALPHA")
        self.assertEqual(wrong.returncode, 0, wrong.stderr)
        self.assertIn("it is linked as alpha: run `skillbox rm alpha`", wrong.stdout)
        self.assertNotIn("add it to exclude", wrong.stdout)
        self.assertTrue((self.runtime / "alpha").is_symlink())

    def test_rm_says_sync_brings_the_skill_back_unless_excluded(self) -> None:
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        removed = self.run_cli("rm", "alpha")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("`skillbox sync` can link alpha again", removed.stdout)
        self.assertIn("[sources.personal]", removed.stdout)
        self.run_cli("sync", "--no-pull")
        self.assertTrue((self.runtime / "alpha").is_symlink())

        # Following the advice works, and then there is nothing left to warn about.
        with self.manifest.open("a", encoding="utf-8") as f:
            f.write('exclude = ["alpha"]\n')
        self.assertNotIn("can link alpha again", self.run_cli("rm", "alpha").stdout)
        self.run_cli("sync", "--no-pull")
        self.assertFalse((self.runtime / "alpha").is_symlink())

        # The same for a source name with a dot: the hint must name the table the manifest really has.
        mate = self.root / "mate"
        _write_skill(mate, "one")
        self.assertEqual(self.run_cli("source", "add", "my.team", str(mate)).returncode, 0)
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        table = self.run_cli("rm", "one").stdout.partition("to exclude under ")[2].partition(" in ")[0]
        lines = self.manifest.read_text(encoding="utf-8").splitlines()
        self.assertIn(table, lines)
        lines.insert(lines.index(table) + 1, 'exclude = ["one"]')
        self.write_manifest("\n".join(lines) + "\n")
        self.assertEqual(self.run_cli("sync", "--no-pull").returncode, 0)
        self.assertFalse((self.runtime / "one").is_symlink())

    def test_diff_shows_a_brand_new_skill_without_touching_the_index(self) -> None:
        made = self.run_cli("new", "fresh")
        self.assertEqual(made.returncode, 0, made.stderr)
        (self.repo / "skills" / "fresh" / "notes with space.txt").write_text("caf\u00e9 note\n", encoding="utf-8")
        index = self.repo / ".git" / "index"
        before = index.read_bytes()
        diff = self.run_cli("diff", "fresh")
        self.assertEqual(diff.returncode, 0, diff.stderr)
        self.assertIn("+name: fresh", diff.stdout)
        self.assertIn("+caf\u00e9 note", diff.stdout)
        self.assertNotIn("no uncommitted changes", diff.stdout)
        self.assertEqual(index.read_bytes(), before)
        self.assertIn("no uncommitted changes", self.run_cli("diff", "alpha").stdout)

        # A repository with no commit yet: staged and unstaged files both count.
        unborn = self.root / "unborn"
        _write_skill(unborn / "skills", "first")
        _git(unborn, "init", "-q", "-b", "main")
        _git(unborn, "add", "-A")
        self.assertEqual(self.run_cli("source", "add", "unborn", str(unborn)).returncode, 0)
        self.assertIn("+name: first", self.run_cli("diff", "first").stdout)

    def test_refused_sync_names_the_folder_and_the_reason(self) -> None:
        note = self.repo / "note.txt"
        note.write_text("half done\n", encoding="utf-8")
        dirty = self.run_cli("sync", "--no-pull")
        self.assertNotEqual(dirty.returncode, 0)
        self.assertIn(f"SOURCE-DIRTY personal: {self.repo} has uncommitted source changes", dirty.stderr)
        note.unlink()

        shutil.rmtree(self.root / "remotes" / "repo.git")
        offline = self.run_cli("sync")
        self.assertNotEqual(offline.returncode, 0)
        self.assertIn("a source could not be updated", offline.stderr)
        self.assertIn(f"{self.repo}: fatal: ", offline.stderr)

        gone = self.root / "gone"
        with self.manifest.open("a", encoding="utf-8") as f:
            f.write(f"\n[sources.gone]\npath = {json.dumps(str(gone))}\npriority = 2\n")
        missing = self.run_cli("sync", "--no-pull")
        self.assertIn(f"SOURCE-MISSING gone: {gone} does not exist", missing.stderr)

        second = self.root / "roots" / "cursor"
        second.mkdir()
        (second / "alpha").symlink_to(self.repo / "skills" / "alpha")
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(self.runtime))}\ncursor = {json.dumps(str(second))}\n\n"
            f"[sources.personal]\npath = {json.dumps(str(self.repo / 'skills'))}\nhosts = ['claude']\n"
        )
        off_host = self.run_cli("sync", "--no-pull")
        self.assertIn(f"{second / 'alpha'} (cursor)", off_host.stderr)
        self.assertEqual(list(self.runtime.iterdir()), [])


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

    def _path_shadows(self, *command: str, path: str) -> list[str]:
        res = subprocess.run(
            [*command, "doctor", "--strict", "--json"],
            env={
                **os.environ,
                "HOME": str(self.home),
                "SKILLBOX_MANIFEST": str(self.manifest),
                "SKILLBOX_STATE_DIR": str(self.state),
                "PATH": f"{path}:/usr/bin:/bin",
            },
            capture_output=True,
            text=True,
        )
        shadows = [p["detail"] for p in json.loads(res.stdout)["problems"] if p["kind"] == "PATH-SHADOW"]
        self.assertEqual(res.returncode, 1 if shadows else 0, res.stdout)
        return shadows

    def test_path_shadow_means_typing_skillbox_starts_another_program(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_claude.mkdir(parents=True)
        self.write_manifest(f"[roots]\nclaude = {json.dumps(str(r_claude))}\n")
        ours = self.root / "ours"
        rival = self.root / "rival"
        ours.mkdir()
        rival.mkdir()
        launcher = ours / "skillbox"
        launcher.symlink_to(BIN_PATH)
        (rival / "skillbox").write_text("#!/bin/sh\necho rival\n", encoding="utf-8")
        (rival / "skillbox").chmod(0o755)

        run = (sys.executable, str(launcher))
        self.assertEqual(self._path_shadows(*run, path=str(ours)), [])
        self.assertEqual(self._path_shadows(*run, path=f"{ours}:{rival}"), [])
        blocked = self._path_shadows(*run, path=f"{rival}:{ours}")
        self.assertEqual(len(blocked), 1)
        self.assertIn(str(rival / "skillbox"), blocked[0])

        # Homebrew keeps npm programs beside its Python. A checkout run by that
        # Python must still report the rival, neighbour or not.
        mod = _load_skillbox_module()
        with mock.patch.object(sys, "executable", str(rival / "python3")), \
                mock.patch.dict(os.environ, {"PATH": str(rival)}):
            self.assertEqual(mod.other_skillbox_on_path(), str(rival / "skillbox"))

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


class TestFirstRun(SkillboxTestCase):
    def test_init_creates_missing_folders_and_accepts_a_repository_root(self) -> None:
        (self.home / ".claude").mkdir()
        (self.home / ".cursor" / "skills").mkdir(parents=True)
        repo = self.root / "repo"
        _write_skill(repo / "skills", "alpha")
        folder = self.home / ".claude" / "skills"

        preview = self.run_cli("init", "--dry-run", "--source", str(repo))
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn(f"# init would also create the missing folder {folder}\n", preview.stdout)
        self.assertNotIn(str(self.home / ".cursor"), preview.stdout)
        parsed = tomllib.loads(preview.stdout)  # redirected output is a valid manifest
        self.assertEqual(parsed["sources"]["personal"]["path"], str(repo / "skills"))
        self.assertFalse(folder.exists())
        self.assertFalse(self.manifest.exists())

        made = self.run_cli("init", "--source", str(repo))
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertIn(f"created {folder}\n", made.stdout)
        self.assertTrue(folder.is_dir())
        self.assertEqual(tomllib.loads(self.manifest.read_text(encoding="utf-8")), parsed)

    def test_init_says_when_the_source_has_no_skills(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        res = self.run_cli("init", "--source", str(empty))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("no skills there yet", res.stdout)

    def test_init_writes_no_manifest_when_a_folder_cannot_be_created(self) -> None:
        (self.home / ".claude").mkdir()
        blocker = self.home / ".claude" / "skills"
        blocker.write_text("a file, not a folder\n", encoding="utf-8")
        res = self.run_cli("init")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(str(blocker), res.stderr)
        self.assertFalse(self.manifest.exists())
        self.assertEqual(blocker.read_text(encoding="utf-8"), "a file, not a folder\n")

    def test_init_keeps_a_manifest_that_appears_while_it_waits_for_the_lock(self) -> None:
        mod = _load_skillbox_module()

        @contextmanager
        def someone_else_was_first():
            self.write_manifest("# theirs\n")
            yield

        with mock.patch.object(mod, "MANIFEST", self.manifest), \
                mock.patch.object(mod, "CONFIG_DIR", self.state), \
                mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch.object(mod, "mutation_lock", someone_else_was_first), \
                self.assertRaisesRegex(SystemExit, "already exists"):
            mod.cmd_init()
        self.assertEqual(self.manifest.read_text(encoding="utf-8"), "# theirs\n")

    def test_init_force_keeps_the_old_manifest_and_a_linked_manifest_stays_linked(self) -> None:
        tracked = self.root / "dotfiles" / "skills.toml"
        tracked.parent.mkdir()
        tracked.write_text("# mine, first\n", encoding="utf-8")
        self.manifest.symlink_to(tracked)

        self.addCleanup(os.umask, os.umask(0o022))  # the usual one: new files are readable by everyone
        first = self.run_cli("init", "--force")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(os.readlink(self.manifest), str(tracked))
        self.assertIn("[roots]", tracked.read_text(encoding="utf-8"))
        self.assertEqual((self.state / "skills.toml.bak1").read_text(encoding="utf-8"), "# mine, first\n")
        self.assertIn(str(self.state / "skills.toml.bak1"), first.stdout)
        # The copy is as private as the manifest that `init` writes.
        self.assertEqual((self.state / "skills.toml.bak1").stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in tracked.parent.iterdir()], ["skills.toml"])

        # A write cut off halfway leaves the file the link names whole, and no scraps beside it.
        whole = tracked.read_text(encoding="utf-8")
        mod = _load_skillbox_module()
        with mock.patch.object(mod, "MANIFEST", self.manifest), \
                mock.patch.object(mod, "CONFIG_DIR", self.state), \
                mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch.object(mod.os, "fsync", side_effect=OSError(28, "No space left on device")), \
                self.assertRaisesRegex(SystemExit, "No space left on device; it was not changed"):
            mod.cmd_init(force=True)
        self.assertEqual(tracked.read_text(encoding="utf-8"), whole)
        self.assertEqual([p.name for p in tracked.parent.iterdir()], ["skills.toml"])
        self.assertTrue(self.manifest.is_symlink())
        (self.state / "skills.toml.bak2").unlink()

        tracked.write_text("# mine, second\n", encoding="utf-8")
        self.assertEqual(self.run_cli("init", "--force").returncode, 0)
        self.assertEqual((self.state / "skills.toml.bak1").read_text(encoding="utf-8"), "# mine, first\n")
        self.assertEqual((self.state / "skills.toml.bak2").read_text(encoding="utf-8"), "# mine, second\n")

        tracked.unlink()  # a dangling link is a mistake to report, not a free slot
        dangling = self.run_cli("init", "--force")
        self.assertNotEqual(dangling.returncode, 0)
        self.assertIn("link to a missing file", dangling.stderr)
        self.assertTrue(self.manifest.is_symlink())

    def test_init_force_refuses_a_linked_manifest_that_source_add_refuses(self) -> None:
        outside = self.root / "outside" / "skills.toml"
        outside.parent.mkdir()
        outside.write_text("# not yours to rewrite\n", encoding="utf-8")
        linked = self.home / ".skillbox" / "skills.toml"
        linked.parent.mkdir()
        linked.symlink_to(outside)

        preview = self.run_cli("init", "--force", "--dry-run", "--json", manifest=linked)
        self.assertFalse(json.loads(preview.stdout)["would_write"])
        res = self.run_cli("init", "--force", "--json", manifest=linked)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("escapes home directory", json.loads(res.stdout)["error"])
        self.assertEqual(outside.read_text(encoding="utf-8"), "# not yours to rewrite\n")
        self.assertEqual(os.readlink(linked), str(outside))
        self.assertEqual(list(self.state.glob("skills.toml.bak*")), [])

    def test_init_refuses_a_badly_named_skill_folder_and_still_answers_in_json(self) -> None:
        source = self.root / "src"
        _write_skill(source, "My Skill")
        res = self.run_cli("init", "--json", "--source", str(source))
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("invalid skill name", json.loads(res.stdout)["error"])
        self.assertIn(str(source), json.loads(res.stdout)["error"])
        self.assertFalse(self.manifest.exists())

    def test_init_refuses_a_short_option_as_the_source_path(self) -> None:
        refused = self.run_cli("init", "--source", "-n")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--source needs a path", refused.stderr)
        self.assertFalse(self.manifest.exists())
        self.assertEqual(self.run_cli("init", "--dry-run", "--source", "./-n").returncode, 0)

    def test_rm_hint_matches_names_the_way_sync_does(self) -> None:
        runtime = self.root / "roots" / "claude"
        runtime.mkdir(parents=True)
        _write_skill(self.root / "one", "Alpha")
        _write_skill(self.root / "two", "alpha")
        tables = (f"[roots]\nclaude = {json.dumps(str(runtime))}\n"
                  f"[sources.one]\npath = {json.dumps(str(self.root / 'one'))}\npriority = 1\n"
                  f"[sources.two]\npath = {json.dumps(str(self.root / 'two'))}\npriority = 2\n")
        self.write_manifest(tables)
        hint = self.run_cli("rm", "Alpha").stdout
        self.assertIn('under [sources.one] and [sources.two] (spelled "alpha" there) in', hint)

        self.write_manifest('external = ["ALPHA"]\n' + tables)
        self.assertNotIn("can link Alpha again", self.run_cli("rm", "Alpha").stdout)

    def test_sync_names_missing_folders_and_blocked_slots(self) -> None:
        r_claude = self.root / "roots" / "claude"
        r_codex = self.root / "roots" / "codex"
        r_claude.mkdir(parents=True)
        plain = self.root / "plain"
        _write_skill(plain, "alpha")
        _write_skill(plain, "beta")
        (r_claude / "alpha").mkdir()
        self.write_manifest(
            f"[roots]\nclaude = {json.dumps(str(r_claude))}\ncodex = {json.dumps(str(r_codex))}\n\n"
            f"[sources.plain]\npath = {json.dumps(str(plain))}\npriority = 1\n"
        )
        res = self.run_cli("sync", "--no-pull")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.count(str(r_codex)), 1, res.stdout)
        self.assertIn(f"skip codex: skills folder is missing, nothing was linked there: {r_codex}", res.stdout)
        self.assertIn(f"skip claude/alpha: {r_claude / 'alpha'} is a real file or folder", res.stdout)
        self.assertIn("2 skills resolved · linked=1 ", res.stdout)
        self.assertTrue((r_claude / "alpha").is_dir() and not (r_claude / "alpha").is_symlink())

        blocked = self.run_cli("add", "alpha")
        self.assertNotIn("already mounted everywhere", blocked.stdout)

        # A slot that fills up between the look and the link is named too, also to a quiet caller.
        mod = _load_skillbox_module()
        with mock.patch.object(mod.Path, "symlink_to", side_effect=FileExistsError):
            self.assertEqual(mod.link_one({"claude": r_claude}, "late", plain / "beta", quiet=True),
                             (0, 0, ["skip claude/late: entry appeared while linking"]))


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

        cpu_before = _child_cpu_seconds()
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
        cpu_used = _child_cpu_seconds() - cpu_before
        self.assertEqual(doc_res.returncode, 0, doc_res.stdout)
        doc = json.loads(doc_res.stdout)
        self.assertEqual(doc["skills_installed"], 150)
        self.assertEqual(doc["blocking"], 0)
        self.assertEqual(doc["problems"], [])
        # Measured at 3 to 4 seconds of CPU on a Mac with a load of 80 to 170.
        self.assertLess(cpu_used, 20.0, f"150x6 sync+status+strict doctor used {cpu_used:.2f}s of CPU")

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
