"""The API reports the version installed from the backend package manifest."""

import tomllib
from importlib.metadata import version
from pathlib import Path

from app.main import app


def test_api_version_matches_installed_package_and_manifest() -> None:
    manifest = Path(__file__).resolve().parents[1] / "pyproject.toml"
    project = tomllib.loads(manifest.read_text())["project"]
    assert app.version == version(project["name"]) == project["version"]
