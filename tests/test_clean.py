"""Test profile cleanup only in disposable Git projects, including the real installer."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
LANGUAGE = REPO.name.removeprefix("jnprofile-")
FOLDER = REPO / ".agents/just" / LANGUAGE
sys.dont_write_bytecode = True
sys.path.insert(0, str(FOLDER))
SPEC = importlib.util.spec_from_file_location("profile_cleanup", FOLDER / "clean.py")
CLEAN = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CLEAN)
sys.path.pop(0)

IGNORE = """__pycache__/
*.pyc
*.tsbuildinfo
.venv/
node_modules/
.local/
dist/
build/
htmlcov/
.coverage
.pytest_cache/
.ruff_cache/
.mypy_cache/
.jnprofile-python/
.jnprofile-typescript/
.jnprofile-typescript-*.tsconfig.json
"""


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project with spaces"
        self.root.mkdir()
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "GITHUB_"))
            and key not in {"CI", "JLOG_RUN", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "npm_lifecycle_event"}
        }
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "cleanup@example.invalid")
        self.git("config", "user.name", "Cleanup tests")
        self.write(".gitignore", IGNORE)
        self.write("pyproject.toml", '[project]\nname="app"\nversion="1.0.0"\n')
        self.write("uv.lock", 'version=1\n[[package]]\nname="app"\nversion="1.0.0"\nsource={virtual="."}\n')
        self.write("package.json", json.dumps({"name": "app", "version": "1.0.0"}))
        self.write("package-lock.json", json.dumps({"name": "app", "lockfileVersion": 3, "packages": {}}))
        self.git("add", ".")
        self.git("commit", "-qm", "project inputs")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), *args], env=self.env, capture_output=True, text=True, check=True
        ).stdout

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def invoke(self, part="cache", *flags, age=True, env=None, ok=True):
        command = [sys.executable, "-B", str(FOLDER / "clean.py"), part, "--json"]
        if age:
            command += ["--min-age", "0"]
        result = subprocess.run([*command, *flags], cwd=self.root, env=env or self.env, capture_output=True, text=True)
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def rows(self, part="cache", *flags, **kwargs):
        return [json.loads(line) for line in self.invoke(part, *flags, **kwargs).stdout.splitlines()]

    def scratch(self):
        return self.write(f".jnprofile-{LANGUAGE}/tmp1234abcd.index", "DIRC" + "0" * 28)

    def routine(self):
        if LANGUAGE == "typescript":
            return self.scratch()
        source = self.write("pkg/orphan.py", "VALUE = 1\n")
        path = Path(py_compile.compile(str(source), doraise=True))
        source.unlink()
        return path

    def test_preview_preserves_then_apply_removes_only_recognized_routine_artifacts(self):
        path = self.routine()
        unknown = self.write(f".jnprofile-{LANGUAGE}/important.txt", "keep\n")
        rows = self.rows()
        self.assertTrue(any(row["path"] == str(path.resolve()) and row["action"] == "remove" for row in rows), rows)
        self.assertTrue(path.exists())
        self.rows("cache", "--apply")
        self.assertFalse(path.exists())
        self.assertTrue(unknown.exists())

    def test_recent_files_and_pending_runs_stay(self):
        path = self.routine()
        self.rows("cache", "--apply", age=False)
        self.assertTrue(path.exists())
        pending = self.write(f".jnprofile-{LANGUAGE}/run.pending", "unfinished\n")
        self.rows("cache", "--apply")
        self.assertTrue(path.exists())
        self.assertTrue(pending.exists())

    def test_tracked_and_unignored_files_stay(self):
        path = self.routine()
        self.git("add", "-f", str(path.relative_to(self.root)))
        self.rows("cache", "--apply")
        self.assertTrue(path.exists())
        self.git("reset", "-q", "--", str(path.relative_to(self.root)))
        self.write(".gitignore", "")
        self.rows("cache", "--apply")
        self.assertTrue(path.exists())

    def test_numeric_ignorecase_preserves_differently_cased_tracked_outputs(self):
        path = self.write("dist/keep.txt", "tracked content")
        self.git("config", "core.ignorecase", "1")
        blob = self.git("hash-object", "-w", str(path)).strip()
        self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},DIST/keep.txt")
        flag = "--package" if LANGUAGE == "python" else "--dist"
        self.rows("build", "--apply", flag)
        self.assertTrue(path.exists())

    def test_root_symlinks_and_external_environment_stay(self):
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel"
        sentinel.write_text("retain\n")
        if LANGUAGE == "python":
            path = self.root / ".venv"
            self.write(".venv/pyvenv.cfg", "home=/some/python\n")
            shutil.rmtree(path)
        else:
            path = self.root / "node_modules"
        path.symlink_to(outside, target_is_directory=True)
        self.rows("deps", "--apply")
        self.assertTrue(path.is_symlink())
        self.assertTrue(sentinel.exists())
        if LANGUAGE == "python":
            self.rows("deps", "--apply", env={**self.env, "UV_PROJECT_ENVIRONMENT": str(outside)})
            self.assertTrue(sentinel.exists())

    def test_unknown_cache_headers_and_warm_caches_stay(self):
        unknown = self.write(f".jnprofile-{LANGUAGE}/tmpabcdefgh.index", "not an index\n")
        if LANGUAGE == "python":
            source = self.write("pkg/current.py", "VALUE=2\n")
            warm = Path(py_compile.compile(str(source), doraise=True))
            invalid = self.write("pkg/__pycache__/unknown.cpython-314.pyc", "not bytecode")
        else:
            warm = self.write("tsconfig.tsbuildinfo", json.dumps({"version": "7.0", "fileNames": ["src/app.ts"]}))
            invalid = self.write(".jnprofile-typescript-abcdefgh.tsconfig.json", '{"custom":"retain"}')
        self.rows("cache", "--apply")
        self.assertTrue(unknown.exists())
        self.assertTrue(warm.exists())
        self.assertTrue(invalid.exists())

    def test_default_cleanup_preserves_dependencies_reports_framework_and_distribution_outputs(self):
        names = [
            ".venv/pyvenv.cfg",
            "node_modules/pkg/index.js",
            "dist/release.txt",
            "build/wheel.txt",
            ".coverage",
            f".jnprofile-{LANGUAGE}/lcov.info",
            ".pytest_cache/v/cache/lastfailed",
            ".next/server.js",
            ".local/npm-cache/artifact",
        ]
        paths = [self.write(name, "retained\n") for name in names]
        self.rows("cache", "--apply")
        self.assertTrue(all(path.exists() for path in paths))

    def test_dependency_reset_is_explicit_and_requires_a_lock(self):
        target = ".venv" if LANGUAGE == "python" else "node_modules"
        marker = "pyvenv.cfg" if LANGUAGE == "python" else "pkg/index.js"
        path = self.write(f"{target}/{marker}", "dependency\n")
        self.rows("deps")
        self.assertTrue(path.exists())
        lock = self.root / ("uv.lock" if LANGUAGE == "python" else "package-lock.json")
        saved = lock.read_text()
        lock.unlink()
        self.rows("deps", "--apply")
        self.assertTrue(path.exists())
        lock.write_text(saved)
        self.rows("deps", "--apply")
        self.assertFalse(path.exists())

    def test_active_dependency_environment_stays(self):
        if LANGUAGE == "python":
            path = self.write(".venv/pyvenv.cfg", "home=/some/python\n")
            env = {**self.env, "VIRTUAL_ENV": str(path.parent)}
        else:
            path = self.write("node_modules/pkg/index.js", "dependency\n")
            env = {**self.env, "npm_lifecycle_event": "build"}
        self.rows("deps", "--apply", env=env)
        self.assertTrue(path.exists())

    def test_malformed_or_unsupported_lock_versions_preserve_dependencies(self):
        target = ".venv/pyvenv.cfg" if LANGUAGE == "python" else "node_modules/pkg/index.js"
        path = self.write(target, "dependency")
        for version in (True, 99):
            if LANGUAGE == "python":
                value = "true" if version is True else str(version)
                self.write(
                    "uv.lock", f'version={value}\n[[package]]\nname="app"\nversion="1.0.0"\nsource={{virtual="."}}\n'
                )
            else:
                self.write("package-lock.json", json.dumps({"lockfileVersion": version, "packages": {}}))
            self.rows("deps", "--apply")
            self.assertTrue(path.exists())

    def test_dependency_reset_unlinks_nested_links_without_touching_their_targets(self):
        target = ".venv" if LANGUAGE == "python" else "node_modules"
        marker = "pyvenv.cfg" if LANGUAGE == "python" else "pkg/index.js"
        self.write(f"{target}/{marker}", "dependency\n")
        outside = Path(self.temp.name) / "linked-source"
        outside.mkdir()
        retained = outside / "source.txt"
        retained.write_text("source\n")
        (self.root / target / "linked-project").symlink_to(outside, target_is_directory=True)
        self.rows("deps", "--apply")
        self.assertFalse((self.root / target).exists())
        self.assertTrue(retained.exists())

    def test_nested_repository_in_explicit_output_stays(self):
        path = self.root / (".venv" if LANGUAGE == "python" else "node_modules")
        self.write(
            str(path.relative_to(self.root) / ("pyvenv.cfg" if LANGUAGE == "python" else "pkg/index.js")), "data"
        )
        subprocess.run(["git", "init", "-q", str(path / "vendor")], env=self.env, check=True, capture_output=True)
        self.rows("deps", "--apply")
        self.assertTrue((path / "vendor/.git").exists())

    def test_invalid_idle_times_fail_before_removal(self):
        path = self.routine()
        for value in ("nan", "inf", "-1"):
            result = self.invoke("cache", "--apply", "--min-age", value, age=False, ok=False)
            self.assertNotEqual(result.returncode, 0)
        self.assertTrue(path.exists())

    def test_parent_link_replacement_at_removal_cannot_touch_external_files(self):
        path = self.routine()
        outside = Path(self.temp.name) / "external"
        outside.mkdir()
        sentinel = outside / path.name
        sentinel.write_text("external contents")
        original = CLEAN.run.__globals__["remove"]

        def replace_parent(root, target):
            parent = target.parent
            parent.rename(parent.with_name(parent.name + "-retained"))
            parent.symlink_to(outside, target_is_directory=True)
            return original(root, target)

        with contextlib.chdir(self.root), mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.dict(CLEAN.run.__globals__, {"remove": replace_parent}):
                with contextlib.redirect_stdout(io.StringIO()):
                    result = CLEAN.main(["cache", "--apply", "--json", "--min-age", "0"])
        self.assertEqual(result, 1)
        self.assertEqual(sentinel.read_text(), "external contents")

    def test_explicit_build_options_keep_reports_and_deliverables_until_selected(self):
        if LANGUAGE == "python":
            source = self.write("pkg/current.py", "VALUE=1\n")
            build = Path(py_compile.compile(str(source), doraise=True))
            report = self.write(".jnprofile-python/coverage.xml", "<coverage/>")
            output = self.write("dist/archive.whl", "wheel")
            flags = ["--coverage", "--package"]
        else:
            build = self.write(".jnprofile-typescript/build/src/app.js", "compiled")
            report = self.write(".jnprofile-typescript/lcov.info", "coverage")
            output = self.write("dist/app.js", "distribution")
            flags = ["--coverage", "--dist"]
        self.rows("build")
        self.assertTrue(build.exists())
        self.rows("build", "--apply")
        self.assertFalse(build.exists())
        self.assertTrue(report.exists())
        self.assertTrue(output.exists())
        self.rows("build", "--apply", *flags)
        self.assertFalse(report.exists())
        self.assertFalse(output.exists())

    def test_language_specific_explicit_cache_selection(self):
        if LANGUAGE == "python":
            path = self.write(".pytest_cache/v/cache/lastfailed", "{}")
            flag = "--tools"
        else:
            path = self.write("tsconfig.tsbuildinfo", json.dumps({"version": "7.0", "fileNames": ["src/app.ts"]}))
            flag = "--incremental"
        self.rows("build", "--apply")
        self.assertTrue(path.exists())
        self.rows("build", "--apply", flag)
        self.assertFalse(path.exists())

    def test_real_installer_enrolls_the_profile_and_root_cleanup_obeys_preview(self):
        packages = Path(os.environ.get("SKILL_PACKAGES_DIR", str(REPO.parent)))
        installer = Path(os.environ.get("JNTERFACES_INSTALLER", str(packages / "jnterfaces/scripts/install_stack.py")))
        if not installer.is_file():
            self.fail("cleanup integration requires the jnterfaces installer")
        command = [
            "uv",
            "run",
            "--quiet",
            "--script",
            str(installer),
            "--target",
            str(self.root),
            "--profile",
            LANGUAGE,
            "--defaults",
            "--without",
            "tasker,prose,lint,test,typecheck,docstring,api",
            "--clone",
            f"jnterfaces={installer.parents[1]}",
            "--clone",
            f"jnprofile-{LANGUAGE}={REPO}",
        ]
        result = subprocess.run(command, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue((self.root / f".agents/just/{LANGUAGE}/clean.py").is_file())
        self.assertTrue((self.root / f".agents/just/{LANGUAGE}/cleanup_support.py").is_file())
        path = self.routine()
        old = time.time() - 3 * 3600
        os.utime(path, (old, old))
        for flags in ([], ["--apply"]):
            result = subprocess.run(
                ["just", "clean", "--json", *flags], cwd=self.root, env=self.env, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            rows = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertTrue(any(row["part"] == "clean-cache" and row["action"] == "remove" for row in rows), rows)
            self.assertEqual(path.exists(), not flags)
        self.assertFalse((self.root / f".agents/just/{LANGUAGE}/__pycache__").exists())
        report = self.write(
            ".jnprofile-python/coverage.xml" if LANGUAGE == "python" else ".jnprofile-typescript/lcov.info",
            "report",
        )
        result = subprocess.run(
            ["just", f"{LANGUAGE}::clean-build", "--coverage", "--apply", "--json", "--min-age", "0"],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertFalse(report.exists())


if __name__ == "__main__":
    unittest.main()
