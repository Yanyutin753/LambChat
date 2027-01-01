"""L1 (PyMuPDF) subcommands of pdf_tools: replace-text and redact.

PyMuPDF is AGPL and deliberately not in uv.lock. These tests obtain it the
only way the product does: by running the real `pdf_tools setup --tiers
core,pymupdf` into a scratch --target dir, then running the CLI with
`python -S` (site-packages disabled) so PyMuPDF can ONLY come from that dir.
`LAMBCHAT_PDF_TEST_PYLIBS` may point at a pre-provisioned dir to skip the
download; the tests still run for real against it.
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
OLD, NEW = "2024-03-15", "2025-06-30"


def _pip_python() -> str:
    override = os.environ.get("LAMBCHAT_PDF_TEST_PYTHON")
    for exe in [
        override,
        sys.executable,
        getattr(sys, "_base_executable", None),
        shutil.which("python3"),
        shutil.which("python"),
    ]:
        if not exe or not Path(exe).is_file():
            continue
        if subprocess.run([exe, "-m", "pip", "--version"], capture_output=True).returncode == 0:
            return exe
    pytest.fail("no interpreter with pip; set LAMBCHAT_PDF_TEST_PYTHON")


PIP_PYTHON = _pip_python()


def run_cli(
    target: Path | None,
    *args: str,
    env_extra: dict[str, str] | None = None,
    for_setup: bool = False,
):
    """Runs the CLI with site-packages disabled (`-S`) so every PDF library can
    only come from `target`. `setup` itself needs pip, so it runs with the
    pip-bearing interpreter and without `-S`."""
    env = {**os.environ, "PYTHONPATH": str(SCRIPTS), "PYTHONIOENCODING": "utf-8"}
    env.pop("LAMBCHAT_SHARED", None)
    if target is not None:
        env["PDF_TOOLS_PYLIBS"] = str(target)
    if env_extra:
        env.update(env_extra)
    exe, flags = (PIP_PYTHON, []) if for_setup else (sys.executable, ["-S"])
    proc = subprocess.run(
        [exe, *flags, "-m", "pdf_tools", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
    )
    report = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc, report


def spec(tmp_path: Path, **data) -> str:
    p = tmp_path / f"spec-{abs(hash(json.dumps(data, sort_keys=True)))}.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return str(p)


@pytest.fixture(scope="session")
def l1_target(tmp_path_factory) -> Path:
    pre = os.environ.get("LAMBCHAT_PDF_TEST_PYLIBS")
    target = Path(pre) if pre else tmp_path_factory.mktemp("pylibs-l1")

    def has(name: str) -> bool:
        return target.is_dir() and any(
            d.name.lower().startswith(name) for d in target.glob("*.dist-info")
        )

    if not (has("pymupdf") and has("pypdf")):
        proc, report = run_cli(
            None, "setup", "--target", str(target), "--tiers", "core,pymupdf", for_setup=True
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert report["details"]["complete"] is True, report
    return target


@pytest.fixture(scope="session")
def core_only_target(l1_target: Path, tmp_path_factory) -> Path:
    """core tier without PyMuPDF — the 'L1 unavailable' situation."""
    target = tmp_path_factory.mktemp("pylibs-core")
    proc, report = run_cli(
        None, "setup", "--target", str(target), "--tiers", "core", for_setup=True
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return target


def dated_pdf(path: Path, *, pages: int = 2, metadata: dict | None = None) -> Path:
    """Helvetica-only text so the fixture is identical on every platform."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(500, 400))
    for name, key in (("title", "setTitle"), ("author", "setAuthor")):
        if metadata and name in metadata:
            getattr(c, key)(metadata[name])
    c.setFont("Helvetica", 12)
    for p in range(pages):
        c.drawString(60, 340, f"Service agreement - page {p + 1}")
        c.drawString(60, 300, f"Signed on {OLD} in Shanghai")
        c.drawString(60, 260, "Contract no: HT-20240315-001")  # must NOT change
        c.drawString(60, 220, f"Valid until {OLD} inclusive")
        c.showPage()
    c.save()
    return path


def text_of(target: Path, path: Path) -> str:
    """Extract via the same PyMuPDF the CLI used (subprocess, -S)."""
    code = "import sys; sys.path.insert(0, sys.argv[1]); import pymupdf; d=pymupdf.open(sys.argv[2]); print('\\n'.join(p.get_text() for p in d))"
    proc = subprocess.run(
        [sys.executable, "-S", "-c", code, str(target), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def hits(target: Path, path: Path, needle: str) -> list:
    code = (
        "import sys, json; sys.path.insert(0, sys.argv[1]); import pymupdf; d=pymupdf.open(sys.argv[2]);"
        "print(json.dumps([[list(r) for r in p.search_for(sys.argv[3])] for p in d]))"
    )
    proc = subprocess.run(
        [sys.executable, "-S", "-c", code, str(target), str(path), needle],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    return [r for page in json.loads(proc.stdout) for r in page]


# ------------------------------------------------------------- replace-text


def test_replace_text_swaps_every_hit_and_leaves_everything_else(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf")
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace=NEW),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["status"] == "success", report
    assert report["details"]["replacements"] == 4
    text = text_of(l1_target, out)
    assert OLD not in text and text.count(NEW) == 4
    assert (
        text.count("Contract no: HT-20240315-001") == 2
    )  # the digits inside another string are untouched
    assert text.count("Service agreement - page") == 2


def test_ascii_replacement_never_warns_about_fullwidth_digits_even_without_any_cjk_font(
    l1_target, tmp_path
):
    """Regression (CI, Linux runner with no CJK font installed): an all-ASCII
    replacement such as a date is drawn with the built-in Helvetica, so the
    FONT_FALLBACK_FULLWIDTH warning must not fire. It used to: the platform
    font was loaded (and warned) before the per-hit font was resolved."""
    src = dated_pdf(tmp_path / "doc.pdf")
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace=NEW),
        env_extra={"PDF_TOOLS_NO_CJK_FONT": "1"},  # simulate a machine without CJK fonts
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["status"] == "success", report
    assert report["warnings"] == [], report["warnings"]
    assert report["details"]["replacements"] == 4
    assert {c["font_source"] for c in report["details"]["changes"]} == {"builtin-helv"}


def test_cjk_replacement_still_warns_when_no_cjk_font_exists(l1_target, tmp_path):
    """The warning is real when it applies: non-ASCII text with no font to draw
    it falls back to MuPDF's china-s (full-width digits) and must say so."""
    src = dated_pdf(tmp_path / "doc.pdf")
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace="2025年6月30日"),
        env_extra={"PDF_TOOLS_NO_CJK_FONT": "1"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["status"] == "success_with_warnings", report
    assert "FONT_FALLBACK_FULLWIDTH" in [w["code"] for w in report["warnings"]], report
    assert {c["font_source"] for c in report["details"]["changes"]} == {"builtin"}


def test_replace_text_each_hit_has_a_detail_with_a_crop_image(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace=NEW),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    details = report["details"]["changes"]
    assert len(details) == 2
    for d in details:
        assert d["page"] == 1 and len(d["bbox"]) == 4
        assert d["find"] == OLD and d["replace"] == NEW
        assert d["font"] and "width_ratio" in d
        assert Path(d["crop_image"]).is_file()


def test_replace_text_fits_new_text_into_the_old_width(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "out.pdf"
    before = hits(l1_target, src, OLD)
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace=NEW),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    after = hits(l1_target, out, NEW)
    assert len(before) == len(after) == 2
    for b, a in zip(before, after, strict=True):
        assert a[2] <= b[2] + 0.5  # right edge never runs past the original text
        assert abs(a[0] - b[0]) < 0.5  # same left edge


def test_replace_text_never_touches_metadata(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1, metadata={"title": "Kept title"})
    out = tmp_path / "out.pdf"
    before = _metadata(l1_target, src)
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace=NEW),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _metadata(l1_target, out) == before


def _metadata(target: Path, path: Path) -> dict:
    code = "import sys, json; sys.path.insert(0, sys.argv[1]); import pymupdf; d=pymupdf.open(sys.argv[2]); print(json.dumps(d.metadata))"
    proc = subprocess.run(
        [sys.executable, "-S", "-c", code, str(target), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_replace_text_accepts_several_pairs_in_one_call(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(
            tmp_path,
            input=str(src),
            output=str(out),
            replacements=[
                {"find": OLD, "replace": NEW},
                {"find": "Shanghai", "replace": "Beijing"},
            ],
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["replacements"] == 3
    text = text_of(l1_target, out)
    assert "Beijing" in text and "Shanghai" not in text and NEW in text


def test_replace_text_not_found_is_a_clean_error(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find="1999-99-99", replace="x"),
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "TEXT_NOT_FOUND"
    assert not out.exists()


def test_replace_text_dry_run_lists_hits_and_writes_nothing(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace=NEW),
        "--dry-run",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not out.exists()
    assert report["details"]["dry_run"] is True
    assert report["details"]["replacements"] == 2


def test_replace_text_refuses_to_overwrite_its_input(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    proc, report = run_cli(
        l1_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(src), find=OLD, replace=NEW),
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "OverwriteRefused"
    assert OLD in text_of(l1_target, src)


def _signed_pdf(path: Path) -> Path:
    """Empty /Sig signature field (no cryptographic value) — the detection case."""
    import pikepdf

    src = dated_pdf(path.with_name("plain.pdf"), pages=1)
    with pikepdf.open(src) as pdf:
        root = pdf.Root
        acro = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name("/Sig"), SigFlags=3, Fields=[])
        )
        sig = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name("/Annot"),
                Subtype=pikepdf.Name("/Widget"),
                FT=pikepdf.Name("/Sig"),
                T=pikepdf.String("Signature1"),
                Rect=[0, 0, 0, 0],
                P=pdf.pages[0].obj,
            )
        )
        acro.Fields.append(sig)
        root.AcroForm = acro
        pdf.pages[0].obj.Annots = pdf.make_indirect([sig])
        pdf.save(path)
    return path


def test_replace_text_gates_on_restricted_files(l1_target, tmp_path):
    from test_pdf_tools_cli import encrypted_pdf

    restricted = encrypted_pdf(
        tmp_path / "restricted.pdf", user_password="", owner_password="owner"
    )
    out = tmp_path / "r.pdf"
    s = spec(tmp_path, input=str(restricted), output=str(out), find="Secret", replace="Open")
    proc, report = run_cli(l1_target, "replace-text", "--spec", s)
    assert proc.returncode == 1 and report["error"]["code"] == "RESTRICTED_DOCUMENT"
    proc, report = run_cli(l1_target, "replace-text", "--spec", s, "--allow-restricted")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any(w["code"] == "PERMISSIONS_DROPPED" for w in report["warnings"])


def test_replace_text_gates_on_signed_files(l1_target, tmp_path):
    signed = _signed_pdf(tmp_path / "signed.pdf")
    out = tmp_path / "s.pdf"
    s = spec(tmp_path, input=str(signed), output=str(out), find=OLD, replace=NEW)
    proc, report = run_cli(l1_target, "replace-text", "--spec", s)
    assert proc.returncode == 1 and report["error"]["code"] == "SIGNED_DOCUMENT"
    assert not out.exists()
    proc, report = run_cli(l1_target, "replace-text", "--spec", s, "--allow-signed")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any(w["code"] == "SIGNATURE_INVALIDATED" for w in report["warnings"])


def test_replace_text_without_pymupdf_is_l1_unavailable_never_a_black_box(
    core_only_target, tmp_path
):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "out.pdf"
    proc, report = run_cli(
        core_only_target,
        "replace-text",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD, replace=NEW),
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "L1Unavailable"
    assert "setup --tiers pymupdf" in report["error"]["message"]
    assert not out.exists()


# -------------------------------------------------------------------- redact


def test_redact_requires_a_confirmation_token_from_a_dry_run(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "redacted.pdf"
    s = spec(tmp_path, input=str(src), output=str(out), find=OLD)
    proc, report = run_cli(l1_target, "redact", "--spec", s)
    assert proc.returncode == 1
    assert report["error"]["code"] == "ConfirmationRequired"
    assert not out.exists()


def test_redact_dry_run_lists_hits_then_confirm_truly_deletes(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "redacted.pdf"
    s = spec(tmp_path, input=str(src), output=str(out), find=OLD)
    proc, dry = run_cli(l1_target, "redact", "--spec", s, "--dry-run")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert dry["details"]["dry_run"] is True
    assert dry["details"]["hits"] == 2
    token = dry["details"]["confirmation"]
    assert isinstance(token, str) and len(token) >= 8
    assert not out.exists()

    proc, done = run_cli(l1_target, "redact", "--spec", s, "--confirm", token)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out.exists()
    # Truly gone: not searchable, not extractable.
    assert hits(l1_target, out, OLD) == []
    assert OLD not in text_of(l1_target, out)
    assert "Contract no: HT-20240315-001" in text_of(l1_target, out)  # the neighbour survives
    scan = done["details"]["residual_scan"]
    assert scan["text_layer_hits"] == 0 and scan["annotations"] == 0 and scan["bookmarks"] == 0


def test_redact_rejects_a_stale_confirmation_token(l1_target, tmp_path):
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "redacted.pdf"
    proc, report = run_cli(
        l1_target,
        "redact",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD),
        "--confirm",
        "not-the-token",
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "ConfirmationRequired"
    assert not out.exists()


def test_redact_confirmation_is_bound_to_the_exact_hits(l1_target, tmp_path):
    # A token issued for one find string must not authorise a different one.
    src = dated_pdf(tmp_path / "doc.pdf", pages=1)
    out = tmp_path / "redacted.pdf"
    proc, dry = run_cli(
        l1_target,
        "redact",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find="Shanghai"),
        "--dry-run",
    )
    token = dry["details"]["confirmation"]
    proc, report = run_cli(
        l1_target,
        "redact",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), find=OLD),
        "--confirm",
        token,
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "ConfirmationRequired"
