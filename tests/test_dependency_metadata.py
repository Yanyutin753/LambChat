"""Checks that dependency metadata is portable across build environments."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_package_manifests_reference_existing_root_license_file() -> None:
    root_license = (PROJECT_ROOT / "LICENSE").resolve()
    assert root_license.is_file()

    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    license_files = pyproject["project"].get("license-files", [])
    assert license_files, "pyproject.toml must declare license-files"
    for entry in license_files:
        assert (PROJECT_ROOT / entry).resolve() == root_license

    tauri_dir = PROJECT_ROOT / "frontend" / "src-tauri"
    cargo = tomllib.loads((tauri_dir / "Cargo.toml").read_text())
    cargo_license_file = cargo["package"].get("license-file")
    assert cargo_license_file, "frontend/src-tauri/Cargo.toml must declare package.license-file"
    assert (tauri_dir / cargo_license_file).resolve() == root_license

    frontend_dir = PROJECT_ROOT / "frontend"
    package_json = json.loads((frontend_dir / "package.json").read_text())
    npm_license = package_json.get("license", "")
    assert npm_license.startswith("SEE LICENSE IN ")
    npm_license_rel = npm_license.removeprefix("SEE LICENSE IN ").strip()
    assert (frontend_dir / npm_license_rel).resolve() == root_license


LICENSE_SPDX_ID = "LicenseRef-MITNC-1.1"


def test_license_identifiers_agree_across_project_metadata() -> None:
    """LICENSE, pyproject and CITATION must name the same MITNC revision."""
    license_lines = (PROJECT_ROOT / "LICENSE").read_text(encoding="utf-8").splitlines()
    license_name = LICENSE_SPDX_ID.removeprefix("LicenseRef-")
    assert license_lines[:2] == [
        f"MIT + No Capture License ({license_name})",
        f"SPDX-License-Identifier: {LICENSE_SPDX_ID}",
    ]

    pyproject_text = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    pyproject = tomllib.loads(pyproject_text)
    assert pyproject["project"]["license"] == LICENSE_SPDX_ID

    citation_lines = (PROJECT_ROOT / "CITATION.cff").read_text(encoding="utf-8").splitlines()
    assert f"license: {LICENSE_SPDX_ID}" in citation_lines


def test_project_dependencies_do_not_reference_local_paths() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    local_dependencies = []
    for dependency in pyproject["project"]["dependencies"]:
        if " @ " not in dependency:
            continue

        _name, reference = dependency.split(" @ ", 1)
        parsed = urlparse(reference)
        if parsed.scheme == "file":
            local_dependencies.append(dependency)

    assert local_dependencies == []


def test_deepagents_targets_supported_v0_7_line() -> None:
    """Deepagents stays on the explicitly migrated v0.7 release line."""
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    dependencies = pyproject["project"]["dependencies"]
    deepagents = next(item for item in dependencies if item.startswith("deepagents"))

    assert deepagents == "deepagents>=0.7.44,<0.8"


def test_cubesandbox_targets_latest_supported_sdk() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())

    dependencies = pyproject["project"]["dependencies"]
    cubesandbox = next(item for item in dependencies if item.startswith("cubesandbox"))

    assert cubesandbox == "cubesandbox>=0.9.0"
