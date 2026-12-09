"""Filesystem guards shared by this profile's cleanup commands; standard library only."""

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

IDLE = 2 * 3600
SKIP = {
    ".git",
    ".agents",
    ".claude",
    ".codex",
    ".venv",
    "venv",
    "env",
    "node_modules",
    ".local",
    ".pixi",
    "dist",
    "build",
    "htmlcov",
    "coverage",
    ".jnprofile-python",
    ".jnprofile-typescript",
}


def git(root, *args):
    """Read Git state without refreshing the index or fetching."""
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        errors="surrogateescape",
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Git could not verify project files")
    return result.stdout


def walk(root):
    """Walk project sources without entering environments, other repositories or linked folders."""
    for folder, dirs, files in os.walk(root, followlinks=False):
        here = Path(folder)
        if here != root and os.path.lexists(here / ".git"):
            dirs[:] = []
            continue
        dirs[:] = sorted(name for name in dirs if name not in SKIP and not (here / name).is_symlink())
        yield here, dirs, sorted(files)


def item(path, reason, cost, keep=None, check=None):
    """Describe a candidate without granting permission to remove it."""
    return {"path": Path(path), "reason": reason, "cost": cost, "keep": keep, "check": check}


def measure(path):
    """Count allocated bytes and newest activity, without following directory or file links."""
    newest, total, seen = 0.0, 0, set()
    pending = [path]
    while pending:
        current = pending.pop()
        info = current.lstat()
        newest = max(newest, info.st_mtime)
        identity = (info.st_dev, info.st_ino)
        if identity not in seen:
            total += getattr(info, "st_blocks", (info.st_size + 511) // 512) * 512
            seen.add(identity)
        if stat.S_ISDIR(info.st_mode):
            if os.path.lexists(current / ".git"):
                raise RuntimeError("candidate contains another Git repository")
            pending.extend(current.iterdir())
    return total, newest


def safe(root, path, age):
    """Keep tracked, unignored, linked, external, recently used or unreadable candidates."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return "outside the selected project", 0
    if not relative.parts or any(part in {".git", ".agents", ".claude", ".codex", ".."} for part in relative.parts):
        return "protected project metadata", 0
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return "path is a symbolic link or has a linked parent", 0
    if not path.exists():
        return "item no longer exists", 0
    folded = git(root, "config", "--bool", "--get", "--default", "false", "core.ignorecase").strip() == "true"
    normalize = str.casefold if folded else str
    name = normalize(relative.as_posix())
    tracked = git(root, "ls-files", "-z").split("\0")
    if any(normalize(file) == name or normalize(file).startswith(name + "/") for file in tracked if file):
        return "Git tracks this item or files inside it", 0
    ignored = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-q", "--", relative.as_posix()],
        capture_output=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if ignored.returncode != 0:
        return "Git has not declared this item ignored", 0
    try:
        total, newest = measure(path)
    except (OSError, RuntimeError) as exc:
        return f"cannot inspect all contents: {exc}", 0
    if time.time() - newest < age:
        return "item has recent file activity", total
    return None, total


def remove(root, path):
    """Anchor removal to no-follow directory descriptors; never traverse a replaced parent link."""
    relative = path.relative_to(root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for part in relative.parts[:-1]:
            next_descriptor = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        name = relative.parts[-1]
        info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError("item became a symbolic link")
        if stat.S_ISDIR(info.st_mode):
            if not shutil.rmtree.avoids_symlink_attacks:
                raise RuntimeError("this platform cannot remove directories without following links")
            shutil.rmtree(name, dir_fd=descriptor)
        elif stat.S_ISREG(info.st_mode):
            os.unlink(name, dir_fd=descriptor)
        else:
            raise RuntimeError("item is not an ordinary file or directory")
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def lock(root, language):
    """Serialize cleanup writers for this project without leaving a stale process lock."""
    common = Path(git(root, "rev-parse", "--git-common-dir").strip())
    common = (root / common).resolve()
    identity = hashlib.sha256(str(root).encode()).hexdigest()[:16]
    path = common / f"jnprofile-{language}-clean-{identity}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another cleanup writer is running") from exc
        yield


def busy(root, language):
    """Keep all candidates while a profile step has an unfinished run marker."""
    work = root / f".jnprofile-{language}"
    if work.is_symlink():
        return "profile work directory is linked"
    if work.is_dir() and any(work.glob("*.pending")):
        return "profile has an unfinished run; finish or rerun that step first"
    return None


def run(args, language, candidates):
    """Print decisions and remove only explicitly requested, rechecked candidates."""
    root = Path.cwd().resolve()
    failed = False
    try:
        git(root, "rev-parse", "--show-toplevel")
        context = lock(root, language) if args.apply else contextlib.nullcontext()
        with context:
            for candidate in candidates(root, args):
                path = Path(os.path.abspath(candidate["path"]))
                if not os.path.lexists(path):
                    continue
                check = candidate["check"] or (lambda: None)
                keep = candidate["keep"] or check() or busy(root, language)
                reason, size = safe(root, path, args.min_age * 3600) if not keep else (keep, 0)
                keep = keep or reason
                row = {
                    "part": f"clean-{args.part}",
                    "path": str(path),
                    "action": "keep" if keep else "remove",
                    "reason": keep or candidate["reason"],
                    "cost": candidate["cost"],
                    "bytes": size,
                    "result": "kept" if keep else "planned",
                }
                if args.apply and not keep:
                    try:
                        reason, _ = safe(root, path, args.min_age * 3600)
                        changed = reason or check() or busy(root, language)
                        if changed:
                            row.update(result="kept", reason=changed)
                        else:
                            remove(root, path)
                            row["result"] = "removed"
                    except (OSError, RuntimeError) as exc:
                        row.update(result="failed", reason=str(exc))
                        failed = True
                if args.json:
                    print(json.dumps(row, ensure_ascii=True))
                else:
                    print(f"{row['result']} {path}: {row['reason']}; cost: {row['cost']}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"clean: {exc}", file=sys.stderr)
        return 2
    return int(failed)


def hours(value):
    """Accept a finite nonnegative idle time, in hours."""
    import math

    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError("idle time must be finite and nonnegative")
    return number
