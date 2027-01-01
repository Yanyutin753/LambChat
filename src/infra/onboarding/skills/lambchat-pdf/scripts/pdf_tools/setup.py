"""`setup`: dependency probe + segmented bootstrap into a --target directory.

Why segmented (research report §5.1 / §5.3): a monolithic first install ran
188-325 s cold, past the local daemon's fixed 120 s exec timeout, and pip
does not cache partial downloads. So every wheel is its own `pip install
--no-deps` segment; segments already present at the exact pinned version are
skipped; and a run yields cleanly once its time budget is spent, telling the
model to run `setup` again. Measured on 2027-01-01: longest single segment
33.6 s cold (PyMuPDF), 5.7 s warm, all under the limit.

Nothing here hard-codes a package index: pip's own config / PIP_INDEX_URL
decides. `--no-deps` means every transitive dependency is listed explicitly
in LOCK, so the resolver can never pull in an unlisted package and the list
can later gain per-wheel hashes.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from importlib import metadata
from pathlib import Path
from typing import Any

from pdf_tools.common import PdfToolsError, Report, SpecInvalidError, UsageError, pylibs_dir

# tier -> ordered wheels. Install order within a tier matters for --no-deps
# (dependencies first). PyMuPDF is pinned to the 1.26.x line: 1.26.7 is the
# last zero-dependency release of that line (2.x bundles 63 MB + 8 deps).
LOCK: list[tuple[str, str, str]] = [
    ("core", "pypdf", "7.4.2"),
    ("core", "pypdfium2", "5.16.1"),
    ("pikepdf", "packaging", "26.4"),
    ("pikepdf", "lxml", "6.2.1"),
    ("pikepdf", "pillow", "13.0.0"),
    ("pikepdf", "pikepdf", "10.21.0"),
    ("reportlab", "charset-normalizer", "3.5.3"),
    ("reportlab", "reportlab", "5.2.0"),
    ("fonttools", "fonttools", "4.69.1"),
    ("pymupdf", "PyMuPDF", "1.26.7"),
]
TIER_ORDER = ["core", "pikepdf", "reportlab", "fonttools", "pymupdf"]
DEFAULT_BUDGET_S = 90.0  # local daemon: exec timeout is 120 s; leave room for the report
CLOUD_BUDGET_S = 780.0  # Cube/E2B wire: one command may run 15 min; do not split a full install


def default_budget_s(
    os_name: str | None = None, shared: str | None = None, override: str | None = None
) -> float:
    """Seconds one `setup` invocation may spend before yielding.

    The budget exists only because the local daemon kills a command at 120 s.
    Cloud sandboxes (Cube/E2B wire, POSIX, `LAMBCHAT_SHARED` exported by the
    host) allow a command 15 minutes, so there a full install (~134 MB) should
    finish in one model turn instead of three. `PDF_TOOLS_BUDGET_S` is the
    operator override for hosts whose limits differ; `--budget` beats both.
    """
    if override is not None:
        try:
            return float(override)
        except ValueError:
            pass
    if (os_name or os.name) != "nt" and shared:
        return CLOUD_BUDGET_S
    return DEFAULT_BUDGET_S


def parse_tiers(expr: str | None) -> list[str]:
    if not expr:
        return list(TIER_ORDER)
    wanted = [t.strip() for t in expr.split(",") if t.strip()]
    unknown = [t for t in wanted if t not in TIER_ORDER]
    if unknown:
        raise SpecInvalidError(f"unknown tier(s) {unknown}; choose from {TIER_ORDER}")
    return [t for t in TIER_ORDER if t in wanted]


def installed_version(target: Path, name: str) -> str | None:
    """Version of `name` inside the target dir only — never the interpreter's own."""
    if not target.is_dir():
        return None
    for dist in metadata.distributions(path=[str(target)]):
        if (dist.metadata["Name"] or "").lower() == name.lower():
            return dist.version
    return None


def _pip_available() -> bool:
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "--version"], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def run(args, report: Report) -> int:
    target = Path(args.target) if args.target else pylibs_dir()
    if target is None:
        raise UsageError(
            "--target DIR is required when LAMBCHAT_SHARED / PDF_TOOLS_PYLIBS is unset"
        )
    tiers = parse_tiers(args.tiers)
    shared = os.environ.get("LAMBCHAT_SHARED")
    budget = (
        args.budget
        if args.budget is not None
        else default_budget_s(shared=shared, override=os.environ.get("PDF_TOOLS_BUDGET_S"))
    )
    target.mkdir(parents=True, exist_ok=True)

    if not _pip_available():
        raise PdfToolsError(
            "PipUnavailable",
            "this Python has no pip; try `python -m ensurepip` or use a wheelhouse",
        )

    started = time.perf_counter()
    installed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    remaining: list[dict[str, Any]] = []
    for tier, name, version in LOCK:
        if tier not in tiers:
            continue
        entry = {"tier": tier, "name": name, "version": version}
        have = installed_version(target, name)
        if have == version:
            skipped.append(entry)
            continue
        if time.perf_counter() - started > budget:
            remaining.append(entry)
            continue
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--quiet",
                "--no-deps",
                "--target",
                str(target),
                "--only-binary=:all:",
                "--no-warn-script-location",
                "--disable-pip-version-check",
                f"{name}=={version}",
            ],
            capture_output=True,
            text=True,
        )
        took = round(time.perf_counter() - t0, 1)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).strip().splitlines()[-2:]
            remaining.append(entry)
            report.warn(
                "SETUP_SEGMENT_FAILED", f"{name}=={version} failed in {took}s: {' | '.join(tail)}"
            )
            continue
        installed.append({**entry, "seconds": took, "had": have})

    report.details = {
        "target": str(target),
        "tiers": tier_status(target),
        "installed": installed,
        "skipped": skipped,
        "remaining": remaining,
        "complete": not remaining,
        "elapsed_s": round(time.perf_counter() - started, 1),
        "budget_s": budget,
    }
    if remaining:
        report.details["next"] = (
            f"{len(remaining)} wheel(s) left after the {budget:.0f}s budget; run `setup` again "
            f"(installed {len(installed)}, skipped {len(skipped)} so far)"
        )
    else:
        report.details["next"] = "all requested tiers ready"
    return 0


def tier_status(target: Path) -> dict[str, dict[str, Any]]:
    """What is usable right now, across ALL tiers — the model routes on this."""
    out: dict[str, dict[str, Any]] = {}
    for tier in TIER_ORDER:
        missing = [n for t, n, v in LOCK if t == tier and installed_version(target, n) != v]
        out[tier] = {"ok": not missing, "missing": missing}
    return out
