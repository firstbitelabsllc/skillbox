#!/usr/bin/env python3
"""skillbox: a local toolbox for your AI coding-agent skills.

One SKILL.md folder, symlink-fanned into every runtime so every tool reads the same files.

Commands:
  skillbox init [--dry-run] [--force] [--json] [--source PATH]
                                     detect installed agent roots, create their missing skills
                                     folders and write ~/.skillbox/skills.toml
  skillbox status [--json]           read-only summary of roots, sources, skill count, and parity health
  skillbox list                      installed skills with their resolved source
  skillbox new <name> [--repo ID]    scaffold a new skill (default: your own repo) and link it everywhere
  skillbox add <name> [--source ID]  symlink an existing source skill into every runtime root
  skillbox rm <name>                 unlink it from every runtime (source folder untouched); the next
                                     sync can link it again unless every source that has it excludes it
  skillbox retire <name> --source ID safely park globally or host-excluded mounts; refuses foreign or replacement mounts
  skillbox promote <name> --to ID    move the skill to another source repo (reversible) and relink
  skillbox promote <name> --to org   emit a plugin manifest + print the DRAFT marketplace PR (never sends)
  skillbox source add <id> <path> [--priority N]
                                     add a local source repo (e.g. a teammate's clone); the next sync
                                     links its skills; `source rm <id>` removes the entry
  skillbox source rm <id>            remove a source block from the manifest (leaves mounts untouched)
  skillbox diff <name>               the skill's uncommitted git diff, new files included
  skillbox log <name>                the skill's commit history (recent versions of the folder)
  skillbox doctor [--json] [--strict] drift/parity + source health; strict refuses informational conflicts
  skillbox scrub [<name>] [--to ID] [--dry-run] [--json]
                                     audit private boundaries (KEEP-PRIVATE / .keep-private / private suffixes)
  skillbox sync [--no-pull]          pull Git sources unless --no-pull; relink winners + prune
  skillbox update [--dry-run]        pull Git sources, or fetch-only preview with --dry-run
  skillbox --version                 print version without reading the manifest
  skillbox --help | <command> --help show this help without reading the manifest or touching the fleet

Manifest: ~/.skillbox/skills.toml  (override with $SKILLBOX_MANIFEST for tests).

Tier is never a stored flag: it is which source repo holds the folder. `new`
lands in your own repo by default; `promote` is the one deliberate sharing
verb. Codex reads ~/.agents/skills; ~/.codex/skills is Cursor-compat only.
"""
import ctypes
import errno
import fcntl
import hashlib
import itertools
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
try:
    import tomllib
except ModuleNotFoundError:
    sys.exit("skillbox needs Python 3.11 or newer; this is Python "
             + ".".join(map(str, sys.version_info[:3])))

# Single source of truth for the public release identity (`skillbox --version`).
VERSION = "1.1.1"

# Config is overridable via $SKILLBOX_MANIFEST so the test harness can point at a
# hermetic sandbox manifest (with fake roots + fake source repos) and never touch
# the real fleet. Mutation state normally lives beside the manifest; callers
# reading a manifest from a source-controlled checkout can redirect that state
# with $SKILLBOX_STATE_DIR so the checkout remains clean.
MANIFEST = Path(os.environ.get("SKILLBOX_MANIFEST", str(Path.home() / ".skillbox" / "skills.toml")))
CONFIG_DIR = Path(os.environ.get("SKILLBOX_STATE_DIR", str(MANIFEST.parent))).expanduser()

# `new` puts a skill in your own repo by default (first-wins overlay means a
# shared same-name skill still wins unless you give yours a unique name, e.g. a
# `-mine` suffix). Override the default source id via $SKILLBOX_DEFAULT_SOURCE.
DEFAULT_NEW_SOURCE = os.environ.get("SKILLBOX_DEFAULT_SOURCE", "personal")


# Optional org plugin marketplace for `promote --to org` (the Claude Code plugin
# marketplace convention). Set $SKILLBOX_ORG_REPO to your "owner/repo"; unset
# disables the org off-ramp. DRAFT PR only, never auto-sent.
ORG_REPO = os.environ.get("SKILLBOX_ORG_REPO", "")

# A skill name becomes BOTH a directory under a source repo and a symlink leaf in
# each runtime root, so it must be one safe path segment: never something that
# escapes via "/", "..", or an absolute path (Path("/src") / "/etc/x" == "/etc/x").
# Shape mirrors the marketplace's kebab-case plugin names; the guard is the security wall.
_VALID_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_VALID_SUFFIX = re.compile(r"^[A-Za-z0-9._-]+$")

# Private-boundary markers: skills carrying these must never promote to shared/org targets.
_KEEP_PRIVATE_RE = re.compile(
    r"KEEP[- ]PRIVATE|keep-private\s*:\s*true|visibility\s*:\s*private", re.I)
_DEFAULT_PRIVATE_SUFFIXES = ("-private", "-local")

_BLOCKING_DOCTOR_KINDS = {
    "BROKEN", "MISSING", "DRIFTED", "MISSING-ROOT", "PARITY", "OCCUPIED",
    "LEGACY-RECOVERY", "SOURCE-MISSING",
}
_STRICT_BLOCKING_DOCTOR_KINDS = _BLOCKING_DOCTOR_KINDS | {
    "SOURCE-DIRTY", "SOURCE-DETACHED", "SOURCE-WORKTREE",
    "SOURCE-AHEAD", "SOURCE-BEHIND", "SOURCE-DIVERGED",
    "UNMANAGED", "SHADOWED", "PATH-SHADOW", "SOURCE-NOT-GIT",
    "SOURCE-NO-UPSTREAM",
}


def require_name(name):
    if not name or len(name) > 64 or ".." in name or not _VALID_NAME.match(name):
        shown = (name[:40] + "…") if name and len(name) > 40 else name
        sys.exit(f"invalid skill name: {shown!r}: letters/digits/._- only (<=64 chars), "
                 "no path separators, no '..'")
    return name


def _toml_string(s):
    return json.dumps(str(s))


def _toml_key(name):
    if re.fullmatch(r"[A-Za-z0-9_-]+", name):
        return name
    return _toml_string(name)


def _atomic_write_text(path, text):
    tmp_name = f".{path.name}.tmp.{secrets.token_hex(8)}"
    tmp_path = path.parent / tmp_name
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists() or tmp_path.is_symlink():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load():
    try:
        m = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
        roots = {k: Path(os.path.expanduser(v)) for k, v in m["roots"].items()}
        sources = []
        for rname, root in roots.items():
            if not root.is_absolute():
                sys.exit(f"root '{rname}' has a relative path {m['roots'][rname]!r}; use an absolute path")
        for sid, s in m.get("sources", {}).items():
            # skillbox sources are LOCAL paths only: your repos + any repo already
            # on disk (incl. a teammate's clone).
            if "path" not in s:
                continue
            exclude = s.get("exclude", [])
            if not isinstance(exclude, list) or not all(isinstance(name, str) for name in exclude):
                raise TypeError("source exclude must be an array of skill names")
            if len(exclude) != len(set(exclude)):
                raise TypeError("source exclude must not repeat a skill name")
            hosts = s.get("hosts", list(roots))
            if "hosts" in s and (not isinstance(hosts, list) or not hosts or
                    not all(isinstance(host, str) for host in hosts) or
                    len(hosts) != len(set(hosts)) or set(hosts) - roots.keys()):
                sys.exit(f"malformed manifest {MANIFEST}: source {sid!r} hosts must be "
                         "a non-empty array of distinct names from [roots]")
            path = Path(os.path.expanduser(s["path"]))
            if not path.is_absolute():
                sys.exit(f"source '{sid}' has a relative path {s['path']!r}; use an absolute path")
            single_skill = s.get("single_skill")
            if single_skill is not None:
                if not isinstance(single_skill, str):
                    raise TypeError("source single_skill must be a string")
                single_skill = require_name(single_skill)
            sources.append({
                "id": sid, "path": path,
                "priority": s.get("priority", 99), "single_skill": single_skill,
                "exclude": frozenset(require_name(name) for name in exclude),
                "hosts": frozenset(hosts),
            })
        sources.sort(key=lambda s: s["priority"])
        global _EXTERNAL, _PRIVATE_SUFFIXES  # validated snapshot per run; never re-read mid-command
        _EXTERNAL = _parse_external(m.get("external", []))
        _PRIVATE_SUFFIXES = _resolve_private_suffixes(m.get("private_suffixes"))
    except tomllib.TOMLDecodeError as e:
        sys.exit(f"malformed manifest {MANIFEST}: {e}")
    except KeyError:
        sys.exit(f"manifest {MANIFEST} has no [roots] table; see skills.toml.example")
    except (AttributeError, TypeError):
        sys.exit(f"malformed manifest {MANIFEST}: [roots] and each [sources.*] must be "
                 "tables with string paths + numeric priorities; see skills.toml.example")
    return roots, sources


_EXTERNAL = frozenset()
_PRIVATE_SUFFIXES = _DEFAULT_PRIVATE_SUFFIXES


def _parse_external(names):
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise TypeError("external must be an array of skill names")
    return frozenset(require_name(n) for n in names)


def _validate_private_suffix(suffix):
    if not isinstance(suffix, str) or not suffix or len(suffix) > 32 or ".." in suffix or not _VALID_SUFFIX.match(suffix):
        raise TypeError(f"invalid private suffix: {suffix!r}")
    return suffix


def _resolve_private_suffixes(manifest_value):
    env_raw = os.environ.get("SKILLBOX_PRIVATE_SUFFIXES")
    if env_raw is not None and env_raw.strip():
        parts = [item.strip() for item in env_raw.split(",") if item.strip()]
        if not parts:
            raise TypeError("SKILLBOX_PRIVATE_SUFFIXES must list at least one suffix")
        return tuple(dict.fromkeys(_validate_private_suffix(p) for p in parts))
    if manifest_value is None:
        return _DEFAULT_PRIVATE_SUFFIXES
    if not isinstance(manifest_value, list):
        raise TypeError("private_suffixes must be an array of suffix strings")
    return tuple(dict.fromkeys(_validate_private_suffix(p) for p in manifest_value))


def external_names():
    """Root links another installer owns (top-level `external = [...]`)."""
    return _EXTERNAL


def private_suffixes():
    """Skill name suffixes treated as private boundaries on promote/scrub."""
    return _PRIVATE_SUFFIXES


def source_skills(src):
    excluded = src.get("exclude", frozenset())
    single_skill = src.get("single_skill")
    if single_skill is not None:
        name = require_name(single_skill)
        return ({name: src["path"]}
                if name not in excluded and (src["path"] / "SKILL.md").exists() else {})
    out = {}
    if src["path"].is_dir():
        for d in sorted(src["path"].iterdir(), key=lambda entry: entry.name):
            if not d.name.startswith(".") and d.name not in excluded and (d / "SKILL.md").exists():
                require_name(d.name)
                out[d.name] = d
    return out


def source_skill_path(src, name):
    """Physical leaf path for a source/name pair, including a single-skill root.

    This deliberately does not consult `exclude`: retirement needs to recognize
    an archived source folder even after resolver discovery has hidden it.
    """
    if src.get("single_skill"):
        return src["path"] if src["single_skill"] == name else None
    return src["path"] / name


def resolve(skill, sources, prefer=None):
    for src in sources:
        if prefer and src["id"] != prefer:
            continue
        skills = source_skills(src)
        if skill in skills:
            return src, skills[skill]
    return None, None


def resolve_plan(sources):
    """name -> (winning_src, path); collisions {name: [src ids in precedence order]}.

    First-wins: earlier source in precedence order wins a name collision; a lower
    source can still contribute a name no higher source defines. Collisions are
    keyed case-insensitively so mixed-case shadows never clobber each other on
    case-insensitive filesystems such as macOS APFS."""
    plan, collisions = {}, {}
    canonical_name = {}
    external_folded = {n.casefold() for n in external_names()}
    for src in sources:  # already sorted by priority
        for name, path in source_skills(src).items():
            key = name.casefold()
            winner_name = canonical_name.setdefault(key, name)
            collisions.setdefault(winner_name, []).append(src["id"])
            if key in external_folded:  # another installer owns this link; never mount over it
                continue
            if winner_name not in plan:
                plan[winner_name] = (src, path)
    collisions = {n: owners for n, owners in collisions.items() if len(owners) > 1}
    return plan, collisions


def collision_map(sources):
    _, collisions = resolve_plan(sources)
    return collisions


# Every normal Skillbox mutation takes this cooperative lock before it reads
# the manifest.  It serializes `sync`, `add`, `rm`, and `retire` so a stale
# plan cannot re-create an alias just retired by another Skillbox command.  The
# file stays in place: flock is released automatically if the process dies,
# while unlinking the lock pathname would create a second-lock race.
_MUTATION_LOCK_NAME = ".skillbox-mutation.lock"


@contextmanager
def mutation_lock():
    lock = CONFIG_DIR / _MUTATION_LOCK_NAME
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lock, flags, 0o600)
    except OSError as error:
        sys.exit(f"cannot acquire Skillbox mutation lock at {lock}: {error}")
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            sys.exit(f"unsafe Skillbox mutation lock at {lock}: expected a private regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("another Skillbox mutation is active; wait for it to finish and retry")
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# Darwin's ordinary rename() replaces the destination.  `renameatx_np` with
# RENAME_EXCL atomically refuses a pre-existing destination instead.  We use
# directory FDs so the source runtime root and recovery journal stay anchored
# even if their pathnames are moved while a non-cooperating process races us.
_RENAME_EXCL = 0x00000004


def _rename_noreplace_at(src_fd, src_name, dst_fd, dst_name):
    """Atomically move one directory entry, refusing an occupied destination.

    The supported Skillbox platforms are macOS and Linux.  On a host without a
    kernel no-replace primitive, retirement fails closed rather than falling
    back to an overwriting rename.
    """
    if sys.platform == "darwin":
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        renameatx_np = libc.renameatx_np
        renameatx_np.argtypes = [
            ctypes.c_int, ctypes.c_char_p,
            ctypes.c_int, ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameatx_np.restype = ctypes.c_int
        result = renameatx_np(
            src_fd, os.fsencode(src_name), dst_fd, os.fsencode(dst_name), _RENAME_EXCL
        )
    elif sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            renameat2 = libc.renameat2
        except AttributeError:
            raise OSError(errno.ENOTSUP, "atomic no-replace rename is unavailable")
        renameat2.argtypes = [
            ctypes.c_int, ctypes.c_char_p,
            ctypes.c_int, ctypes.c_char_p,
            ctypes.c_uint,
        ]
        renameat2.restype = ctypes.c_int
        result = renameat2(
            src_fd, os.fsencode(src_name), dst_fd, os.fsencode(dst_name), 0x00000001
        )
    else:
        raise OSError(errno.ENOTSUP, "atomic no-replace rename is unavailable")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), f"{src_name} -> {dst_name}")


def _open_runtime_dir(path):
    flags = getattr(os, "O_SEARCH", os.O_RDONLY)
    flags |= getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(path, flags)


def _open_runtime_dir_at(parent_fd, name):
    """Open a child directory through an already-anchored parent FD."""
    flags = getattr(os, "O_SEARCH", os.O_RDONLY)
    flags |= getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return os.open(name, flags, dir_fd=parent_fd)


def _new_recovery_journal(parent_fd, skill):
    """Create a private journal beneath an already-open recovery-root FD."""
    for _ in range(128):
        name = f".skillbox-retire-{skill}-{secrets.token_hex(16)}"
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            return name
        except FileExistsError:
            continue
    raise OSError(errno.EEXIST, "could not reserve a unique recovery journal")


def _journal_matches(parent_fd, journal_name, journal_fd):
    """True only while `journal_name` still names the held journal directory.

    Holding a directory FD protects the eventual no-replace move from a
    pathname substitution.  It does not make the human-readable pathname
    immutable, though, so a caller may report that pathname only while its
    directory entry is still the exact directory held by `journal_fd`.
    """
    try:
        named = os.stat(journal_name, dir_fd=parent_fd, follow_symlinks=False)
        held = os.fstat(journal_fd)
    except OSError:
        return False
    return (
        stat.S_ISDIR(named.st_mode)
        and named.st_dev == held.st_dev
        and named.st_ino == held.st_ino
    )


def _runtime_root_matches(root_path, root_fd):
    """True only while the configured root path still names the held root FD."""
    try:
        named = os.stat(root_path, follow_symlinks=False)
        held = os.fstat(root_fd)
    except OSError:
        return False
    return (
        stat.S_ISDIR(named.st_mode)
        and named.st_dev == held.st_dev
        and named.st_ino == held.st_ino
    )


def _entry_present(dir_fd, name):
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        # A changed/unreadable entry is conservatively treated as occupied.
        return True


def _remove_slot_symlink(root, name, expected_target=None):
    """Remove one symlink slot without deleting a raced real replacement.

    `unlink` cannot verify the entry type at the instant it removes a name. A
    non-cooperating writer can replace a checked symlink with a real file or
    directory just before an ordinary unlink. Move the entry into a private,
    FD-anchored staging directory first. A captured real entry is moved back
    with no-replace semantics; if another writer has occupied the slot, the
    staging path is kept as its recovery location.

    Returns ``(state, target)`` where state is ``removed``, ``missing``,
    ``changed``, or ``preserved``. ``changed`` means a new symlink no longer
    matches an expected raw target and was restored rather than removed.
    """
    root_fd = stage_fd = None
    stage_name = None
    try:
        root_fd = _open_runtime_dir(root)
        try:
            mode = os.stat(name, dir_fd=root_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return "missing", None
        if not stat.S_ISLNK(mode):
            return "preserved", str(root / name)

        stage_name = f".skillbox-preserve-{name}-{secrets.token_hex(16)}"
        os.mkdir(stage_name, 0o700, dir_fd=root_fd)
        stage_fd = _open_runtime_dir_at(root_fd, stage_name)
        try:
            _rename_noreplace_at(root_fd, name, stage_fd, "entry")
        except FileNotFoundError:
            return "missing", None

        try:
            moved_mode = os.stat("entry", dir_fd=stage_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return "preserved", str(root / stage_name)
        if not stat.S_ISLNK(moved_mode):
            try:
                _rename_noreplace_at(stage_fd, "entry", root_fd, name)
                return "preserved", str(root / name)
            except OSError:
                return "preserved", str(root / stage_name / "entry")

        target = os.readlink("entry", dir_fd=stage_fd)
        if expected_target is not None and target != expected_target:
            try:
                _rename_noreplace_at(stage_fd, "entry", root_fd, name)
                return "changed", target
            except OSError:
                return "preserved", str(root / stage_name / "entry")

        os.unlink("entry", dir_fd=stage_fd)
        return "removed", target
    finally:
        if stage_fd is not None:
            # Do not remove a replacement staging directory: only remove the
            # exact directory held by this operation after its entry is gone.
            if (stage_name is not None and root_fd is not None
                    and _journal_matches(root_fd, stage_name, stage_fd)
                    and not _entry_present(stage_fd, "entry")):
                try:
                    os.rmdir(stage_name, dir_fd=root_fd)
                except OSError:
                    pass
            os.close(stage_fd)
        if root_fd is not None:
            os.close(root_fd)


def _park_slot_noreplace(root_fd, skill, journal_fd, mount_name="mount"):
    """Park `skill` in an anchored journal, returning (raw_target, occupied)."""
    _rename_noreplace_at(root_fd, skill, journal_fd, mount_name)
    try:
        mode = os.stat(mount_name, dir_fd=journal_fd, follow_symlinks=False).st_mode
        raw_target = (os.readlink(mount_name, dir_fd=journal_fd)
                      if stat.S_ISLNK(mode) else None)
    except OSError:
        raw_target = None
    return raw_target, _entry_present(root_fd, skill)


def _install_absolute_recovery_mount(journal_fd, target, expected_raw):
    """Keep a moved relative link raw while exposing a stable recovery mount.

    A symlink's relative target is interpreted from its own parent. Moving it
    into the central recovery root therefore changes its meaning. Atomically
    preserve the original spelling as `raw-mount`, then create `mount` with the
    verified absolute target. If either step fails, the raw entry remains as a
    recoverable artifact and the caller must refuse a clean result.
    """
    _rename_noreplace_at(journal_fd, "mount", journal_fd, "raw-mount")
    try:
        raw_mode = os.stat("raw-mount", dir_fd=journal_fd, follow_symlinks=False).st_mode
        if (not stat.S_ISLNK(raw_mode)
                or os.readlink("raw-mount", dir_fd=journal_fd) != expected_raw):
            raise OSError(errno.EAGAIN, "recovery raw mount changed while rebasing")
    except OSError:
        # The moved raw entry is retained, but it is not truthful evidence of
        # the captured slot. Do not create a normalized `mount` beside it.
        raise
    expected = str(target)
    os.symlink(expected, "mount", dir_fd=journal_fd)
    try:
        mode = os.stat("mount", dir_fd=journal_fd, follow_symlinks=False).st_mode
        if not stat.S_ISLNK(mode) or os.readlink("mount", dir_fd=journal_fd) != expected:
            raise OSError(errno.EAGAIN, "recovery mount changed while rebasing")
    except OSError:
        # Do not delete anything here: `raw-mount` is the durable original
        # capture if another process races the newly-created normalized link.
        raise


def git_root(path):
    d = path
    while d != d.parent and not (d / ".git").exists():
        d = d.parent
    return d if (d / ".git").exists() else None


# ── mount helpers ───────────────────────────────────────────────────────────

def source_roots(roots, src):
    return {name: root for name, root in roots.items()
            if name in src.get("hosts", roots)}


def checked_source_roots(roots, src, name):
    targets = source_roots(roots, src)
    unexpected = [f"{root / name} ({host})" for host, root in roots.items()
                  if host not in targets and (root / name).is_symlink()]
    if unexpected:
        sys.exit(f"cannot mount '{name}' from {src['id']}: a link already sits where that source's "
                 f"hosts setting does not allow one: {', '.join(unexpected)}; inspect and remove explicitly")
    return targets


def link_one(roots, name, path, quiet=False):
    """Idempotently symlink name -> absolute source path into every root.
    Replaces any differing symlink in the configured slot; refuses real files/dirs.

    Returns (linked, relinked, skipped). `skipped` names every slot left alone and
    why, so a quiet caller can still report it."""
    linked = relinked = 0
    skipped = []
    target = str(path)

    def say(line):
        if not quiet:
            print(line)

    def skip(rname, why):
        skipped.append(f"skip {rname}/{name}: {why}")
        say(skipped[-1])

    for rname, root in roots.items():
        if not root.is_dir():
            skip(rname, f"runtime root missing ({root}); mkdir it or remove it from [roots]")
            continue
        dst = root / name
        if dst.is_symlink():
            # Normalize trailing slashes so equivalent symlink targets do not trigger needless relinks.
            cur = os.readlink(dst)
            if cur.rstrip("/") == target.rstrip("/"):
                continue
            state, preserved = _remove_slot_symlink(root, name)
            if state != "removed":
                skip(rname, f"entry changed while relinking; preserved at {preserved}")
                continue
            try:
                dst.symlink_to(path)
            except FileExistsError:
                skip(rname, "entry appeared while relinking")
                continue
            relinked += 1
            # Show the replaced target to surface an adopted foreign or drifted link.
            say(f"relinked {rname}/{name}: replaced {cur} -> {path}")
        elif dst.exists():
            skip(rname, f"{dst} is a real file or folder; only links are replaced")
        else:
            try:
                dst.symlink_to(path)
            except FileExistsError:
                skip(rname, "entry appeared while linking")
                continue
            linked += 1
            say(f"linked {rname}/{name} -> {path}")
    return linked, relinked, skipped


def _target_source(link, target, sources):
    """Return the configured source whose path contains a link target, else None."""
    candidate = Path(target)
    if not candidate.is_absolute():
        candidate = link.parent / candidate
    try:
        candidate = candidate.resolve(strict=False)
    except OSError:
        return None
    for src in sources:
        try:
            candidate.relative_to(src["path"].resolve(strict=False))
            return src
        except (OSError, ValueError):
            continue
    return None


def prune_dangling(roots, sources, quiet=False):
    cleaned = 0
    for rname, root in roots.items():
        if not root.is_dir():
            continue
        for link in sorted(root.iterdir()):
            if link.is_symlink() and not link.exists():
                if link.name in external_names():
                    if not quiet:
                        print(f"keep {rname}/{link.name}: owned by another installer")
                    continue
                target = os.readlink(link)
                # Runtime roots are shared with other tools. Never unlink an
                # unknown dangling symlink just because it happens to live
                # beside Skillbox mounts.
                host_sources = [src for src in sources if rname in src.get("hosts", roots)]
                src = _target_source(link, target, host_sources)
                if src is None:
                    if not quiet:
                        print(f"keep {rname}/{link.name}: target is outside configured sources")
                    continue
                # Only prune a genuinely-dead leaf (source dir present, skill folder
                # gone). If the source's configured path is absent the whole source
                # just blinked out (unmounted / mid-move): pruning then would silently
                # unlink every skill of that source and report a false-clean fleet.
                # For a single-skill source the configured path IS the skill.
                if not src["path"].exists():
                    if not quiet:
                        print(f"keep {rname}/{link.name}: source absent, not pruned (transient)")
                    continue
                state, captured = _remove_slot_symlink(root, link.name, target)
                if state == "removed":
                    cleaned += 1
                    if not quiet:
                        print(f"pruned {rname}/{link.name} (dangling -> {target})")
                elif not quiet:
                    print(f"keep {rname}/{link.name}: entry changed while pruning; preserved at {captured}")
    return cleaned


# Skillbox 1.0.0 parked recovery journals below the runtime skill root. Some
# compatibility loaders recursively discover SKILL.md through dot-directories,
# so a preserved `mount` link could be loaded as a live skill. Only migrate the
# exact private journal shape created by that release; anything unexpected is
# left in place and makes sync refuse rather than moving an unrelated folder.
_LEGACY_RECOVERY_JOURNAL_RE = re.compile(
    r"^\.skillbox-retire-[A-Za-z0-9][A-Za-z0-9._-]{0,63}-[0-9a-f]{32}$")
_RECOVERY_ROOT_NAME = "recovery"


def _is_within(path, ancestor):
    """Whether `path` is the same as or beneath `ancestor`."""
    try:
        path.relative_to(ancestor)
        return True
    except ValueError:
        return False


def _resolved_runtime_roots(roots):
    """Canonical configured roots, including absent paths that may later appear."""
    return tuple(root.resolve(strict=False) for root in roots.values())


def _open_private_recovery_root(roots):
    """Open the one private journal root, or return a concrete safe failure.

    It is intentionally owned by Skillbox's manifest directory rather than a
    runtime root: the latter can be recursively discovered by compatibility
    loaders. Resolve and check the *whole* configured runtime-root union so a
    nested/broader root cannot rediscover a preserved mount. The held FD keeps
    the recovery pathname anchored for the subsequent no-replace moves.
    """
    runtime_roots = _resolved_runtime_roots(roots)
    recovery_path = (CONFIG_DIR / _RECOVERY_ROOT_NAME).resolve(strict=False)
    if any(_is_within(recovery_path, root) for root in runtime_roots):
        return None, None, (
            f"recovery root {recovery_path} lies inside a configured runtime root"
        )
    try:
        # The manifest itself proves CONFIG_DIR exists; do not create an
        # arbitrary missing parent. A journal root is private even before the
        # private journals within it are made.
        recovery_path.mkdir(mode=0o700, exist_ok=True)
        recovery_fd = _open_runtime_dir(recovery_path)
    except OSError as error:
        return None, None, f"recovery root {recovery_path} cannot be opened safely ({error})"
    problem = None
    try:
        held = os.fstat(recovery_fd)
        mode = held.st_mode
        if held.st_uid != os.getuid():
            problem = f"recovery root {recovery_path} is not owned by the current user"
        elif not stat.S_ISDIR(mode) or mode & 0o077:
            problem = f"recovery root {recovery_path} is not a private directory"
        elif not _runtime_root_matches(recovery_path, recovery_fd):
            problem = f"recovery root {recovery_path} changed while opening"
        # Re-check after creation/open in case a configured absent path became
        # real during the operation.
        elif any(_is_within(recovery_path.resolve(strict=False), root)
                 for root in _resolved_runtime_roots(roots)):
            problem = f"recovery root {recovery_path} lies inside a configured runtime root"
    except OSError as error:
        problem = f"recovery root {recovery_path} cannot be verified safely ({error})"
    if problem:
        os.close(recovery_fd)
        return None, None, problem
    return recovery_path, recovery_fd, None


def migrate_legacy_recovery_journals(roots):
    """Move v1.0.0 recovery journals to the one private recovery root.

    Returns `(archives, problems)`. A normal sync must refuse on a journal it
    cannot verify or move, because otherwise it would falsely report a clean
    runtime while a compatibility loader could still activate a preserved
    link. Empty journals are moved too: preserving an interrupted-run receipt
    must not leave an in-root legacy layout for Doctor to report forever.
    """
    archives, problems = [], []
    # Do not create the recovery root during an ordinary clean sync. First
    # establish whether there is a legacy artifact that actually needs moving.
    pending = []
    for rname, root in roots.items():
        if not root.is_dir():
            continue
        root_path = root.resolve(strict=False)
        try:
            names = [name for name in sorted(os.listdir(root_path))
                     if _LEGACY_RECOVERY_JOURNAL_RE.fullmatch(name)]
        except OSError as error:
            problems.append(f"{rname} legacy recovery journal cannot be inspected safely ({error})")
            continue
        if names:
            pending.append((rname, root_path, names))
    if problems or not pending:
        return archives, problems

    recovery_path, recovery_fd, recovery_problem = _open_private_recovery_root(roots)
    if recovery_problem:
        return archives, [recovery_problem]
    try:
        recovery_dev = os.fstat(recovery_fd).st_dev
        # Preflight every present root against the one journal home before any
        # rename. Atomic no-replace rename cannot cross filesystems, and a
        # partial migration would leave the user with a misleading half-clean
        # doctor result.
        for rname, root_path, names in pending:
            root_fd = None
            try:
                root_fd = _open_runtime_dir(root_path)
            except OSError as error:
                problems.append(f"{rname} legacy recovery journal cannot be inspected safely ({error})")
                continue
            try:
                if os.fstat(root_fd).st_dev != recovery_dev:
                    problems.append(
                        f"{rname} is on another filesystem from recovery root {recovery_path}"
                    )
                    continue
                if not _runtime_root_matches(root_path, root_fd):
                    problems.append(f"{rname} runtime root changed before legacy recovery migration")
                    continue
            finally:
                if root_fd is not None:
                    os.close(root_fd)
        if problems:
            return archives, problems

        for rname, root_path, names in pending:
            root_fd = None
            try:
                root_fd = _open_runtime_dir(root_path)
                if os.fstat(root_fd).st_dev != recovery_dev:
                    problems.append(
                        f"{rname} is on another filesystem from recovery root {recovery_path}"
                    )
                    continue
                # `_open_runtime_dir` may use macOS O_SEARCH, which deliberately
                # cannot enumerate entries. The names above are only candidates;
                # validate each one through the held root FD before moving it.
                for journal_name in names:
                    journal_fd = None
                    try:
                        journal_fd = _open_runtime_dir_at(root_fd, journal_name)
                        mode = os.fstat(journal_fd).st_mode
                        if not stat.S_ISDIR(mode) or mode & 0o077:
                            problems.append(f"{rname}/{journal_name} is not a private directory")
                            continue
                        if not _runtime_root_matches(root_path, root_fd):
                            problems.append(f"{rname}/{journal_name} runtime root changed before migration")
                            continue
                        if not _journal_matches(root_fd, journal_name, journal_fd):
                            problems.append(f"{rname}/{journal_name} changed before migration")
                            continue
                        relative_mount_target = raw_mount_target = None
                        try:
                            mount_mode = os.stat(
                                "mount", dir_fd=journal_fd, follow_symlinks=False
                            ).st_mode
                            if stat.S_ISLNK(mount_mode):
                                raw_mount_target = os.readlink("mount", dir_fd=journal_fd)
                                if not Path(raw_mount_target).is_absolute():
                                    # v1 moved the live runtime symlink here
                                    # unchanged, so its original relative base
                                    # was the runtime root, not this journal.
                                    relative_mount_target = (
                                        root_path / raw_mount_target
                                    ).resolve(strict=False)
                        except FileNotFoundError:
                            pass  # Interrupted empty journal: preserve it unchanged.
                        if not _runtime_root_matches(recovery_path, recovery_fd):
                            problems.append(f"{rname}/{journal_name} recovery root changed before migration")
                            continue
                        try:
                            _rename_noreplace_at(root_fd, journal_name, recovery_fd, journal_name)
                        except OSError as error:
                            problems.append(f"{rname}/{journal_name} could not be relocated ({error})")
                            continue
                        if not _journal_matches(recovery_fd, journal_name, journal_fd):
                            problems.append(
                                f"{rname}/{journal_name} moved but the recovery path is untrusted")
                            continue
                        if relative_mount_target is not None:
                            try:
                                _install_absolute_recovery_mount(
                                    journal_fd, relative_mount_target, raw_mount_target
                                )
                            except OSError as error:
                                problems.append(
                                    f"{rname}/{journal_name} moved but its relative mount could not "
                                    f"be rebased safely ({error})")
                                continue
                            if not _journal_matches(recovery_fd, journal_name, journal_fd):
                                problems.append(
                                    f"{rname}/{journal_name} rebased but the recovery path is untrusted")
                                continue
                        archives.append(recovery_path / journal_name / "mount")
                    except OSError as error:
                        problems.append(f"{rname}/{journal_name} cannot be inspected safely ({error})")
                    finally:
                        if journal_fd is not None:
                            os.close(journal_fd)
            except OSError as error:
                problems.append(f"{rname} legacy recovery journal cannot be reopened safely ({error})")
            finally:
                if root_fd is not None:
                    os.close(root_fd)
    finally:
        os.close(recovery_fd)
    return archives, problems


# ── commands ──────────────────────────────────────────────────────────────────

SKILL_TEMPLATE = """---
name: {name}
description: TODO: one-line description of what this skill does and when to use it
---

# {name}

## Purpose

TODO: describe what this skill does in 1-3 sentences.

## When to use

TODO: explicit trigger phrases and contexts.

## How it works

TODO: section-by-section explanation.
"""


def cmd_new(roots, sources, name, repo=None):
    name = require_name(name)
    repo = repo or DEFAULT_NEW_SOURCE
    src = next((s for s in sources if s["id"] == repo), None)
    if not src:
        sys.exit(f"unknown --repo {repo}; known: {', '.join(s['id'] for s in sources)}")
    if src.get("single_skill"):
        sys.exit(f"--repo {repo} is a single-skill source, not scaffoldable")
    if name in src.get("exclude", frozenset()):
        sys.exit(f"skill '{name}' is excluded by source '{repo}'; remove it from that "
                 "source's exclude list before creating it")
    existing_src, _ = resolve(name, sources)
    if existing_src:
        sys.exit(f"skill '{name}' already exists in source '{existing_src['id']}'. "
                 f"Use a different name (or '{name}-mine' to privately override a shared skill).")
    skill_dir = src["path"] / name
    if skill_dir.exists() or skill_dir.is_symlink():  # clean refusal: never let mkdir raise a traceback
        sys.exit(f"path already exists: {skill_dir}")
    targets = checked_source_roots(roots, src, name)
    skill_dir.mkdir(parents=True, exist_ok=False)
    (skill_dir / "SKILL.md").write_text(SKILL_TEMPLATE.format(name=name), encoding="utf-8")
    print(f"created {skill_dir}/SKILL.md  (source: {repo})")
    linked, relinked, _ = link_one(targets, name, skill_dir)
    print(f"mounted into {linked} runtime root(s)" + (f", relinked {relinked}" if relinked else ""))


def _git_author(path):
    """Best-effort (name, email) from the source repo's git config, for the
    plugin author field: derived, never fabricated; '' when unset."""
    root = git_root(path)
    def cfg(key):
        if not root:
            return ""
        r = subprocess.run(["git", "-C", str(root), "config", key],
                           capture_output=True, text=True)
        return r.stdout.strip()
    return cfg("user.name"), cfg("user.email")


def skill_private_boundary(path, name, suffixes=None):
    """Return human-readable reasons if this skill must stay private (empty = promotable)."""
    reasons = []
    active_suffixes = private_suffixes() if suffixes is None else suffixes
    for suffix in active_suffixes:
        if name.endswith(suffix):
            reasons.append(f"private suffix ({suffix})")
            break
    if (path / ".keep-private").exists():
        reasons.append(".keep-private file")
    try:
        if _KEEP_PRIVATE_RE.search((path / "SKILL.md").read_text(encoding="utf-8", errors="replace")):
            reasons.append("KEEP-PRIVATE marker")
    except OSError:
        pass
    return reasons


def skill_leak_paths(path):
    """All paths under a skill folder that would move on promote."""
    if not path.is_dir():
        return [str(path)]
    return sorted(str(p) for p in path.rglob("*") if p.is_file()) + [str(path)]


def scrub_findings(sources, name=None, to_id=None):
    """Return [{name, from_id, to_id, path, reasons, paths}] for would-leak promotes."""
    findings = []
    if name:
        name = require_name(name)
        src, path = resolve(name, sources)
        if not src:
            sys.exit(f"not found: {name}")
        reasons = skill_private_boundary(path, name)
        if not reasons:
            return []
        if to_id and to_id != "org" and to_id == src["id"]:
            return []  # no-op promote to same source
        findings.append({
            "name": name, "from_id": src["id"], "to_id": to_id or "(any shared)",
            "path": path, "reasons": reasons, "paths": skill_leak_paths(path),
        })
        return findings
    for src in sources:
        for skill_name, path in source_skills(src).items():
            reasons = skill_private_boundary(path, skill_name)
            if reasons:
                findings.append({
                    "name": skill_name, "from_id": src["id"],
                    "to_id": to_id or "(any shared)", "path": path,
                    "reasons": reasons, "paths": skill_leak_paths(path),
                })
    return findings


def scrub_would_leak(name, path, to_id, from_id):
    """True when promote <name> from from_id -> to_id would ship a private boundary."""
    reasons = skill_private_boundary(path, name)
    if not reasons:
        return False
    if to_id == from_id:
        return False
    return True


def cmd_scrub(sources, name=None, to_id=None, dry_run=False, as_json=False):
    """Audit private-boundary skills (KEEP-PRIVATE, .keep-private, configured suffixes).

    Dry-run lists would-leak paths and exits 0; otherwise exits 1 on findings.
    """
    findings = scrub_findings(sources, name, to_id)
    if as_json:
        print(json.dumps([{
            "name": f["name"], "from": f["from_id"], "to": f["to_id"],
            "reasons": f["reasons"], "paths": f["paths"],
        } for f in findings], indent=2))
    else:
        if not findings:
            print("scrub: clean (no private-boundary skills would leak on promote)")
        for f in findings:
            why = ", ".join(f["reasons"])
            target = f" -> {f['to_id']}" if f["to_id"] else ""
            print(f"WOULD-LEAK {f['name']}  {f['from_id']}{target}  ({why})")
            for p in f["paths"]:
                print(f"  {p}")
        if findings:
            print(f"scrub: {len(findings)} private-boundary skill(s); promote blocked")
    if dry_run or not findings:
        return 0
    return 1


def _scrub_guard_promote(name, path, from_id, to_id):
    if scrub_would_leak(name, path, to_id, from_id):
        reasons = ", ".join(skill_private_boundary(path, name))
        sys.exit(f"promote blocked: {name} is a private boundary ({reasons}). "
                 f"Run `skillbox scrub {name} --to {to_id} --dry-run` to list paths.")


def cmd_promote_org(sources, name):
    """Org-tier publish OFF-RAMP (not a folder move): emit a Claude-Code plugin
    manifest into the skill's own folder and print the marketplace registration
    entry + DRAFT-PR command for your org marketplace ($SKILLBOX_ORG_REPO).
    skillbox NEVER opens the PR; you review and run it yourself."""
    if not ORG_REPO:
        sys.exit("no org marketplace configured: set $SKILLBOX_ORG_REPO to your "
                 "plugin marketplace repo (e.g. your-org/skill-marketplace)")
    src, path = resolve(name, sources)
    if not src:
        sys.exit(f"not found: {name}")
    _scrub_guard_promote(name, path, src["id"], "org")
    desc = skill_description(path) or f"TODO: one-line description of {name}"
    cp = path / ".claude-plugin"
    cp.mkdir(exist_ok=True)
    manifest = cp / "plugin.json"
    pj = {"name": name, "version": "0.1.0", "description": desc}
    if manifest.exists():  # idempotent: keep an already-chosen version
        try:
            prev = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(prev, dict):
                pj["version"] = prev.get("version", pj["version"])
        except (OSError, ValueError):
            pass
    aname, aemail = _git_author(path)
    if aname or aemail:
        pj["author"] = {"name": aname or "TODO", "email": aemail or "you@example.com"}
    manifest.write_text(json.dumps(pj, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {manifest}  (Claude-Code plugin manifest; folder NOT moved)")
    entry = {"name": name, "description": desc, "version": pj["version"],
             "source": f"./plugins/{name}", "category": "productivity"}
    if "author" in pj:
        entry["author"] = pj["author"]
    print(f"\nmarketplace.json entry (add to plugins[] in {ORG_REPO}):")
    print(json.dumps(entry, indent=2))
    print(f"\nDRAFT PR into {ORG_REPO} (review, then run yourself; skillbox never sends):")
    print(f"  cp -R {path} <marketplace-checkout>/plugins/{name}    # then add the entry above")
    print(f"  gh pr create --draft --repo {ORG_REPO} --title \"add plugin: {name}\"")
    print("gated: opening the PR needs an explicit per-PR go; no reviewers, no @-mentions.")


def cmd_promote(roots, sources, name, to_id):
    """The one deliberate sharing verb: move a skill's folder to another source
    repo (e.g. personal -> team) and relink. Reversible (promote back). Does not
    auto-commit the source repos; sharing stays a deliberate, reviewable step.
    `--to org` is the org-tier publish off-ramp (see cmd_promote_org)."""
    name = require_name(name)
    if to_id == "org":
        return cmd_promote_org(sources, name)
    if not to_id:
        sys.exit("usage: skillbox promote <name> --to <source-id>|org")
    collisions = collision_map(sources)
    colliding = next((owners for cname, owners in collisions.items()
                      if cname.casefold() == name.casefold()), None)
    if colliding:
        sys.exit(f"'{name}' is shadowed across sources {colliding}; resolve the collision "
                 f"first (e.g. rename one '{name}-mine'). Promoting a colliding name "
                 "would orphan a copy and misdirect the reverse.")
    src, path = resolve(name, sources)
    if not src:
        sys.exit(f"not found: {name}")
    if src.get("single_skill"):
        sys.exit(f"'{name}' lives in single-skill source '{src['id']}' whose path IS the "
                 "repo root; promote moves a skill folder, not a whole repo. Copy it manually.")
    tgt = next((s for s in sources if s["id"] == to_id), None)
    if not tgt:
        sys.exit(f"unknown --to {to_id}; known: {', '.join(s['id'] for s in sources)}")
    if tgt.get("single_skill"):
        sys.exit(f"--to {to_id} is a single-skill source, not a movable target")
    if tgt["id"] == src["id"]:
        sys.exit(f"{name} already lives in {to_id}")
    if name in tgt.get("exclude", frozenset()):
        sys.exit(f"cannot promote '{name}' to {to_id}: that source excludes it; remove the "
                 "name from its exclude list first")
    new_path = tgt["path"] / name
    if new_path.exists() or new_path.is_symlink():
        sys.exit(f"cannot promote: {new_path} already exists")
    _scrub_guard_promote(name, path, src["id"], to_id)
    targets = checked_source_roots(roots, tgt, name)
    new_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(path), str(new_path))
    print(f"promoted {name}: {src['id']} -> {to_id}")
    _, npath = resolve(name, sources)  # re-resolve winner (precedence may re-pick)
    _, _, skipped = link_one(targets, name, npath or new_path, quiet=True)
    for line in skipped:
        print(line)
    prune_dangling(roots, sources, quiet=True)
    print(f"relinked {name} -> {npath or new_path}")
    print(f"reverse with: skillbox promote {name} --to {src['id']}")
    print("commit the move in each affected source repo when ready (skillbox does not auto-commit).")


def cmd_add(roots, sources, skill, prefer=None):
    skill = require_name(skill)
    src, path = resolve(skill, sources, prefer)
    if not src:
        sys.exit(f"not found: {skill}" + (f" in source {prefer}" if prefer else " in any source"))
    linked, relinked, skipped = link_one(checked_source_roots(roots, src, skill), skill, path)
    if not linked and not relinked and not skipped:
        print(f"{skill}: already mounted everywhere in its source's target hosts")


def cmd_rm(roots, sources, skill):
    skill = require_name(skill)
    n = 0
    for rname, root in roots.items():
        dst = root / skill
        if dst.is_symlink():
            state, preserved = _remove_slot_symlink(root, skill)
            if state == "removed":
                print(f"unlinked {rname}/{skill}")
                n += 1
            elif state == "preserved":
                print(f"kept {rname}/{skill}: entry changed during removal; preserved at {preserved}")
    if not n:
        print(f"{skill}: no symlinks found in configured runtime slots")
    if skill.casefold() in {name.casefold() for name in external_names()}:
        return
    # sync matches names without regard to case, so name every source that spells it another way too.
    providers, others, unread = [], set(), []
    for s in sources:
        table = f"[sources.{_toml_key(s['id'])}]"
        try:
            names = source_skills(s)
        except (SystemExit, OSError) as error:  # the links are gone by now: a bad source cannot fail `rm`
            unread.append((table, error.code if isinstance(error, SystemExit) else error))
            continue
        for name in names:
            if name.casefold() == skill.casefold():
                providers.append(table if name == skill else f'{table} (spelled "{name}" there)')
                if name != skill:
                    others.add(name)
    linked = sorted(name for name in others if any((root / name).is_symlink() for root in roots.values()))
    if not n and linked:
        print(f"it is linked as {linked[0]}: run `skillbox rm {linked[0]}`")
    elif providers:
        print(f"`skillbox sync` can link {skill} again. To keep it out, add it to exclude "
              f"under {' and '.join(providers)} in {MANIFEST}")
    for table, why in unread:
        print(f"could not check whether {table} links {skill} again: {why}")


def cmd_retire(roots, sources, skill, source_id):
    """Safely park excluded source mounts outside active runtime slots.

    Unlike the deliberately broad `rm`, retirement proves that every parked
    link still points to the selected source's leaf. It also refuses if an
    active source can populate a retiring root on sync.
    """
    skill = require_name(skill)
    if not source_id:
        sys.exit("usage: skillbox retire <name> --source <source-id>")
    src = next((s for s in sources if s["id"] == source_id), None)
    if not src:
        sys.exit(f"unknown --source {source_id}; known: {', '.join(s['id'] for s in sources)}")
    if skill in external_names():
        sys.exit(f"cannot retire '{skill}': another installer owns this name")
    expected = source_skill_path(src, skill)
    if not expected or not (expected / "SKILL.md").is_file():
        sys.exit(f"cannot retire '{skill}' from {source_id}: its source leaf is missing")

    configured = dict(zip(roots, _resolved_runtime_roots(roots)))
    eligible = set(configured.values())
    if skill not in src.get("exclude", frozenset()):
        eligible -= {configured[name] for name in source_roots(roots, src)}
    if not eligible:
        sys.exit(f"cannot retire '{skill}' from {source_id}: no globally or host-excluded runtime roots")

    active_owners = [s["id"] for s in sources if skill in source_skills(s)
                     and any(configured[name] in eligible for name in source_roots(roots, s))]
    if active_owners:
        sys.exit(f"cannot retire '{skill}': it still resolves from active source(s) "
                 f"{', '.join(active_owners)} in the retiring roots; exclude or rehome those copies first")

    def configured_roots_match():
        try:
            return _resolved_runtime_roots(roots) == tuple(configured.values())
        except (OSError, RuntimeError):
            return False

    expected_resolved = expected.resolve()
    removable, conflicts = [], []
    seen_roots = set()
    for rname, root in roots.items():
        root_path = configured[rname]
        if root_path not in eligible or root_path in seen_roots or not root.is_dir():
            continue
        seen_roots.add(root_path)
        try:
            root_fd = _open_runtime_dir(root_path)
        except OSError as error:
            conflicts.append(f"{rname} runtime root cannot be opened safely ({error})")
            continue
        try:
            try:
                mode = os.stat(skill, dir_fd=root_fd, follow_symlinks=False).st_mode
            except FileNotFoundError:
                os.close(root_fd)
                continue
            if not stat.S_ISLNK(mode):
                conflicts.append(f"{rname}/{skill} is a real file or directory")
                os.close(root_fd)
                continue
            raw_target = os.readlink(skill, dir_fd=root_fd)
            candidate = Path(raw_target)
            if not candidate.is_absolute():
                candidate = root_path / candidate
            actual = candidate.resolve(strict=False)
            if actual != expected_resolved:
                conflicts.append(f"{rname}/{skill} -> {raw_target}")
                os.close(root_fd)
                continue
            removable.append((rname, root, root_path, root_fd, raw_target))
        except OSError:
            conflicts.append(f"{rname}/{skill} cannot resolve its symlink")
            os.close(root_fd)
    if conflicts:
        for _, _, _, root_fd, _ in removable:
            os.close(root_fd)
        sys.exit(f"cannot retire '{skill}': refusing to park non-{source_id} slot(s): "
                 + "; ".join(conflicts))

    # A source replacement cannot be atomically compared with the preflight
    # target, so this is deliberately a recoverable partial operation: a
    # replaced source entry is captured, validated, retained, and reported.
    # The final move itself is an OS no-replace rename between anchored parent
    # FDs, so it never overwrites a recovery entry planted by another writer.
    retained, failure = [], None
    recovery_path = recovery_fd = None
    if removable:
        recovery_path, recovery_fd, recovery_problem = _open_private_recovery_root(roots)
        if recovery_problem:
            for _, _, _, root_fd, _ in removable:
                os.close(root_fd)
            sys.exit(f"cannot retire '{skill}' from {source_id}: {recovery_problem}")
        try:
            recovery_dev = os.fstat(recovery_fd).st_dev
            other_volume = [str(root / skill) for _, root, _, root_fd, _ in removable
                            if os.fstat(root_fd).st_dev != recovery_dev]
        except OSError as error:
            os.close(recovery_fd)
            for _, _, _, root_fd, _ in removable:
                os.close(root_fd)
            sys.exit(f"cannot retire '{skill}' from {source_id}: cannot verify recovery root volume ({error})")
        if other_volume:
            os.close(recovery_fd)
            for _, _, _, root_fd, _ in removable:
                os.close(root_fd)
            sys.exit(f"cannot retire '{skill}' from {source_id}: one private recovery root cannot "
                     "atomically park runtime slots on another filesystem: " + "; ".join(other_volume))
    try:
        for rname, root, root_path, root_fd, raw_target in removable:
            if not configured_roots_match():
                failure = "configured runtime roots changed before parking"
                break
            if not _runtime_root_matches(root_path, root_fd):
                failure = (f"runtime root for {root / skill} changed before parking; "
                           "no runtime slot was moved")
                break

            # Compatibility loaders can recursively scan every SKILL.md below
            # a runtime root, including dot-directories. One private recovery
            # root sits outside the complete configured-root union, so a
            # broader nested root cannot rediscover an archived link.
            if not _runtime_root_matches(recovery_path, recovery_fd):
                failure = (f"recovery root changed before parking {root / skill}; "
                           "no runtime slot was moved")
                break
            journal_fd = None
            try:
                if not _runtime_root_matches(root_path, root_fd):
                    failure = (f"runtime root for {root / skill} changed before parking; "
                               "no runtime slot was moved")
                    break
                try:
                    journal_name = _new_recovery_journal(recovery_fd, skill)
                except OSError as error:
                    failure = f"could not create recovery journal for {root / skill}: {error}"
                    break
                archive = recovery_path / journal_name / "mount"
                raw_archive = recovery_path / journal_name / "raw-mount"
                is_relative_target = not Path(raw_target).is_absolute()
                try:
                    journal_fd = _open_runtime_dir_at(recovery_fd, journal_name)
                except OSError as error:
                    failure = f"could not open recovery journal for {root / skill}: {error}"
                    break

                try:
                    origin_fd = os.open("origin.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                                        0o600, dir_fd=journal_fd)
                    with os.fdopen(origin_fd, "w") as origin:
                        json.dump({"slot": str(root_path / skill), "target": raw_target}, origin)
                        origin.write("\n")
                except OSError as error:
                    failure = f"could not record recovery origin for {root / skill}: {error}"
                    break

                # The no-replace move is FD-anchored, but this check is what
                # makes the path in our receipt truthful.  If another process
                # renames/replaces the journal, do not claim the old pathname
                # can recover the held mount.
                if not _journal_matches(recovery_fd, journal_name, journal_fd):
                    failure = (f"recovery journal for {root / skill} changed before parking; "
                               "no runtime slot was moved")
                    break
                if not configured_roots_match():
                    failure = "configured runtime roots changed before parking"
                    break
                try:
                    captured_raw_target, source_reoccupied = _park_slot_noreplace(
                        root_fd, skill, journal_fd
                    )
                except OSError as error:
                    if (_runtime_root_matches(root_path, root_fd)
                            and _runtime_root_matches(recovery_path, recovery_fd)
                            and _journal_matches(recovery_fd, journal_name, journal_fd)):
                        retained.append(archive)
                        failure = f"could not park {root / skill}: {error}"
                    else:
                        failure = (f"runtime root or recovery journal for {root / skill} changed "
                                   "while parking; the nominal recovery path is untrusted")
                    break

                roots_changed = not configured_roots_match()
                if not _runtime_root_matches(root_path, root_fd):
                    failure = (f"{root / skill} was parked, but its runtime root changed "
                               "during retirement; the nominal recovery path is untrusted")
                    break
                if not _runtime_root_matches(recovery_path, recovery_fd):
                    failure = (f"{root / skill} was parked, but its recovery root changed "
                               "during retirement; the nominal recovery path is untrusted")
                    break
                if not _journal_matches(recovery_fd, journal_name, journal_fd):
                    failure = (f"{root / skill} was parked, but its recovery journal changed "
                               "during retirement; the nominal recovery path is untrusted")
                    break

                captured_expected = False
                if captured_raw_target is not None:
                    captured_candidate = Path(captured_raw_target)
                    if not captured_candidate.is_absolute():
                        captured_candidate = root_path / captured_candidate
                    captured_expected = (
                        captured_raw_target == raw_target and
                        captured_candidate.resolve(strict=False) == expected_resolved
                    )
                if not captured_expected:
                    retained.append(archive)
                    failure = (f"{root / skill} changed during retirement; its captured entry is "
                               f"preserved in {journal_name}")
                    break

                if is_relative_target:
                    try:
                        _install_absolute_recovery_mount(
                            journal_fd, expected_resolved, captured_raw_target
                        )
                    except OSError as error:
                        if (_runtime_root_matches(recovery_path, recovery_fd)
                                and _journal_matches(recovery_fd, journal_name, journal_fd)):
                            retained.append(raw_archive if _entry_present(journal_fd, "raw-mount")
                                            else archive)
                            failure = (f"could not preserve a stable recovery mount for {root / skill}: "
                                       f"{error}")
                        else:
                            failure = (f"recovery journal for {root / skill} changed while rebasing "
                                       "its relative target; the nominal recovery path is untrusted")
                        break
                    if not _journal_matches(recovery_fd, journal_name, journal_fd):
                        failure = (f"{root / skill} was parked, but its recovery journal changed "
                                   "while rebasing; the nominal recovery path is untrusted")
                        break

                retained.append(archive)
                if roots_changed or not configured_roots_match():
                    failure = (f"configured runtime roots changed while parking {root / skill}; "
                               f"its captured entry is preserved in {journal_name}")
                    break
            finally:
                if journal_fd is not None:
                    os.close(journal_fd)

            # A new entry can arrive immediately after the move.  Do not touch
            # it or claim the host is retired; preserve the original archive.
            if source_reoccupied or _entry_present(root_fd, skill):
                failure = (f"{root / skill} changed during retirement; its source link is "
                           f"preserved in {journal_name}")
                break
    finally:
        if recovery_fd is not None:
            if not _runtime_root_matches(recovery_path, recovery_fd):
                retained.clear()
                failure = failure or "recovery storage changed; the nominal recovery paths are untrusted"
            try:
                os.close(recovery_fd)
            except OSError:
                pass
        for _, _, _, root_fd, _ in removable:
            try:
                os.close(root_fd)
            except OSError:
                pass

    if not configured_roots_match():
        failure = failure or "configured runtime roots changed during retirement"
    if failure:
        held = "; ".join(str(archive) for archive in retained)
        suffix = f"; verified recovery retained: {held}" if held else ""
        sys.exit(f"cannot retire '{skill}' from {source_id}: {failure}{suffix}")

    archives = "; ".join(str(archive) for archive in retained)
    print(f"retired {skill} from {source_id}: parked {len(removable)} runtime slot(s) "
          f"outside runtime roots: {archives}")


def _git_reason(result, fallback):
    """The line of a failed Git command that says why, not its closing advice."""
    lines = (result.stderr or result.stdout).strip().splitlines()
    return next((line for line in lines if line.startswith(("fatal:", "error:"))),
                lines[-1] if lines else fallback)


def cmd_update(sources, dry):
    """Pull or preview every Git source. Returns one "folder: reason" per failure."""
    seen_roots = set()
    failures = []

    def failed(src, root, why):
        print(f"{src['id']}: update failed: {why}")
        failures.append(f"{root}: {why}")

    for src in sources:
        root = git_root(src["path"])
        if not root:
            print(f"{src['id']}: not a git repo, skipped")
            continue
        if str(root) in seen_roots:
            continue
        seen_roots.add(str(root))
        upstream = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--abbrev-ref",
             "--symbolic-full-name", "@{u}"],
            capture_output=True,
            text=True,
        )
        if upstream.returncode != 0:
            print(f"{src['id']}: no upstream, skipped")
            continue
        if dry:
            fetched = subprocess.run(
                ["git", "-C", str(root), "fetch", "--quiet"],
                capture_output=True,
                text=True,
            )
            if fetched.returncode != 0:
                failed(src, root, _git_reason(fetched, "git fetch failed"))
                continue
            name = upstream.stdout.strip()
            counts = subprocess.run(["git", "-C", str(root), "rev-list", "--left-right", "--count", "HEAD...@{u}"],
                                    capture_output=True, text=True)
            r = subprocess.run(["git", "-C", str(root), "diff", "--stat", "HEAD...@{u}"],
                               capture_output=True, text=True)
            if counts.returncode != 0 or r.returncode != 0 or len(counts.stdout.split()) != 2:
                failed(src, root, _git_reason(r if r.returncode else counts, "upstream comparison failed"))
                continue
            ahead, behind = (int(value) for value in counts.stdout.split())
            if ahead and behind:
                failed(src, root, f"{ahead} commit(s) ahead and {behind} behind {name}; cannot fast-forward")
            elif behind:
                print(f"{src['id']}: {behind} commit(s) behind {name}\n{r.stdout.rstrip()}")
            elif ahead:
                print(f"{src['id']}: {ahead} commit(s) ahead of {name}; nothing to pull")
            else:
                print(f"{src['id']}: up to date")
        else:
            r = subprocess.run(["git", "-C", str(root), "pull", "--ff-only"],
                               capture_output=True, text=True)
            if r.returncode != 0:
                failed(src, root, _git_reason(r, "git pull failed"))
            else:
                out = (r.stdout or r.stderr).strip()
                print(f"{src['id']}: {out.splitlines()[-1] if out else 'ok'}")
    return failures


def cmd_sync(roots, sources, no_pull=False):
    def refuse(why, lines):
        sys.exit("\n  ".join([f"sync refused, no link was changed: {why}", *lines]))

    failures = [] if no_pull else cmd_update(sources, dry=False)
    if failures:
        refuse("a source could not be updated", failures)

    def check_source_health(why):
        # A clean local Git folder with no remote is enough to link skills.
        # Pulling still needs an upstream; doctor --strict still reports the gap.
        skip = {"SOURCE-NOT-GIT", "SOURCE-NO-UPSTREAM"} if no_pull else {"SOURCE-NOT-GIT"}
        problems = [f"{kind} {where}: {detail}" for kind, where, detail in source_git_problems(sources)
                    if kind not in skip]
        if problems:
            refuse(why, problems)

    check_source_health("a source is not ready")
    plan, _ = resolve_plan(sources)
    targets = {name: checked_source_roots(roots, src, name)
               for name, (src, _) in plan.items()}
    check_source_health("a source changed while planning")
    recovered, recovery_problems = migrate_legacy_recovery_journals(roots)
    if recovery_problems:
        sys.exit("sync refused: legacy recovery journal(s) remain under active runtime root(s): "
                 + "; ".join(recovery_problems))
    present = {rname for rname, root in roots.items() if root.is_dir()}
    for rname, root in roots.items():
        if rname not in present:  # once per folder, not once per skill
            print(f"skip {rname}: skills folder is missing, nothing was linked there: {root}; "
                  "create it or remove it from [roots]")
    linked = relinked = 0
    for name, (src, path) in plan.items():
        slots = {rname: root for rname, root in targets[name].items() if rname in present}
        added, updated, skipped = link_one(slots, name, path, quiet=True)
        for line in skipped:
            print(line)
        linked += added
        relinked += updated
    cleaned = prune_dangling(roots, sources, quiet=True)
    print(f"sync: {len(plan)} skills resolved · linked={linked} relinked={relinked} "
          f"pruned={cleaned} recovery-migrated={len(recovered)}")


def owner_of(target, sources, plan, name):
    """Attribute an installed symlink to the source that actually holds its
    target (readlink), not merely the plan winner: a link can point at a
    shadowed copy after `add --source <shadow>` or drift."""
    if target:
        for src in sources:
            for _n, p in source_skills(src).items():
                try:
                    if p.resolve() == target:
                        return src["id"]
                except OSError:
                    continue
    w = plan.get(name)
    return w[0]["id"] if w else "?(unmanaged)"


def cmd_list(roots, sources):
    plan, _ = resolve_plan(sources)
    if not roots:
        sys.exit(f"manifest {MANIFEST} has no runtime roots under [roots]; see skills.toml.example")
    installed = {}
    for root in roots.values():
        if root.is_dir():
            for link in root.iterdir():
                if is_installed_skill_link(link):
                    installed.setdefault(link.name, link)
    for name, link in sorted(installed.items()):
        try:
            target = link.resolve()
        except OSError:
            target = None
        print(f"{name:32} {owner_of(target, sources, plan, name)}")


def skill_md_hash(path):
    try:
        return hashlib.sha256((path / "SKILL.md").read_bytes()).hexdigest()[:12]
    except OSError:
        return None


def is_installed_skill_link(path):
    return path.is_symlink() and not path.name.startswith(".")


def _own_launchers():
    """Resolved paths that start this copy of Skillbox."""
    here = Path(__file__).resolve()
    own = {here, Path(sys.argv[0]).resolve()}
    # `python -m skillbox` in a virtual environment: pip wrote the launcher beside
    # the interpreter. Trust that neighbour only when this file is installed in the
    # same environment. A checkout run by Homebrew's Python also has a neighbour
    # called `skillbox`, and that one is the npm program.
    if sys.prefix != sys.base_prefix and here.is_relative_to(Path(sys.prefix).resolve()):
        own.add((Path(sys.executable).parent / "skillbox").resolve())
    return own


def other_skillbox_on_path():
    """The program that typing `skillbox` starts, when that is not this one, else None.

    npm and Homebrew also ship a CLI called skillbox (no doctor, no scrub). Only the
    first match on PATH counts: a later one never runs.
    """
    first = shutil.which("skillbox")
    return first if first and Path(first).resolve() not in _own_launchers() else None


def source_git_problems(sources):
    """Return configured Git-source defects observable without network access."""
    problems = []
    seen = set()
    for src in sources:
        path = src["path"]
        if not path.is_dir():
            why = "is not a folder" if path.exists() else "does not exist"
            problems.append(("SOURCE-MISSING", src["id"], f"{path} {why}"))
            continue
        root = git_root(path)
        if not root:
            problems.append((
                "SOURCE-NOT-GIT",
                src["id"],
                f"{path} is not inside a Git clone",
            ))
            continue
        key = str(root.resolve())
        if key in seen:
            continue
        seen.add(key)

        def git(*args):
            return subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True,
                text=True,
            )

        branch = git("symbolic-ref", "--quiet", "--short", "HEAD")
        if branch.returncode != 0 or not branch.stdout.strip():
            head = git("rev-parse", "--short", "HEAD").stdout.strip() or "unknown"
            problems.append((
                "SOURCE-DETACHED",
                src["id"],
                f"{root} is detached at {head}; use a branch-backed canonical clone",
            ))

        git_dir = git("rev-parse", "--git-dir")
        git_common = git("rev-parse", "--git-common-dir")
        if git_dir.returncode == 0 and git_common.returncode == 0:
            def resolved_git_path(value):
                candidate = Path(value.strip())
                if not candidate.is_absolute():
                    candidate = root / candidate
                return candidate.resolve()

            if resolved_git_path(git_dir.stdout) != resolved_git_path(git_common.stdout):
                problems.append((
                    "SOURCE-WORKTREE",
                    src["id"],
                    f"{root} is a linked worktree; configure a normal canonical clone",
                ))

        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
        )
        if status.returncode == 0 and status.stdout.strip():
            problems.append((
                "SOURCE-DIRTY",
                src["id"],
                f"{root} has uncommitted source changes",
            ))

        upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if upstream.returncode != 0:
            problems.append((
                "SOURCE-NO-UPSTREAM",
                src["id"],
                f"{root} has no configured upstream",
            ))
            continue
        counts = git("rev-list", "--left-right", "--count", "HEAD...@{u}")
        if counts.returncode != 0 or len(counts.stdout.split()) != 2:
            problems.append((
                "SOURCE-NO-UPSTREAM",
                src["id"],
                f"{root} upstream comparison failed",
            ))
            continue
        ahead, behind = (int(value) for value in counts.stdout.split())
        if ahead and behind:
            kind = "SOURCE-DIVERGED"
            detail = (f"{root} is {ahead} commit(s) ahead and {behind} behind "
                      f"{upstream.stdout.strip()}")
        elif ahead:
            kind = "SOURCE-AHEAD"
            detail = f"{root} is {ahead} commit(s) ahead of {upstream.stdout.strip()}"
        elif behind:
            kind = "SOURCE-BEHIND"
            detail = f"{root} is {behind} commit(s) behind {upstream.stdout.strip()}"
        else:
            continue
        problems.append((kind, src["id"], detail))
    return problems


def doctor_problems(roots, sources):
    """Return (problems, installed, collisions, parity). Pure, no printing."""
    plan, collisions = resolve_plan(sources)
    problems = []
    for rname, root in roots.items():
        if not root.is_dir():
            problems.append(("MISSING-ROOT", rname, str(root)))
            continue
        try:
            for entry in root.iterdir():
                if _LEGACY_RECOVERY_JOURNAL_RE.fullmatch(entry.name):
                    problems.append((
                        "LEGACY-RECOVERY", f"{rname}/{entry.name}",
                        "run skillbox sync --no-pull to relocate it outside active runtime roots",
                    ))
        except OSError:
            # The normal per-skill pass will report actionable mount trouble;
            # do not turn an unreadable root into a false clean journal scan.
            pass
    installed = set()
    for root in roots.values():
        if root.is_dir():
            installed |= {entry.name for entry in root.iterdir() if is_installed_skill_link(entry)}
    # Iterate installed ∪ plan winners: a winner blocked by a real file/dir in
    # EVERY root is symlinked nowhere (absent from `installed`) and would slip by
    # unreported. MISSING stays guarded on is_installed so an available-but-
    # uninstalled skill is not falsely flagged as missing.
    external = external_names()
    for name in sorted(set(installed) | set(plan)):
        winner = plan.get(name)
        is_installed = name in installed
        if is_installed and not winner and name not in external:
            # Installed (symlinked somewhere) but no source repo owns it (informational,
            # not a blocked mount). A real local dir here is the skill's home, not an obstacle.
            problems.append(("UNMANAGED", name, "installed but no source repo owns it"))
        for rname, root in roots.items():
            if not root.is_dir():
                continue
            link = root / name
            if winner and rname not in source_roots(roots, winner[0]):
                if link.is_symlink():
                    problems.append(("DRIFTED", f"{rname}/{name}",
                                     f"source {winner[0]['id']} does not target this runtime"))
                continue
            if not link.is_symlink():
                if link.exists():
                    if winner:  # a real file blocks a skill that SHOULD mount → blocking
                        problems.append(("OCCUPIED", f"{rname}/{name}",
                                         "real file/dir blocks the mount (symlinks only are replaceable)"))
                elif winner and is_installed:
                    problems.append(("MISSING", f"{rname}/{name}",
                                     f"-> {winner[0]['id']} (present in other runtimes)"))
                continue
            if not link.exists():
                problems.append(("BROKEN", f"{rname}/{name}", f"-> {os.readlink(link)}"))
            elif winner and link.resolve() != winner[1].resolve():
                problems.append(("DRIFTED", f"{rname}/{name}",
                                 f"-> {os.readlink(link)} (winner: {winner[1]})"))
    for name, owners in sorted(collisions.items()):
        problems.append(("SHADOWED", name, f"{owners[0]} wins; shadowed: {owners[1:]}"))
    parity = {}
    for name in sorted(installed - external):
        hashes = {}
        for rname, root in roots.items():
            link = root / name
            if is_installed_skill_link(link) and link.exists():
                hashes[rname] = skill_md_hash(link)
        if len({h for h in hashes.values() if h}) > 1:
            problems.append(("PARITY", name, f"SKILL.md differs across runtimes: {hashes}"))
        parity[name] = {"roots": hashes, "consistent": len({h for h in hashes.values() if h}) <= 1}
    return problems, installed, collisions, parity


def cmd_doctor(roots, sources, as_json=False, strict=False):
    problems, installed, collisions, parity = doctor_problems(roots, sources)
    problems.extend(source_git_problems(sources))
    peer = other_skillbox_on_path()
    if peer:
        problems.append((
            "PATH-SHADOW", "skillbox",
            f"typing skillbox starts another program: {peer}; put this tool's folder "
            "first on PATH (npm/Homebrew name collision)",
        ))
    blocking_kinds = _STRICT_BLOCKING_DOCTOR_KINDS if strict else _BLOCKING_DOCTOR_KINDS
    blocking = [p for p in problems if p[0] in blocking_kinds]
    path_shadows = [p for p in problems if p[0] == "PATH-SHADOW"]
    if as_json:
        print(json.dumps({
            "roots": {k: str(v) for k, v in roots.items()},
            "skills_installed": len(installed),
            "problems": [{"kind": k, "where": w, "detail": d} for k, w, d in problems],
            "blocking": len(blocking),
            "strict": strict,
            "parity": parity,
        }, indent=2))
    else:
        for kind, where, detail in problems:
            print(f"{kind:12} {where}  {detail}")
        extra = ""
        if collisions:
            extra += f"; {len(collisions)} shadow(s)"
        if path_shadows:
            extra += f"; {len(path_shadows)} PATH-SHADOW(s)"
        print(f"doctor: {len(blocking)} blocking problem(s)" if blocking
              else f"doctor: clean ({len(installed)} skills across "
                   f"{sum(1 for r in roots.values() if r.is_dir())} runtimes)"
                   + extra)
    return 1 if blocking else 0


def cmd_status(roots, sources, as_json=False):
    problems, installed, collisions, parity = doctor_problems(roots, sources)
    missing_sources = [s for s in sources if not s["path"].is_dir()]
    for s in missing_sources:
        problems.append(("SOURCE-MISSING", s["id"], str(s["path"])))
    blocking = [p for p in problems if p[0] in _BLOCKING_DOCTOR_KINDS]
    warnings = [p for p in problems if p[0] not in _BLOCKING_DOCTOR_KINDS]
    parity_kinds = {"PARITY", "MISSING", "DRIFTED", "BROKEN", "MISSING-ROOT", "OCCUPIED"}
    parity_ok = not any(p[0] in parity_kinds for p in problems)
    healthy = len(blocking) == 0
    roots_present = sum(1 for r in roots.values() if r.is_dir())
    root_summary = {
        k: {"path": str(v), "exists": v.is_dir()}
        for k, v in roots.items()
    }
    source_summary = [
        {
            "id": s["id"],
            "path": str(s["path"]),
            "priority": s["priority"],
            "exists": s["path"].is_dir(),
        }
        for s in sources
    ]
    if as_json:
        print(json.dumps({
            "manifest": str(MANIFEST),
            "roots_total": len(roots),
            "roots_present": roots_present,
            "roots": root_summary,
            "sources_count": len(sources),
            "sources": source_summary,
            "skills_installed": len(installed),
            "shadows": len(collisions),
            "blocking_problems": len(blocking),
            "warnings": len(warnings),
            "parity_ok": parity_ok,
            "healthy": healthy,
            "parity": parity,
        }, indent=2))
    else:
        root_names = ", ".join(roots.keys()) if roots else "none"
        source_names = ", ".join(s["id"] for s in sources) if sources else "none"
        missing_note = f"; {len(missing_sources)} missing" if missing_sources else ""
        shadow_note = f" ({len(collisions)} shadow(s))" if collisions else ""
        parity_text = (
            "ok"
            if healthy
            else f"{len(blocking)} blocking problem(s); run `skillbox doctor` for details"
        )
        print(f"manifest: {MANIFEST}")
        print(f"roots:    {roots_present}/{len(roots)} present ({root_names})")
        print(f"sources:  {len(sources)} configured ({source_names}){missing_note}")
        print(f"skills:   {len(installed)} installed{shadow_note}")
        print(f"parity:   {parity_text}")
    return 0 if healthy else 1


def skill_description(path):
    try:
        for line in (path / "SKILL.md").read_text(errors="replace").split("\n")[:12]:
            if line.startswith("description:"):
                d = line[len("description:"):].strip().strip('"')
                return d[:220] + ("…" if len(d) > 220 else "")
    except OSError:
        pass
    return ""


# ── source management (manifest edits) ──────────────────────────────────────

def _resolve_manifest_write_target(path):
    """Resolve the real file to replace when updating an existing manifest.

    Preserves a symlinked manifest (for example ~/.skillbox/skills.toml linked
    to a tracked repo file) by targeting its resolved regular file, while
    failing closed on broken, looping, non-regular, untrusted, or home-escaping
    symlinks.
    """
    try:
        orig_st = os.lstat(path)
    except OSError as error:
        sys.exit(f"cannot update manifest {path}: {error}")

    uid = os.getuid()
    if stat.S_ISLNK(orig_st.st_mode):
        try:
            raw_link = os.readlink(path)
            target = path.resolve(strict=True)
            target_st = os.lstat(target)
        except (OSError, RuntimeError) as error:
            sys.exit(f"cannot update manifest {path}: symlink target cannot be resolved ({error})")
        if not stat.S_ISREG(target_st.st_mode):
            sys.exit(f"cannot update manifest {path}: symlink target {target} is not a regular file")
        if target_st.st_uid != uid:
            sys.exit(f"cannot update manifest {path}: symlink target {target} is not owned by the current user")
        if target_st.st_mode & 0o002:
            sys.exit(f"cannot update manifest {path}: symlink target {target} is world-writable")
        parent_dir = target.parent
        try:
            parent_st = os.lstat(parent_dir)
        except OSError as error:
            sys.exit(f"cannot update manifest {path}: target directory {parent_dir} cannot be inspected ({error})")
        if not stat.S_ISDIR(parent_st.st_mode):
            sys.exit(f"cannot update manifest {path}: target directory {parent_dir} is not a directory")
        if parent_st.st_uid != uid:
            sys.exit(f"cannot update manifest {path}: target directory {parent_dir} is not owned by the current user")
        if parent_st.st_mode & 0o002:
            sys.exit(f"cannot update manifest {path}: target directory {parent_dir} is world-writable")
        home = Path.home().resolve(strict=False)
        manifest_parent = path.parent.resolve(strict=False)
        if _is_within(manifest_parent, home) and not _is_within(target, home):
            sys.exit(f"cannot update manifest {path}: symlink target {target} escapes home directory {home}")
        return target, parent_dir, parent_st, target_st, orig_st, raw_link

    if not stat.S_ISREG(orig_st.st_mode):
        sys.exit(f"cannot update manifest {path}: expected a regular file")
    if orig_st.st_uid != uid:
        sys.exit(f"cannot update manifest {path}: not owned by the current user")
    try:
        parent_dir = path.parent.resolve(strict=True)
        parent_st = os.lstat(parent_dir)
    except (OSError, RuntimeError) as error:
        sys.exit(f"cannot update manifest {path}: parent directory cannot be resolved ({error})")
    return parent_dir / path.name, parent_dir, parent_st, orig_st, orig_st, None


def _write_manifest_text(path, text):
    """Atomically update an existing manifest, preserving a valid symlink."""
    target, parent_dir, parent_st, target_st, orig_st, raw_link = _resolve_manifest_write_target(path)
    mode = (stat.S_IMODE(target_st.st_mode) & 0o644) | 0o600
    tmp_name = f".{target.name}.tmp.{secrets.token_hex(8)}"
    parent_fd = None
    tmp_created = False
    try:
        try:
            parent_fd = _open_runtime_dir(parent_dir)
            held_parent = os.fstat(parent_fd)
        except OSError as error:
            sys.exit(f"cannot update manifest {path}: target directory {parent_dir} cannot be opened safely ({error})")
        if (not stat.S_ISDIR(held_parent.st_mode)
                or held_parent.st_dev != parent_st.st_dev
                or held_parent.st_ino != parent_st.st_ino):
            sys.exit(f"cannot update manifest {path}: target directory {parent_dir} changed while opening")
        if raw_link is not None and (held_parent.st_uid != os.getuid() or held_parent.st_mode & 0o002):
            sys.exit(f"cannot update manifest {path}: target directory {parent_dir} changed while opening")
        try:
            current_target = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as error:
            sys.exit(f"cannot update manifest {path}: target {target} changed before write ({error})")
        if (not stat.S_ISREG(current_target.st_mode)
                or current_target.st_dev != target_st.st_dev
                or current_target.st_ino != target_st.st_ino):
            sys.exit(f"cannot update manifest {path}: target {target} changed before write")

        try:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=parent_fd,
            )
            tmp_created = True
            try:
                handle = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
                if mode != 0o600:
                    os.fchmod(handle.fileno(), mode)
        except OSError as error:
            sys.exit(f"cannot update manifest {path}: failed to stage replacement ({error})")

        if raw_link is not None:
            try:
                now_link = os.lstat(path)
                now_raw = os.readlink(path)
            except OSError as error:
                sys.exit(f"cannot update manifest {path}: symlink changed before replace ({error})")
            if (not stat.S_ISLNK(now_link.st_mode)
                    or now_link.st_dev != orig_st.st_dev
                    or now_link.st_ino != orig_st.st_ino
                    or now_raw != raw_link):
                sys.exit(f"cannot update manifest {path}: symlink changed before replace")
        try:
            now_target = os.stat(target.name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as error:
            sys.exit(f"cannot update manifest {path}: target {target} changed before replace ({error})")
        if (not stat.S_ISREG(now_target.st_mode)
                or now_target.st_dev != target_st.st_dev
                or now_target.st_ino != target_st.st_ino):
            sys.exit(f"cannot update manifest {path}: target {target} changed before replace")

        try:
            os.replace(tmp_name, target.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            tmp_created = False
        except OSError as error:
            sys.exit(f"cannot update manifest {path}: failed to replace target ({error})")
    finally:
        if tmp_created and parent_fd is not None:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
        if parent_fd is not None:
            os.close(parent_fd)


def _resolve_source_path(path):
    """A source path points at a skills dir (subfolders each holding SKILL.md).
    Accept either that dir or a repo root containing a `skills/` subdir; return
    the dir that actually yields ≥1 skill, or None."""
    # Absolute, not resolved: the manifest is read from any working directory,
    # but a user's symlinked source dir should stay spelled the way they gave it.
    p = Path(os.path.expanduser(path)).absolute()
    if not p.is_dir():
        return None
    for cand in (p, p / "skills"):
        if source_skills({"path": cand, "single_skill": None}):
            return cand
    return None


def cmd_source_add(name, path, priority=None):
    """Add a local source repo to the manifest (e.g. a teammate's clone). Born
    lowest precedence, so without --priority it shadows nothing already listed.
    The next sync links its skills. `source rm` removes the entry; links stay."""
    require_name(name)
    _, sources = load()
    if any(s["id"] == name for s in sources):
        sys.exit(f"source '{name}' already exists; pick another id (or `skillbox source rm {name}` first)")
    resolved = _resolve_source_path(path)
    if resolved is None:
        sys.exit(f"no skills found at {path}; point at a dir of SKILL.md folders "
                 "(or a repo root containing skills/)")
    if priority is None:  # lowest precedence: a teammate source never shadows your own
        priority = max([s["priority"] for s in sources], default=0) + 10
    existing = MANIFEST.read_text(encoding="utf-8")
    sep = "\n" if existing and not existing.endswith("\n") else ""
    updated = existing + sep + f"\n[sources.{_toml_key(name)}]\npath = {_toml_string(resolved)}\npriority = {priority}\n"
    _write_manifest_text(MANIFEST, updated)
    n = len(source_skills({"path": resolved, "single_skill": None}))
    print(f"added source '{name}' (priority {priority}, {n} skills) -> {resolved}")
    print("this linked nothing: the next `skillbox sync` links its skills, except names listed in `external`. "
          "Where two sources share a name, the lower priority number wins (a tie goes to the one listed first)")
    print(f"to leave some out, first add exclude = [\"skill-name\"] under [sources.{_toml_key(name)}] in {MANIFEST}")
    print(f"reverse: skillbox source rm {name}")


def _matches_source_header(line, name):
    stripped = line.strip()
    for header in (f"[sources.{name}]", f"[sources.{_toml_string(name)}]"):
        if stripped == header:
            return True
        if stripped.startswith(header):
            rest = stripped[len(header):].lstrip()
            if rest.startswith("#"):
                return True
    return False


def cmd_source_rm(name):
    """Remove a source's block from the manifest (reverse of source add).
    Preserves the rest of the file; leaves any already-mounted symlinks for
    `doctor`/`rm` to reconcile."""
    require_name(name)
    lines = MANIFEST.read_text(encoding="utf-8").splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _matches_source_header(line, name)), None)
    if start is None:
        sys.exit(f"no source '{name}' in {MANIFEST}")
    end = start + 1
    while end < len(lines) and not lines[end].lstrip().startswith("["):
        end += 1
    # Preserve blank/comment lines that head the NEXT table so source rm never eats user comments.
    while end - 1 > start and (lines[end - 1].strip() == "" or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    if start > 0 and lines[start - 1].strip() == "":  # drop the separating blank line we added
        start -= 1
    del lines[start:end]
    _write_manifest_text(MANIFEST, "".join(lines))
    print(f"removed source '{name}' from {MANIFEST}")
    print("its skills stay linked for now. The next `skillbox sync` moves a name another source also provides "
          "to that source, or says why it cannot. The others stay until you run `skillbox rm <name>`; doctor "
          "lists them as UNMANAGED.")


# ── git view (read-only: per-skill uncommitted diff + version history) ───────

def _skill_git(path):
    """(gitroot, relpath-str) if the skill folder sits under a git repo, else (None, None)."""
    root = git_root(path)
    if not root:
        return None, None
    try:
        return root, str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return None, None


def gitinfo(path, n=25):
    """Read-only git view of a skill folder: uncommitted diff vs HEAD (new files
    included) + recent history touching the folder. Returns {git, diff, clean,
    log:[{hash,date,subj}], repo}. NEVER writes, not even the Git index."""
    root, rel = _skill_git(path)
    if not root:
        return {"git": False, "diff": "", "clean": True, "log": [], "repo": ""}

    def g(*a):
        return subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, errors="replace").stdout

    # Before the first commit there is no HEAD: compare with Git's empty tree instead.
    base = (g("rev-parse", "--verify", "--quiet", "HEAD")
            or g("hash-object", "-t", "tree", os.devnull)).strip()
    diff = g("diff", base, "--", rel)
    # `git diff` leaves out files that were never added, which is all of a new skill.
    for new_file in g("ls-files", "--others", "--exclude-standard", "-z", "--", rel).split("\0"):
        if new_file:
            diff += g("diff", "--no-index", "--", os.devnull, new_file)
    diff = diff.rstrip()
    log = []
    for line in g("log", f"-{n}", "--format=%h%x09%ad%x09%s", "--date=short", "--", rel).splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            log.append({"hash": parts[0], "date": parts[1], "subj": parts[2]})
    return {"git": True, "diff": diff, "clean": not diff, "log": log, "repo": root.name}


def cmd_diff(sources, name):
    name = require_name(name)
    src, path = resolve(name, sources)
    if not src:
        sys.exit(f"not found: {name}")
    info = gitinfo(path)
    if not info["git"]:
        print(f"{name}: not under a git repo ({path})")
    elif info["clean"]:
        print(f"{name}: no uncommitted changes (clean in {info['repo']})")
    else:
        print(info["diff"])


def cmd_log(sources, name):
    name = require_name(name)
    src, path = resolve(name, sources)
    if not src:
        sys.exit(f"not found: {name}")
    info = gitinfo(path)
    if not info["git"]:
        print(f"{name}: not under a git repo ({path})")
    elif not info["log"]:
        print(f"{name}: no commit history for this folder")
    else:
        for c in info["log"]:
            print(f"{c['hash']} {c['date']} {c['subj']}")


def _dispatch_command(command, words, options, roots, sources):
    """Run one already-parsed command against one manifest snapshot."""
    as_json = "--json" in options
    dry_run = "--dry-run" in options
    if command == "list":
        cmd_list(roots, sources)
    elif command == "new":
        cmd_new(roots, sources, *words, options.get("--repo"))
    elif command == "add":
        cmd_add(roots, sources, *words, options.get("--source"))
    elif command == "rm":
        cmd_rm(roots, sources, *words)
    elif command == "retire":
        cmd_retire(roots, sources, *words, options.get("--source"))
    elif command == "promote":
        cmd_promote(roots, sources, *words, options.get("--to"))
    elif command == "source add":
        p = options.get("--priority")
        try:
            priority = int(p) if p else None
        except ValueError:
            sys.exit(f"--priority needs an integer, got {p!r}")
        cmd_source_add(*words, priority)
    elif command == "source rm":
        cmd_source_rm(*words)
    elif command == "diff":
        cmd_diff(sources, *words)
    elif command == "log":
        cmd_log(sources, *words)
    elif command == "scrub":
        sys.exit(cmd_scrub(sources, *words, to_id=options.get("--to"), dry_run=dry_run, as_json=as_json))
    elif command == "doctor":
        sys.exit(cmd_doctor(roots, sources, as_json=as_json, strict="--strict" in options))
    elif command == "status":
        sys.exit(cmd_status(roots, sources, as_json=as_json))
    elif command == "sync":
        cmd_sync(roots, sources, no_pull="--no-pull" in options)
    elif command == "update":
        sys.exit(1 if cmd_update(sources, dry_run) else 0)
    else:
        raise AssertionError(f"{command} is in _COMMANDS but has no handler")


_KNOWN_HOSTS = (
    ("claude", "~/.claude/skills", ("~/.claude/skills", "~/.claude")),
    ("codex", "~/.agents/skills", ("~/.agents/skills", "~/.agents", "~/.codex")),
    ("cursor", "~/.cursor/skills", ("~/.cursor/skills", "~/.cursor")),
    ("antigravity", "~/.gemini/config/skills",
     ("~/.gemini/config/skills", "~/.gemini/config", "~/.gemini")),
    ("grok", "~/.grok/skills", ("~/.grok/skills", "~/.grok")),
    ("hermes", "~/.hermes/skills", ("~/.hermes/skills", "~/.hermes")),
)
_DEFAULT_INIT_HOSTS = ("claude", "codex", "cursor")


def _detect_hosts():
    """Return (roots_dict, detected_names, used_fallback) for installed agent hosts."""
    roots = {}
    detected = []
    for name, root_path, probes in _KNOWN_HOSTS:
        if any(Path(os.path.expanduser(p)).exists() for p in probes):
            roots[name] = root_path
            detected.append(name)
    if roots:
        return roots, detected, False
    for name, root_path, _ in _KNOWN_HOSTS:
        if name in _DEFAULT_INIT_HOSTS:
            roots[name] = root_path
    return roots, [], True


def _render_init_toml(roots, source_path):
    lines = [
        "# skillbox manifest generated by `skillbox init`.",
        "# Edit [roots] or [sources.*] as needed, then run:",
        "#   skillbox sync --no-pull && skillbox doctor",
        "",
        "[roots]",
    ]
    for name, path in roots.items():
        lines.append(f"{name} = {_toml_string(path)}")
    lines.extend([
        "",
        "[sources.personal]",
        f"path = {_toml_string(source_path)}",
        "priority = 1",
        "",
    ])
    return "\n".join(lines)


def _init_refusal(force):
    """Why init must not write the manifest, or None. Asked again under the lock."""
    if MANIFEST.is_symlink() and not MANIFEST.exists():
        return (f"manifest already exists at {MANIFEST}, but it is a link to a missing file "
                f"({os.readlink(MANIFEST)}); fix or remove the link first")
    if MANIFEST.exists() and not force:
        return f"manifest already exists at {MANIFEST}; pass --force to overwrite"
    if MANIFEST.exists():
        try:
            _resolve_manifest_write_target(MANIFEST)  # refuse the same files and links as `source add`
        except SystemExit as unsafe:
            return str(unsafe.code)
    return None


def _keep_manifest_copy():
    """Copy the current manifest into the state folder, never over an older copy.
    Only the owner can read the copy, like the manifest `_atomic_write_text` makes."""
    old = MANIFEST.read_bytes()
    for n in itertools.count(1):
        copy = CONFIG_DIR / f"{MANIFEST.name}.bak{n}"
        try:
            with open(copy, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
                f.write(old)
            return copy
        except FileExistsError:
            continue


def cmd_init(dry_run=False, force=False, as_json=False, source=None):
    roots, detected, used_fallback = _detect_hosts()
    source_path = "~/src/my-skills/skills"
    if source is not None:
        given = Path(os.path.expanduser(source)).absolute()
        # Same rule as `source add`: a repository root stands for its skills/ folder.
        # Unlike `source add`, an empty or future folder is fine: `new` fills it.
        source_path = str(given / "skills" if (given / "skills").is_dir() else given)
    n_skills = bad_source = None
    try:
        if source is not None:
            source_path = str(_resolve_source_path(source) or source_path)
        n_skills = len(source_skills({"path": Path(os.path.expanduser(source_path)), "single_skill": None}))
    except SystemExit as invalid:  # every later command would stop on that folder too
        bad_source = f"{invalid.code} (found under {source or source_path})"
    toml_text = _render_init_toml(roots, source_path)
    root_paths = [Path(os.path.expanduser(path)) for path in roots.values()]
    missing_roots = [path for path in root_paths if not path.is_dir()]
    exists = MANIFEST.exists() or MANIFEST.is_symlink()
    refusal = _init_refusal(force) or bad_source

    payload = {
        "manifest": str(MANIFEST),
        "exists": exists,
        "dry_run": dry_run,
        "force": force,
        "would_write": refusal is None,
        "detected_hosts": detected,
        "used_fallback": used_fallback,
        "roots": roots,
        "missing_roots": [str(path) for path in missing_roots],
        "sources": {"personal": {"path": source_path, "priority": 1, "skills": n_skills}},
    }

    if dry_run:
        if as_json:
            payload["toml"] = toml_text
            print(json.dumps(payload, indent=2))
        else:
            print(toml_text, end="")
            # Comments, so that redirected output is still a valid manifest.
            if refusal:
                print(f"# init would stop: {refusal}")
            else:
                for path in missing_roots:
                    print(f"# init would also create the missing folder {path}")
                if exists:
                    print(f"# init would keep a copy of the current manifest in {CONFIG_DIR}")
        return 0

    def refuse(why):
        if as_json:
            print(json.dumps({**payload, "written": False, "error": why}, indent=2))
            return 1
        sys.exit(why)

    if refusal:
        return refuse(refusal)

    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with mutation_lock():
        refusal = _init_refusal(force)
        if refusal:
            return refuse(refusal)
        # Folders first: if one cannot be made, there is no manifest naming it.
        for path in missing_roots:
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                return refuse(f"cannot create the skills folder {path}: {error.strerror}; "
                              "the manifest was not changed")
        target = MANIFEST.resolve()  # a linked manifest stays a link; the file it names is replaced
        try:
            backup = _keep_manifest_copy() if MANIFEST.exists() else None
            _atomic_write_text(target, toml_text)
        except OSError as error:
            return refuse(f"cannot write the manifest {target}: {error.strerror}; it was not changed")

    if as_json:
        payload["written"] = True
        payload["backup"] = str(backup) if backup else None
        print(json.dumps(payload, indent=2))
    else:
        for path in missing_roots:
            print(f"created {path}")
        if backup:
            print(f"kept the previous manifest at {backup}")
        host_list = ", ".join(roots)
        suffix = " (starter defaults; no agent roots detected)" if used_fallback else ""
        linked_to = f" (a link to {target})" if MANIFEST.is_symlink() else ""
        print(f"wrote {MANIFEST}{linked_to} with hosts: {host_list}{suffix}")
        print(f"source: personal -> {source_path} ({n_skills} skills)")
        if not n_skills:
            print("no skills there yet: make one with `skillbox new <name>`, or point at another "
                  "folder with `skillbox init --force --source PATH`")
        source_root = Path(os.path.expanduser(source_path))
        git_dir = source_root if (source_root / ".git").exists() else source_root.parent
        if (git_dir / ".git").exists() or (git_dir / ".git").is_file():
            upstream = subprocess.run(
                ["git", "-C", str(git_dir), "rev-parse", "--abbrev-ref",
                 "--symbolic-full-name", "@{u}"],
                capture_output=True,
                text=True,
            )
            if upstream.returncode != 0:
                print("note: this source has no Git upstream; "
                      "skillbox sync --no-pull can still link it, "
                      "and skillbox doctor --strict will ask for a remote")
        print("next: skillbox sync --no-pull && skillbox doctor")
    return 0


_MUTATING_COMMANDS = frozenset({
    "new", "add", "rm", "retire", "promote", "source add", "source rm", "sync", "update",
})

_HELP_OPTIONS = frozenset({"--help", "-h"})

# The whole command line contract: the words each command takes ([optional] in
# brackets), then its options, True when the option takes a value.
_COMMANDS = {
    "init": ((), {"--dry-run": False, "--force": False, "--json": False, "--source": True}),
    "list": ((), {}),
    "new": (("<name>",), {"--repo": True}),
    "add": (("<name>",), {"--source": True}),
    "rm": (("<name>",), {}),
    "retire": (("<name>",), {"--source": True}),
    "promote": (("<name>",), {"--to": True}),
    "source add": (("<id>", "<path>"), {"--priority": True}),
    "source rm": (("<id>",), {}),
    "diff": (("<name>",), {}),
    "log": (("<name>",), {}),
    "scrub": (("[<name>]",), {"--to": True, "--dry-run": False, "--json": False}),
    "doctor": ((), {"--json": False, "--strict": False}),
    "status": ((), {"--json": False}),
    "sync": ((), {"--no-pull": False}),
    "update": ((), {"--dry-run": False}),
}


def _parse_args(args):
    """Read the command line once: (command, words, options), or None for help.

    Runs before any manifest, lock, source or mount access and refuses whatever it
    does not understand, so a typo can never turn a preview into a real pull,
    relink or manifest edit, and no part of a request is dropped in silence.
    """
    command, rest = args[0], args[1:]
    if command == "source" and rest:
        if rest[0] in _HELP_OPTIONS:
            return None
        command, rest = f"source {rest[0]}", rest[1:]
    if command not in _COMMANDS:
        sys.exit(f"unknown or incomplete command: {' '.join(args)!r}\n{__doc__}")
    expected, allowed = _COMMANDS[command]

    def refuse(why):
        usage = [line for line in __doc__.splitlines() if line.startswith(f"  skillbox {command} ")]
        sys.exit("\n".join([why, "usage:", *usage]))

    words, options, wants_help = [], {}, False
    tokens = iter(rest)
    for token in tokens:
        if token in _HELP_OPTIONS:
            wants_help = True
        elif token in allowed and allowed[token]:
            value = next(tokens, "")
            if not value.strip() or value.startswith("--") or value in _HELP_OPTIONS:
                refuse(f"{token} needs a value")
            if command == "init" and token == "--source" and value.startswith("-"):
                refuse("--source needs a path (use ./ for a name starting with '-')")
            if token in options:
                refuse(f"{token} is given twice")
            options[token] = value
        elif token in allowed:
            options[token] = True
        elif token.startswith("-"):
            refuse(f"unknown option for {command}: {token}")
        else:
            words.append(token)
    if wants_help:
        return None
    if "" in words:
        refuse(f"empty argument for {command}")
    if len(words) > len(expected):
        refuse(f"{command} does not take: {' '.join(words[len(expected):])}")
    missing = [word for word in expected[len(words):] if not word.startswith("[")]
    if missing:
        refuse(f"{command} needs {' '.join(missing)}")
    return command, words, options


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return
    # Version is identity-only: no manifest, no home config, no fleet touch.
    if args[0] == "--version":
        if len(args) != 1:
            sys.exit(f"unknown option for --version: {args[1]}")
        print(f"skillbox {VERSION}")
        return
    if args[0] in _HELP_OPTIONS:
        if len(args) != 1:
            sys.exit(f"unknown option for {args[0]}: {args[1]}")
        print(__doc__)
        return
    parsed = _parse_args(args)
    if parsed is None:
        print(__doc__)
        return
    command, words, options = parsed
    if command == "init":
        sys.exit(cmd_init(
            dry_run="--dry-run" in options,
            force="--force" in options,
            as_json="--json" in options,
            source=options.get("--source"),
        ))
    if not MANIFEST.exists():
        sys.exit(f"no manifest at {MANIFEST}\n"
                 "create it:  skillbox init\n"
                 f"or copy:    mkdir -p {MANIFEST.parent} && cp skills.toml.example {MANIFEST}\n"
                 "then edit the [sources.*] paths to point at your skill repos.")
    if command in _MUTATING_COMMANDS:
        # Acquire first, then take a fresh snapshot. Otherwise a command that
        # waited behind `retire` could act on the manifest it read beforehand.
        with mutation_lock():
            roots, sources = load()
            return _dispatch_command(command, words, options, roots, sources)
    roots, sources = load()
    return _dispatch_command(command, words, options, roots, sources)


if __name__ == "__main__":
    main()
