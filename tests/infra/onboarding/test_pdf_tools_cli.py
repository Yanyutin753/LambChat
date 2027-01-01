"""pdf_tools CLI (lambchat-pdf starter skill): JSON-in / JSON-out contract.

Every test runs the real CLI as a subprocess, exactly the way the sandbox
does (`python -m pdf_tools <cmd> --spec spec.json`), and asserts on the JSON
report printed to stdout. Nothing is mocked.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path("src/infra/onboarding/skills/lambchat-pdf/scripts")
sys.path.insert(0, str(SCRIPTS))


def run_cli(
    *args: str,
    env_extra: dict[str, str] | None = None,
    stdin: str | None = None,
    cwd: Path | None = None,
    script_form: bool = False,
):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    cmd = [sys.executable]
    if script_form:
        # `python <scripts>/pdf_tools/__main__.py` from ANY cwd, no PYTHONPATH
        cmd.append(str((SCRIPTS / "pdf_tools" / "__main__.py").resolve()))
    else:
        env["PYTHONPATH"] = str(SCRIPTS)
        cmd += ["-m", "pdf_tools"]
    env.pop("LAMBCHAT_WORKSPACE", None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [*cmd, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        input=stdin,
        cwd=cwd,
    )
    try:
        report = json.loads(proc.stdout) if proc.stdout.strip() else None
    except json.JSONDecodeError:
        report = None
    return proc, report


def spec_file(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def blank_pdf(path: Path, pages: int) -> Path:
    from pypdf import PdfWriter

    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=200, height=300)
    with path.open("wb") as fh:
        w.write(fh)
    return path


def text_pdf(path: Path, lines: list[str]) -> Path:
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(400, 500))
    c.setFont("Helvetica", 12)
    for i, line in enumerate(lines):
        c.drawString(50, 450 - i * 20, line)
    c.save()
    return path


# ------------------------------------------------------------------ contract


def test_info_reports_pages_sizes_and_gates_for_a_plain_pdf(tmp_path):
    src = text_pdf(tmp_path / "a.pdf", ["Invoice 2024-03-15", "Total: 42"])
    proc, report = run_cli("info", "--spec", str(spec_file(tmp_path, {"input": str(src)})))
    assert proc.returncode == 0, proc.stderr
    assert report["status"] == "success"
    assert report["command"] == "info"
    assert report["files"] == [{"in": str(src), "out": None, "status": "FileSuccess"}]
    d = report["details"]
    assert d["pages"] == 1
    assert d["page_sizes"] == [{"width": 400.0, "height": 500.0}]
    assert d["has_text_layer"] is True
    assert d["gates"] == {
        "encrypted": False,
        "needs_password": False,
        "restricted": False,
        "restricted_bits": {},
        "signed": False,
        "certified": False,
    }
    assert report["warnings"] == []


def test_info_flags_a_scanned_pdf_without_text_layer(tmp_path):
    # A blank page has no text: the model must learn here that OCR is needed.
    src = blank_pdf(tmp_path / "scan.pdf", 2)
    proc, report = run_cli("info", "--spec", str(spec_file(tmp_path, {"input": str(src)})))
    assert proc.returncode == 0
    assert report["details"]["has_text_layer"] is False
    assert report["details"]["pages"] == 2


def test_open_password_pdf_without_password_is_reported_not_failed(tmp_path):
    src = encrypted_pdf(tmp_path / "pw.pdf", user_password="secret", owner_password="secret")
    proc, report = run_cli("info", "--spec", str(spec_file(tmp_path, {"input": str(src)})))
    assert proc.returncode == 0, proc.stderr
    assert report["status"] == "success_with_warnings"
    assert report["details"]["gates"]["encrypted"] is True
    assert report["details"]["gates"]["needs_password"] is True
    assert report["details"]["pages"] is None
    assert any(w["code"] == "PASSWORD_REQUIRED" for w in report["warnings"])


def test_wrong_password_is_an_error_with_the_iloveapi_file_status(tmp_path):
    src = encrypted_pdf(tmp_path / "pw.pdf", user_password="secret", owner_password="secret")
    proc, report = run_cli(
        "info",
        "--spec",
        str(spec_file(tmp_path, {"input": str(src)})),
        "--password",
        "hunter2-not-it",
    )
    assert proc.returncode == 1
    assert report["status"] == "error"
    assert report["error"]["code"] == "WrongPassword"
    assert report["files"][0]["status"] == "WrongPassword"
    assert "hunter2-not-it" not in proc.stdout + proc.stderr  # never echo the attempt


def test_owner_restricted_pdf_is_openable_but_restricted(tmp_path):
    src = encrypted_pdf(tmp_path / "restricted.pdf", user_password="", owner_password="owner")
    proc, report = run_cli("info", "--spec", str(spec_file(tmp_path, {"input": str(src)})))
    assert proc.returncode == 0
    g = report["details"]["gates"]
    assert g["encrypted"] is True and g["needs_password"] is False
    assert g["restricted"] is True
    assert g["restricted_bits"]["extract"] is False and g["restricted_bits"]["modify"] is False


def test_password_env_is_preferred_and_never_echoed(tmp_path):
    src = encrypted_pdf(
        tmp_path / "pw.pdf", user_password="s3cret-env", owner_password="s3cret-env"
    )
    proc, report = run_cli(
        "info",
        "--spec",
        str(spec_file(tmp_path, {"input": str(src)})),
        "--password-env",
        "PDF_PW",
        env_extra={"PDF_PW": "s3cret-env"},
    )
    assert proc.returncode == 0, proc.stderr
    assert report["details"]["pages"] == 1
    assert "s3cret-env" not in proc.stdout + proc.stderr


def test_password_file_is_second_priority(tmp_path):
    src = encrypted_pdf(
        tmp_path / "pw.pdf", user_password="s3cret-file", owner_password="s3cret-file"
    )
    pw = tmp_path / "pw.txt"
    pw.write_text("s3cret-file", encoding="utf-8")
    proc, report = run_cli(
        "info", "--spec", str(spec_file(tmp_path, {"input": str(src)})), "--password-file", str(pw)
    )
    assert proc.returncode == 0, proc.stderr
    assert report["details"]["pages"] == 1
    assert "s3cret-file" not in proc.stdout + proc.stderr


def test_missing_input_is_a_clean_error(tmp_path):
    proc, report = run_cli("info", "--spec", str(spec_file(tmp_path, {"input": "nope.pdf"})))
    assert proc.returncode == 1
    assert report["status"] == "error"
    assert report["error"]["code"] == "InputNotFound"


def test_damaged_file_reports_iloveapi_status(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"%PDF-1.4\nnot really a pdf")
    proc, report = run_cli("info", "--spec", str(spec_file(tmp_path, {"input": str(bad)})))
    assert proc.returncode == 1
    assert report["error"]["code"] == "DamagedFile"
    assert report["files"][0]["status"] == "DamagedFile"


def test_unknown_command_and_bad_spec_exit_2_with_json(tmp_path):
    proc, report = run_cli("frobnicate")
    assert proc.returncode == 2
    assert report["status"] == "error"
    assert report["error"]["code"] == "UsageError"

    bad = tmp_path / "spec.json"
    bad.write_text("{not json", encoding="utf-8")
    proc, report = run_cli("info", "--spec", str(bad))
    assert proc.returncode == 2
    assert report["error"]["code"] == "SpecInvalid"


def test_output_over_input_is_refused(tmp_path):
    src = text_pdf(tmp_path / "a.pdf", ["x"])
    # merge would never legitimately write onto one of its inputs
    proc, report = run_cli(
        "merge", "--spec", str(spec_file(tmp_path, {"inputs": [str(src)], "output": str(src)}))
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "OverwriteRefused"
    assert src.exists()


# --------------------------------------------------------------- page ranges


@pytest.mark.parametrize(
    ("expr", "total", "expected"),
    [
        ("all", 12, list(range(1, 13))),
        ("1,3,4-9", 12, [1, 3, 4, 5, 6, 7, 8, 9]),
        ("-2-end", 12, [11, 12]),
        ("3-end", 12, list(range(3, 13))),
        ("1", 3, [1]),
        ("9-5", 12, [5, 6, 7, 8, 9]),  # reversed bounds are normalised
        (" 2 , 4 ", 12, [2, 4]),  # whitespace tolerated
        ("1,1,2", 3, [1, 2]),  # duplicates collapse, order preserved
        ([3, 1, 1], 3, [3, 1]),  # explicit lists pass through
        (2, 3, [2]),  # a bare int is one page
        (None, 3, [1, 2, 3]),  # omitted = all
    ],
)
def test_page_range_syntax_matches_iloveapi(expr, total, expected):
    from pdf_tools.common import parse_pages

    assert parse_pages(expr, total) == expected


@pytest.mark.parametrize(
    ("expr", "total", "code"),
    [
        ("4", 3, "OutOfRange"),  # a page that does not exist
        ("2-9", 3, "OutOfRange"),  # range end beyond the last page
        ("3-234", 12, "OutOfRange"),  # NOT clamped: "to the end" is spelled 3-end
        ("-5-end", 3, "OutOfRange"),
        ("0", 3, "SpecInvalid"),  # 1-based
        ("end-3", 3, "SpecInvalid"),
        ("", 3, "SpecInvalid"),
        ("a,b", 3, "SpecInvalid"),
        ("1.5", 3, "SpecInvalid"),
        ("3-end", 0, "OutOfRange"),  # empty document
    ],
)
def test_page_range_out_of_range_or_malformed_is_a_typed_error(expr, total, code):
    from pdf_tools.common import PdfToolsError, parse_pages

    with pytest.raises(PdfToolsError) as info:
        parse_pages(expr, total)
    assert info.value.code == code


# ------------------------------------------------------------------- helpers


def encrypted_pdf(path: Path, *, user_password: str, owner_password: str) -> Path:
    """AES-256 (pypdf default). The owner-only variant denies modify/extract,
    i.e. the exact shape the --allow-restricted gate exists for (Phase 0 §7.6.1)."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.constants import UserAccessPermissions as U

    src = text_pdf(path.with_name("plain.pdf"), ["Secret line"])
    r = PdfReader(str(src))
    w = PdfWriter()
    for p in r.pages:
        w.add_page(p)
    if user_password:
        w.encrypt(user_password=user_password, owner_password=owner_password)
    else:
        w.encrypt(
            user_password="",
            owner_password=owner_password,
            permissions_flag=U.PRINT | U.FILL_FORM_FIELDS,  # deny modify / extract / annotate
        )
    with path.open("wb") as fh:
        w.write(fh)
    return path


# ---------------------------------------------- workspace-relative paths (daemon)


def test_script_form_runs_from_any_cwd_without_pythonpath(tmp_path):
    # This is how the skill tells the model to invoke the CLI on the local
    # daemon (found by driving the real Windows executor): no `cd`, no
    # PYTHONPATH — the script path is enough.
    src = text_pdf(tmp_path / "a.pdf", ["x"])
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"input": str(src)}), encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    proc, report = run_cli("info", "--spec", str(spec), cwd=elsewhere, script_form=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["pages"] == 1


def test_relative_paths_in_the_spec_anchor_to_the_session_workspace(tmp_path):
    # The executor injects LAMBCHAT_WORKSPACE; uploads land there and artifact
    # delivery diffs it. A spec written with plain "a.pdf" must find the upload
    # there and put the output next to it, whatever the cwd happens to be.
    workspace = tmp_path / "sess"
    workspace.mkdir()
    src = text_pdf(workspace / "a.pdf", ["x"])
    (workspace / "b.pdf").write_bytes(src.read_bytes())
    spec = workspace / "spec.json"
    spec.write_text(
        json.dumps({"inputs": ["a.pdf", "b.pdf"], "output": "merged.pdf"}), encoding="utf-8"
    )
    scripts_dir_cwd = SCRIPTS.resolve()  # the old instruction `cd`'d here before running
    proc, report = run_cli(
        "merge",
        "--spec",
        "spec.json",
        cwd=scripts_dir_cwd,
        env_extra={"LAMBCHAT_WORKSPACE": str(workspace)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["pages"] == 2
    assert (workspace / "merged.pdf").is_file()
    assert Path(report["files"][0]["out"]) == workspace / "merged.pdf"


def test_relative_paths_stay_cwd_relative_without_a_workspace(tmp_path):
    # Outside a sandbox (no LAMBCHAT_WORKSPACE) nothing is rewritten: plain cwd semantics.
    work = tmp_path / "w"
    work.mkdir()
    text_pdf(work / "a.pdf", ["x"])
    (work / "spec.json").write_text(json.dumps({"input": "a.pdf"}), encoding="utf-8")
    proc, report = run_cli("info", "--spec", "spec.json", cwd=work, script_form=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["files"][0]["in"] == "a.pdf"  # untouched, as written
