"""Regression tests for the project version and release guards."""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("project_versions", ROOT / "scripts/check-project-versions.py")
assert SPEC is not None and SPEC.loader is not None
versions = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(versions)


class ProjectVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "backend").mkdir()
        (self.root / "frontend").mkdir()
        (self.root / "scripts").mkdir()
        self.write_versions()

    def write_versions(self, changed: str = "") -> None:
        def version(field: str) -> str:
            return "0.8.1" if field == changed else "0.8.0"

        (self.root / "backend/pyproject.toml").write_text(
            f'[project]\nname = "calograph-backend"\nversion = "{version("backend")}"\n'
        )
        (self.root / "backend/uv.lock").write_text(
            f'[[package]]\nname = "calograph-backend"\nversion = "{version("backend lock")}"\n'
        )
        (self.root / "frontend/package.json").write_text(json.dumps({"version": version("frontend")}))
        (self.root / "frontend/package-lock.json").write_text(json.dumps({
            "version": version("frontend lock"),
            "packages": {"": {"version": version("frontend root lock")}},
        }))

    def test_all_versions_match(self) -> None:
        self.assertEqual(versions.check_versions(self.root), "0.8.0")

    def test_each_manifest_and_lock_mismatch_is_rejected(self) -> None:
        for field in ("backend", "backend lock", "frontend", "frontend lock", "frontend root lock"):
            with self.subTest(field=field):
                self.write_versions(field)
                with self.assertRaises(ValueError):
                    versions.check_versions(self.root)

    def test_release_input_mismatch_fails_before_remote_checks(self) -> None:
        shutil.copy(ROOT / "scripts/check-project-versions.py", self.root / "scripts")
        tools = self.root / "bin"
        tools.mkdir()
        git = tools / "git"
        git.write_text(
            '#!/bin/sh\ncase "$1" in\n'
            'cat-file) exit 0 ;;\nrev-parse) printf "%s\\n" "$TEST_SHA" ;;\n'
            'show) case "$2" in\n'
            '*backend/pyproject.toml) cat backend/pyproject.toml ;;\n'
            '*frontend/package.json) cat frontend/package.json ;;\n'
            '*) exit 1 ;; esac ;;\n*) exit 1 ;; esac\n'
        )
        git.chmod(0o755)
        gh = tools / "gh"
        gh.write_text('#!/bin/sh\ntouch "$GH_CALLED"\nexit 1\n')
        gh.chmod(0o755)
        marker = self.root / "gh-called"
        sha = "a" * 40
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/release/validate-release.sh"), "v0.7.0", sha],
            cwd=self.root, env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}",
                                "GITHUB_REPOSITORY": "example/CaloGraph", "TEST_SHA": sha,
                                "GH_CALLED": str(marker)},
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Versionsabweichung", result.stderr)
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
