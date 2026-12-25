#!/usr/bin/env python3
"""Verify the application versions in package manifests and lockfiles."""

import json
import re
import sys
import tomllib
from pathlib import Path


def check_versions(root: Path) -> str:
    backend = tomllib.loads((root / "backend/pyproject.toml").read_text())["project"]
    lock = tomllib.loads((root / "backend/uv.lock").read_text())
    frontend = json.loads((root / "frontend/package.json").read_text())
    npm_lock = json.loads((root / "frontend/package-lock.json").read_text())
    packages = [item for item in lock["package"] if item["name"] == backend["name"]]
    if len(packages) != 1:
        raise ValueError("Expected one backend package in uv.lock")
    versions = {
        "backend": backend["version"],
        "backend lock": packages[0]["version"],
        "frontend": frontend["version"],
        "frontend lock": npm_lock["version"],
        "frontend root lock": npm_lock["packages"][""]["version"],
    }
    version = backend["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or len(set(versions.values())) != 1:
        raise ValueError(f"Application version mismatch: {versions}")
    return version


if __name__ == "__main__":
    try:
        print(f"Project version: {check_versions(Path(__file__).resolve().parents[1])}")
    except (OSError, KeyError, ValueError) as exc:
        print(f"Version check failed: {exc}", file=sys.stderr)
        sys.exit(1)
