"""Unit tests for the skillbox package wrapper (skillbox/__init__.py, cli.py, __main__.py)."""

from __future__ import annotations

import inspect
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import skillbox  # noqa: E402
import skillbox.cli as cli  # noqa: E402


class TestSkillboxCliPackage(unittest.TestCase):
    def test_load_impl_registers_sys_modules_and_caches(self) -> None:
        impl = cli._load_impl()
        self.assertIs(sys.modules.get("skillbox._impl"), impl)
        self.assertIs(inspect.getmodule(impl.main), impl)
        self.assertIs(cli._load_impl(), impl)
        self.assertEqual(skillbox.VERSION, impl.VERSION)
        self.assertEqual(set(skillbox.__all__), {"VERSION", "main"})

    def test_load_impl_cleans_sys_modules_on_exec_failure(self) -> None:
        saved_impl = cli._IMPL
        saved_mod = sys.modules.get("skillbox._impl")
        try:
            cli._IMPL = None
            sys.modules.pop("skillbox._impl", None)
            with tempfile.TemporaryDirectory() as td:
                bad_script = Path(td) / "skillbox.py"
                bad_script.write_text("raise RuntimeError(\"boom\")\n", encoding="utf-8")
                with mock.patch.object(cli, "_locate_script", return_value=bad_script):
                    with self.assertRaisesRegex(RuntimeError, "boom"):
                        cli._load_impl()
                self.assertNotIn("skillbox._impl", sys.modules)
                self.assertIsNone(cli._IMPL)
        finally:
            cli._IMPL = saved_impl
            if saved_mod is not None:
                sys.modules["skillbox._impl"] = saved_mod
            else:
                sys.modules.pop("skillbox._impl", None)

    def test_locate_script_precedence_and_missing_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg_dir = root / "skillbox"
            pkg_dir.mkdir()
            fake_cli = pkg_dir / "cli.py"
            fake_cli.write_text("# stub\n", encoding="utf-8")

            with mock.patch.object(cli, "__file__", str(fake_cli)):
                with self.assertRaises(FileNotFoundError):
                    cli._locate_script()

                checkout_script = root / "bin" / "skillbox.py"
                checkout_script.parent.mkdir()
                checkout_script.write_text("# checkout\n", encoding="utf-8")
                self.assertEqual(cli._locate_script(), checkout_script.resolve())

                wheel_script = pkg_dir / "_bin" / "skillbox.py"
                wheel_script.parent.mkdir()
                wheel_script.write_text("# wheel\n", encoding="utf-8")
                self.assertEqual(cli._locate_script(), wheel_script.resolve())

    def test_python_m_skillbox_version_and_error_exit(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT)
        ok = subprocess.run(
            [sys.executable, "-m", "skillbox", "--version"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn(skillbox.VERSION, ok.stdout)

        with tempfile.TemporaryDirectory() as td:
            env["SKILLBOX_MANIFEST"] = str(Path(td) / "skills.toml")
            bad = subprocess.run(
                [sys.executable, "-m", "skillbox", "status", "--bogus"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
