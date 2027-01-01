"""Thin package entry point delegating to bin/skillbox.py.

Works identically from a repository checkout (editable install / PYTHONPATH)
and from a built wheel where setuptools packages `bin/` as `skillbox._bin`.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_IMPL: ModuleType | None = None


def _locate_script() -> Path:
    here = Path(__file__).resolve().parent
    candidates = (
        here / "_bin" / "skillbox.py",
        here.parent / "bin" / "skillbox.py",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "skillbox CLI script not found in package or repository checkout"
    )


def _load_impl() -> ModuleType:
    global _IMPL
    if _IMPL is None:
        script = _locate_script()
        spec = importlib.util.spec_from_file_location("skillbox._impl", script)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load skillbox implementation from {script}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(spec.name, None)
            raise
        _IMPL = module
    return _IMPL


VERSION: str = _load_impl().VERSION


def main() -> int | None:
    return _load_impl().main()
