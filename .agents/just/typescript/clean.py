"""Preview TypeScript scratch, build and dependency cleanup; remove only with --apply."""

import argparse
import json
import os
import re

from cleanup_support import hours, item, run, walk

WORK = ".jnprofile-typescript"
INDEX = re.compile(r"tmp[a-z0-9_]{8}\.index(?:\.lock)?$")
LEAF = re.compile(r"\.jnprofile-typescript-[a-z0-9_]{8}\.tsconfig\.json$")


def scratch(path, kind):
    """Recognize the profile's own scratch formats without following links."""
    if path.is_symlink() or not path.is_file():
        return "scratch path is linked or is not an ordinary file"
    try:
        if kind == "index":
            with path.open("rb") as handle:
                return None if handle.read(4) == b"DIRC" else "unknown scratch index header"
        data = json.loads(path.read_text())
        if (
            isinstance(data, dict)
            and set(data) == {"extends", "files"}
            and data["extends"] == "./tsconfig.json"
            and isinstance(data["files"], list)
            and all(isinstance(name, str) for name in data["files"])
        ):
            return None
    except (OSError, ValueError):
        pass
    return "unknown temporary compiler config"


def dependencies(root):
    """Select only the local npm dependency directory, with a reproducible lock file."""
    keep = None
    try:
        package = json.loads((root / "package.json").read_text())
        lock = json.loads((root / "package-lock.json").read_text())
        if (
            not isinstance(lock, dict)
            or type(lock.get("lockfileVersion")) is not int
            or lock["lockfileVersion"] not in (1, 2, 3)
            or not isinstance(lock.get("packages", lock.get("dependencies")), dict)
        ):
            keep = "package-lock.json is not a recognized npm lock"
        elif package.get("name") and lock.get("name") and package["name"] != lock["name"]:
            keep = "package and lock file name different projects"
    except (OSError, ValueError, AttributeError):
        keep = "a readable npm package-lock.json is required for a dependency reset"
    if os.environ.get("npm_lifecycle_event"):
        keep = "an npm lifecycle command is active in this environment"
    return item(
        root / "node_modules",
        "explicit reset of local npm dependencies",
        "npm ci reinstalls packages; local patches and links must be restored separately",
        keep,
    )


def candidates(root, args):
    """Retain warm build information and framework caches during routine cleanup."""
    if args.part == "deps":
        yield dependencies(root)
        return
    if args.part == "cache":
        work = root / WORK
        if work.is_dir() and not work.is_symlink():
            for path in sorted(work.iterdir()):
                if INDEX.fullmatch(path.name):
                    yield item(
                        path,
                        "old scratch index left by a profile step",
                        "none",
                        scratch(path, "index"),
                        check=lambda path=path: scratch(path, "index"),
                    )
        for path in sorted(root.iterdir()):
            if LEAF.fullmatch(path.name):
                yield item(
                    path,
                    "old temporary compiler config left by a profile step",
                    "none",
                    scratch(path, "config"),
                    check=lambda path=path: scratch(path, "config"),
                )
        return
    for name in ("build", "integration-build", "quick-build", "test-paths"):
        yield item(root / WORK / name, "explicit profile compilation output reset", "recompile before running tests")
    if args.incremental:
        for folder, _, files in walk(root):
            for name in files:
                if name.endswith(".tsbuildinfo"):
                    path = folder / name
                    try:
                        data = {} if path.is_symlink() else json.loads(path.read_text())
                        known = isinstance(data, dict) and isinstance(data.get("version"), str)
                        known = known and (
                            isinstance(data.get("fileNames"), list) or isinstance(data.get("program"), dict)
                        )
                    except (OSError, ValueError):
                        known = False
                    yield item(
                        path,
                        "explicit TypeScript build information reset",
                        "next compilation is cold",
                        None if known else "unknown TypeScript build information format",
                    )
    if args.coverage:
        for name in (
            "c8",
            "c8-integration",
            "c8-cov",
            "integration",
            "lcov.info",
            "kept.info",
            "run.json",
            "integration-run.json",
        ):
            yield item(root / WORK / name, "explicit coverage report reset", "rerun tests and coverage checks")
    if args.dist:
        yield item(
            root / "dist",
            "explicit project-root distribution output reset",
            "rebuild or republish outputs; retained releases must be stored elsewhere",
        )


def main(argv=None):
    """Implement cleanup without starting node, npm, tsc or another project command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="part", required=True)
    for name in ("cache", "build", "deps"):
        part = commands.add_parser(name)
        part.add_argument("--apply", action="store_true")
        part.add_argument("--json", action="store_true")
        part.add_argument("--min-age", type=hours, default=2.0, metavar="HOURS")
        if name == "build":
            part.add_argument(
                "--incremental", action="store_true", help="reset recognized TypeScript build information"
            )
            part.add_argument("--coverage", action="store_true", help="reset coverage reports and inputs")
            part.add_argument("--dist", action="store_true", help="reset the project-root dist directory")
    return run(parser.parse_args(argv), "typescript", candidates)


if __name__ == "__main__":
    raise SystemExit(main())
