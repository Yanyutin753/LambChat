"""`pdf_tools setup`: segmented, resumable `pip --target` bootstrap.

These tests run pip for real (network). Nothing is skipped: the bootstrap
path itself is what is under test. `LAMBCHAT_PDF_TEST_PYLIBS` may point at a
pre-provisioned target dir to avoid re-downloading; the tests still execute
against that directory for real.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path("src/infra/onboarding/skills/lambchat-pdf/scripts")
sys.path.insert(0, str(SCRIPTS.resolve()))  # in-process unit of the budget rule
CORE_WHEELS = {"pypdf", "pypdfium2"}


def _pip_python() -> str:
    """An interpreter that HAS pip. uv-created venvs ship without pip, so the
    project venv (`sys.executable`) cannot run `setup`; its base interpreter
    can, and so can `LAMBCHAT_PDF_TEST_PYTHON` when a deployment pins one.
    (In the sandbox this is the daemon's PBS Python, which has pip.)"""
    override = os.environ.get("LAMBCHAT_PDF_TEST_PYTHON")
    candidates = [override] if override else []
    candidates += [
        sys.executable,
        getattr(sys, "_base_executable", None),
        shutil.which("python3"),
        shutil.which("python"),
    ]
    for exe in candidates:
        if not exe or not Path(exe).is_file():
            continue
        proc = subprocess.run([exe, "-m", "pip", "--version"], capture_output=True, text=True)
        if proc.returncode == 0:
            return exe
    pytest.fail(
        "no interpreter with pip found; set LAMBCHAT_PDF_TEST_PYTHON to a python that has pip "
        "(uv venvs have none; the daemon ships PBS Python which does)"
    )


PIP_PYTHON = _pip_python()


def run_cli(
    *args: str, env_extra: dict[str, str] | None = None, python_flags: list[str] | None = None
):
    env = {**os.environ, "PYTHONPATH": str(SCRIPTS), "PYTHONIOENCODING": "utf-8"}
    env.pop("LAMBCHAT_SHARED", None)  # tests must not leak the developer's daemon dir
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [PIP_PYTHON, *(python_flags or []), "-m", "pdf_tools", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    report = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc, report


@pytest.fixture(scope="session")
def core_target(tmp_path_factory) -> Path:
    """A real `setup --tiers core` into a scratch dir, shared by the session."""
    pre = os.environ.get("LAMBCHAT_PDF_TEST_PYLIBS")
    target = Path(pre) if pre else tmp_path_factory.mktemp("pylibs")
    if not pre:
        proc, report = run_cli("setup", "--target", str(target), "--tiers", "core")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert report["details"]["complete"] is True, report
    return target


def test_setup_core_installs_exactly_the_core_wheels(core_target: Path):
    names = {
        p.name
        for p in core_target.iterdir()
        if p.is_dir() and not p.name.endswith((".dist-info", "__pycache__"))
    }
    assert {"pypdf", "pypdfium2", "pypdfium2_raw"} <= names
    assert "pikepdf" not in names and "reportlab" not in names and "pymupdf" not in names


def test_setup_is_idempotent_and_reports_skipped(core_target: Path):
    proc, report = run_cli("setup", "--target", str(core_target), "--tiers", "core")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["complete"] is True
    assert report["details"]["installed"] == []
    assert {s["name"] for s in report["details"]["skipped"]} == CORE_WHEELS
    assert report["details"]["tiers"]["core"]["ok"] is True
    assert report["details"]["tiers"]["pymupdf"]["ok"] in (False, True)  # whatever the dir has


def test_setup_yields_when_the_time_budget_is_spent(tmp_path: Path):
    # A budget of 0 must install nothing, report what remains, and exit 0 so
    # the model simply runs `setup` again (report §5.3: "已装 N/M，请再次运行").
    target = tmp_path / "pylibs"
    proc, report = run_cli("setup", "--target", str(target), "--tiers", "core", "--budget", "0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["status"] == "success"
    assert report["details"]["complete"] is False
    assert report["details"]["installed"] == []
    assert {r["name"] for r in report["details"]["remaining"]} == CORE_WHEELS
    assert "setup" in report["details"]["next"]
    assert not target.exists() or not any(target.iterdir())


def test_default_budget_fits_the_platform_the_command_runs_under(tmp_path: Path):
    """The yield budget exists only because the local daemon kills a command at
    120 s. Cloud sandboxes (Cube/E2B wire) allow a command 15 minutes, so there
    the default should not split a full install (~134 MB) across 3 model turns.
    `--budget` always wins; `PDF_TOOLS_BUDGET_S` is the operator override."""
    from pdf_tools import setup as setup_mod

    # Windows local daemon (cmd.exe contract: the 120 s exec limit) -> 90 s.
    assert setup_mod.default_budget_s(os_name="nt", shared="C:/x/.shared") == 90.0
    # POSIX host with the cloud shared-dir contract -> one turn for everything.
    assert setup_mod.default_budget_s(os_name="posix", shared="/home/user/shared") == 780.0
    # No contract variable at all (a developer terminal) -> conservative.
    assert setup_mod.default_budget_s(os_name="posix", shared=None) == 90.0
    # Operator override, on any host.
    assert setup_mod.default_budget_s(os_name="nt", shared="C:/x/.shared", override="123") == 123.0
    assert setup_mod.default_budget_s(os_name="posix", shared="/s", override="bad") == 780.0


def test_setup_reports_the_budget_it_used(tmp_path: Path):
    target = tmp_path / "pylibs"
    proc, report = run_cli("setup", "--target", str(target), "--tiers", "core", "--budget", "0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # The model (and the reader of the report) can tell a budget-yield from a failure.
    assert report["details"]["budget_s"] == 0.0
    assert "budget" in report["details"]["next"] and "setup" in report["details"]["next"]


def test_budget_precedence_flag_beats_env_beats_platform_default(tmp_path: Path):
    # End to end through the CLI: what the report says is what actually bounded the run.
    target = tmp_path / "pylibs"
    _, r_env = run_cli(
        "setup",
        "--target",
        str(target),
        "--tiers",
        "core",
        "--budget",
        "0",
        env_extra={"PDF_TOOLS_BUDGET_S": "321"},
    )
    assert r_env["details"]["budget_s"] == 0.0  # --budget wins

    target2 = tmp_path / "pylibs2"
    _, r_env_only = run_cli(
        "setup",
        "--target",
        str(target2),
        "--tiers",
        "core",
        env_extra={"PDF_TOOLS_BUDGET_S": "0", "LAMBCHAT_SHARED": str(tmp_path / "shared")},
    )
    assert r_env_only["details"]["budget_s"] == 0.0  # env override applied, nothing installed
    assert r_env_only["details"]["complete"] is False

    target3 = tmp_path / "pylibs3"
    _, r_bad = run_cli(
        "setup",
        "--target",
        str(target3),
        "--tiers",
        "core",
        env_extra={"PDF_TOOLS_BUDGET_S": "not-a-number"},
    )
    # An unparsable override must not crash setup: it falls back to the platform default.
    assert r_bad["details"]["budget_s"] in (90.0, 780.0)


def test_setup_resumes_and_completes(tmp_path: Path):
    target = tmp_path / "pylibs"
    run_cli("setup", "--target", str(target), "--tiers", "core", "--budget", "0")
    proc, report = run_cli("setup", "--target", str(target), "--tiers", "core")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["complete"] is True
    assert {s["name"] for s in report["details"]["installed"]} == CORE_WHEELS
    assert report["details"]["remaining"] == []


def test_setup_without_target_or_shared_dir_is_a_usage_error():
    proc, report = run_cli("setup", "--tiers", "core")
    assert proc.returncode == 2
    assert report["error"]["code"] == "UsageError"


def test_setup_default_target_follows_lambchat_shared(tmp_path: Path):
    shared = tmp_path / "shared"
    proc, report = run_cli(
        "setup", "--tiers", "core", "--budget", "0", env_extra={"LAMBCHAT_SHARED": str(shared)}
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["target"] == str(shared / "pylibs")


def test_setup_rejects_unknown_tier():
    proc, report = run_cli("setup", "--target", "x", "--tiers", "frobnicate")
    assert proc.returncode == 2
    assert report["error"]["code"] == "SpecInvalid"


# ---------------------------------------------------- bootstrap really works


def test_cli_runs_from_the_target_alone_with_site_packages_disabled(
    core_target: Path, tmp_path: Path
):
    """`python -S` hides the venv's site-packages: pypdf can only come from the
    bootstrap target. This is the exact situation inside a fresh sandbox."""
    from reportlab.pdfgen import canvas

    src = tmp_path / "a.pdf"
    c = canvas.Canvas(str(src), pagesize=(300, 300))
    c.drawString(50, 250, "bootstrapped")
    c.save()
    proc, report = run_cli(
        "info",
        "--spec",
        str(_spec(tmp_path, {"input": str(src)})),
        env_extra={"PDF_TOOLS_PYLIBS": str(core_target)},
        python_flags=["-S"],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["pages"] == 1
    assert report["details"]["has_text_layer"] is True


def test_missing_tier_is_an_explainable_error_not_a_traceback(tmp_path: Path):
    from reportlab.pdfgen import canvas

    src = tmp_path / "a.pdf"
    c = canvas.Canvas(str(src), pagesize=(300, 300))
    c.drawString(50, 250, "x")
    c.save()
    # `-S` + an empty target: core tier absent -> L0Unavailable naming the fix.
    empty = tmp_path / "nothing"
    empty.mkdir()
    proc, report = run_cli(
        "info",
        "--spec",
        str(_spec(tmp_path, {"input": str(src)})),
        env_extra={"PDF_TOOLS_PYLIBS": str(empty)},
        python_flags=["-S"],
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "L0Unavailable"
    # The hint must be runnable as-is from any cwd (no cd / PYTHONPATH): the
    # absolute path of the entry script the model is already using.
    hint = report["error"]["message"].split("run: ", 1)[1]
    quoted = hint.split('"')[1]
    assert hint.startswith('python3 "') and hint.endswith('" setup --tiers core')
    assert Path(quoted).is_absolute() and Path(quoted).is_file()


def _spec(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p
