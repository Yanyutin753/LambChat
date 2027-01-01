"""L0 structural subcommands of pdf_tools: merge, split, rotate, organize, crop,
metadata, protect — plus the three gate flags on rewrite commands.

All run the real CLI as a subprocess against PDFs generated in the test.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path("src/infra/onboarding/skills/lambchat-pdf/scripts")


def run_cli(*args: str, env_extra: dict[str, str] | None = None):
    env = {**os.environ, "PYTHONPATH": str(SCRIPTS), "PYTHONIOENCODING": "utf-8"}
    env.pop("LAMBCHAT_SHARED", None)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-m", "pdf_tools", *args],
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


def numbered_pdf(path: Path, pages: int, label: str = "doc") -> Path:
    """Each page carries a distinct text so ordering can be asserted after."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(200, 300))
    c.setFont("Helvetica", 14)
    for i in range(1, pages + 1):
        c.drawString(40, 250, f"{label}-page-{i}")
        c.showPage()
    c.save()
    return path


def page_texts(path: Path) -> list[str]:
    from pypdf import PdfReader

    return [(p.extract_text() or "").strip() for p in PdfReader(str(path)).pages]


def page_count(path: Path) -> int:
    from pypdf import PdfReader

    return len(PdfReader(str(path)).pages)


# ------------------------------------------------------------------- merge


def test_merge_concatenates_in_order_and_reports_every_input(tmp_path):
    a = numbered_pdf(tmp_path / "a.pdf", 2, "a")
    b = numbered_pdf(tmp_path / "b.pdf", 3, "b")
    out = tmp_path / "merged.pdf"
    proc, report = run_cli(
        "merge", "--spec", spec(tmp_path, inputs=[str(a), str(b)], output=str(out))
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["status"] == "success"
    assert [f["status"] for f in report["files"]] == ["FileSuccess", "FileSuccess"]
    assert report["details"]["pages"] == 5
    assert page_texts(out) == ["a-page-1", "a-page-2", "b-page-1", "b-page-2", "b-page-3"]


def test_merge_with_password_opens_each_input_with_its_own_password(tmp_path):
    from test_pdf_tools_cli import encrypted_pdf

    plain = numbered_pdf(tmp_path / "plain.pdf", 1)
    locked = encrypted_pdf(tmp_path / "locked.pdf", user_password="pw-one", owner_password="pw-one")
    out = tmp_path / "merged.pdf"
    proc, report = run_cli(
        "merge",
        "--spec",
        spec(
            tmp_path, inputs=[str(plain), str(locked)], output=str(out), passwords={"2": "pw-one"}
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert page_count(out) == 2
    assert "pw-one" not in proc.stdout + proc.stderr
    assert not is_encrypted(out)


def is_encrypted(path: Path) -> bool:
    from pypdf import PdfReader

    return PdfReader(str(path)).is_encrypted


def test_merge_wrong_per_file_password_reports_that_file_only(tmp_path):
    from test_pdf_tools_cli import encrypted_pdf

    plain = numbered_pdf(tmp_path / "plain.pdf", 1)
    locked = encrypted_pdf(tmp_path / "locked.pdf", user_password="pw-one", owner_password="pw-one")
    out = tmp_path / "merged.pdf"
    # the per-file key may be the 1-based position or the file name
    proc, report = run_cli(
        "merge",
        "--spec",
        spec(
            tmp_path,
            inputs=[str(plain), str(locked)],
            output=str(out),
            passwords={"locked.pdf": "nope-nope"},
        ),
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "WrongPassword"
    assert [f["status"] for f in report["files"]] == ["FileSuccess", "WrongPassword"]
    assert not out.exists()


def test_merge_defaults_output_next_to_first_input(tmp_path):
    a = numbered_pdf(tmp_path / "a.pdf", 1)
    b = numbered_pdf(tmp_path / "b.pdf", 1)
    proc, report = run_cli("merge", "--spec", spec(tmp_path, inputs=[str(a), str(b)]))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert Path(report["files"][0]["out"]).exists()
    assert Path(report["files"][0]["out"]).name == "a-merged.pdf"


# ------------------------------------------------------------------- split


def test_split_ranges_mode_packages_outputs_into_a_zip(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 5)
    out = tmp_path / "parts.zip"
    proc, report = run_cli(
        "split", "--spec", spec(tmp_path, input=str(src), output=str(out), ranges=["1-2", "3-end"])
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with zipfile.ZipFile(out) as z:
        names = sorted(z.namelist())
        assert names == ["doc-1-2.pdf", "doc-3-5.pdf"]
        part1 = tmp_path / "p1.pdf"
        part1.write_bytes(z.read("doc-1-2.pdf"))
    assert page_texts(part1) == ["doc-page-1", "doc-page-2"]
    assert report["details"]["outputs"] == ["doc-1-2.pdf", "doc-3-5.pdf"]


def test_split_fixed_range_mode_uses_equal_chunks(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 5)
    out = tmp_path / "chunks.zip"
    proc, report = run_cli(
        "split",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), mode="fixed_range", chunk_size=2),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with zipfile.ZipFile(out) as z:
        assert sorted(z.namelist()) == ["doc-1-2.pdf", "doc-3-4.pdf", "doc-5.pdf"]


def test_split_remove_pages_mode_writes_a_single_pdf(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 4)
    out = tmp_path / "trimmed.pdf"
    proc, report = run_cli(
        "split",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), mode="remove_pages", remove="2,4"),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert page_texts(out) == ["doc-page-1", "doc-page-3"]
    assert report["details"]["removed"] == [2, 4]


def test_split_range_out_of_document_is_out_of_range(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 3)
    proc, report = run_cli(
        "split",
        "--spec",
        spec(tmp_path, input=str(src), output=str(tmp_path / "x.zip"), ranges=["1-9"]),
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "OutOfRange"


# ------------------------------------------------------------------ rotate


def test_rotate_rotates_only_the_requested_pages(tmp_path):
    from pypdf import PdfReader

    src = numbered_pdf(tmp_path / "doc.pdf", 3)
    out = tmp_path / "rot.pdf"
    proc, report = run_cli(
        "rotate", "--spec", spec(tmp_path, input=str(src), output=str(out), pages="2", angle=90)
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    pages = PdfReader(str(out)).pages
    assert [p.get("/Rotate", 0) for p in pages] == [0, 90, 0]
    assert report["details"]["rotated"] == [2]


def test_rotate_default_is_all_pages_and_normalises_angle(tmp_path):
    from pypdf import PdfReader

    src = numbered_pdf(tmp_path / "doc.pdf", 2)
    out = tmp_path / "rot.pdf"
    proc, report = run_cli(
        "rotate", "--spec", spec(tmp_path, input=str(src), output=str(out), angle=-90)
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [p.get("/Rotate", 0) for p in PdfReader(str(out)).pages] == [270, 270]


def test_rotate_rejects_angles_that_are_not_multiples_of_90(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    proc, report = run_cli(
        "rotate", "--spec", spec(tmp_path, input=str(src), output=str(tmp_path / "r.pdf"), angle=45)
    )
    assert proc.returncode == 2
    assert report["error"]["code"] == "SpecInvalid"


def test_dry_run_writes_nothing_and_describes_the_plan(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 2)
    out = tmp_path / "rot.pdf"
    proc, report = run_cli(
        "rotate", "--spec", spec(tmp_path, input=str(src), output=str(out), angle=180), "--dry-run"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not out.exists()
    assert report["details"]["dry_run"] is True
    assert report["details"]["rotated"] == [1, 2]


# ---------------------------------------------------------------- organize


def test_organize_reorders_pages(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 3)
    out = tmp_path / "org.pdf"
    proc, report = run_cli(
        "organize", "--spec", spec(tmp_path, input=str(src), output=str(out), order=[3, 1, 2])
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert page_texts(out) == ["doc-page-3", "doc-page-1", "doc-page-2"]
    assert report["details"]["order"] == [3, 1, 2]


def test_organize_order_must_cover_every_page_exactly_once(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 3)
    proc, report = run_cli(
        "organize",
        "--spec",
        spec(tmp_path, input=str(src), output=str(tmp_path / "o.pdf"), order=[1, 2]),
    )
    assert proc.returncode == 2
    assert report["error"]["code"] == "NonConformant"


def test_organize_deletes_pages(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 4)
    out = tmp_path / "org.pdf"
    proc, report = run_cli(
        "organize", "--spec", spec(tmp_path, input=str(src), output=str(out), delete="1,4")
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert page_texts(out) == ["doc-page-2", "doc-page-3"]
    assert report["details"]["deleted"] == [1, 4]


# -------------------------------------------------------------------- crop


def test_crop_sets_the_cropbox_content_stays_in_the_file(tmp_path):
    from pypdf import PdfReader

    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    out = tmp_path / "cropped.pdf"
    proc, report = run_cli(
        "crop", "--spec", spec(tmp_path, input=str(src), output=str(out), box=[0, 0, 100, 150])
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    box = PdfReader(str(out)).pages[0].cropbox
    assert (float(box.width), float(box.height)) == (100.0, 150.0)
    assert "doc-page-1" in page_texts(out)[0]  # cropping never removes content
    assert any(w["code"] == "CROP_IS_A_BOX" for w in report["warnings"])


def test_crop_box_must_be_inside_the_page(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 1)  # 200 x 300
    proc, report = run_cli(
        "crop",
        "--spec",
        spec(tmp_path, input=str(src), output=str(tmp_path / "c.pdf"), box=[0, 0, 500, 500]),
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "OutOfRange"


# ---------------------------------------------------------------- metadata


def test_metadata_sets_fields_and_reports_old_to_new(tmp_path):
    from pypdf import PdfReader

    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    out = tmp_path / "meta.pdf"
    proc, report = run_cli(
        "metadata",
        "--spec",
        spec(
            tmp_path,
            input=str(src),
            output=str(out),
            set={"title": "Quarterly report", "author": "Ada"},
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    meta = PdfReader(str(out)).metadata
    assert meta.title == "Quarterly report" and meta.author == "Ada"
    changes = report["details"]["changes"]
    assert changes["title"]["new"] == "Quarterly report" and changes["author"]["new"] == "Ada"
    assert set(changes["title"]) == {
        "old",
        "new",
    }  # old value is reported, whatever the producer wrote


def test_metadata_clears_fields_with_null_and_reports_it(tmp_path):
    from pypdf import PdfReader

    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    out = tmp_path / "meta.pdf"
    run_cli(
        "metadata", "--spec", spec(tmp_path, input=str(src), output=str(out), set={"title": "T"})
    )
    out2 = tmp_path / "meta2.pdf"
    proc, report = run_cli(
        "metadata", "--spec", spec(tmp_path, input=str(out), output=str(out2), set={"title": None})
    )
    assert proc.returncode == 0
    assert PdfReader(str(out2)).metadata.title is None
    assert report["details"]["changes"]["title"] == {"old": "T", "new": None}


def test_metadata_rejects_unknown_keys(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    proc, report = run_cli(
        "metadata",
        "--spec",
        spec(tmp_path, input=str(src), output=str(tmp_path / "m.pdf"), set={"frobnicate": "x"}),
    )
    assert proc.returncode == 2
    assert report["error"]["code"] == "SpecInvalid"


# ----------------------------------------------------------------- protect


def test_protect_encrypts_aes256_and_never_echoes_the_password(tmp_path):
    from pypdf import PdfReader

    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    out = tmp_path / "locked.pdf"
    proc, report = run_cli(
        "protect",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), user_password_env="NEW_PW"),
        env_extra={"NEW_PW": "br4ve-new-world"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    r = PdfReader(str(out))
    assert r.is_encrypted
    assert r.decrypt("br4ve-new-world") != 0
    assert "br4ve-new-world" not in proc.stdout + proc.stderr
    assert report["details"]["encryption"] == "AES-256"
    assert any("only a convention" in w["message"] for w in report["warnings"])


def test_protect_requires_a_password_from_somewhere(tmp_path):
    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    proc, report = run_cli(
        "protect", "--spec", spec(tmp_path, input=str(src), output=str(tmp_path / "l.pdf"))
    )
    assert proc.returncode == 2
    assert report["error"]["code"] == "SpecInvalid"


def test_protect_can_deny_modify_and_extract(tmp_path):
    from pypdf import PdfReader
    from pypdf.constants import UserAccessPermissions as U

    src = numbered_pdf(tmp_path / "doc.pdf", 1)
    out = tmp_path / "locked.pdf"
    proc, report = run_cli(
        "protect",
        "--spec",
        spec(
            tmp_path,
            input=str(src),
            output=str(out),
            user_password_env="NEW_PW",
            allow={"modify": False, "extract": False},
        ),
        env_extra={"NEW_PW": "pw"},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    r = PdfReader(str(out))
    r.decrypt("pw")
    perms = r.user_access_permissions
    assert not (perms & U.MODIFY) and not (perms & U.EXTRACT) and (perms & U.PRINT)


# ------------------------------------------------------------------- gates


@pytest.fixture
def restricted_pdf(tmp_path):
    from test_pdf_tools_cli import encrypted_pdf

    return encrypted_pdf(tmp_path / "restricted.pdf", user_password="", owner_password="owner-pw")


@pytest.fixture
def signed_pdf(tmp_path):
    import pikepdf

    src = numbered_pdf(tmp_path / "plain.pdf", 1)
    dst = tmp_path / "signed.pdf"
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
        pdf.save(dst)
    return dst


def test_rewrite_refuses_a_restricted_file_without_the_flag(restricted_pdf, tmp_path):
    out = tmp_path / "rot.pdf"
    proc, report = run_cli(
        "rotate", "--spec", spec(tmp_path, input=str(restricted_pdf), output=str(out), angle=90)
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "RESTRICTED_DOCUMENT"
    assert not out.exists()


def test_rewrite_with_allow_restricted_succeeds_and_warns_permissions_dropped(
    restricted_pdf, tmp_path
):
    out = tmp_path / "rot.pdf"
    proc, report = run_cli(
        "rotate",
        "--spec",
        spec(tmp_path, input=str(restricted_pdf), output=str(out), angle=90),
        "--allow-restricted",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["status"] == "success_with_warnings"
    assert any(w["code"] == "PERMISSIONS_DROPPED" for w in report["warnings"])
    assert not is_encrypted(out)


def test_rewrite_refuses_a_signed_file_without_the_flag(signed_pdf, tmp_path):
    out = tmp_path / "rot.pdf"
    proc, report = run_cli(
        "rotate", "--spec", spec(tmp_path, input=str(signed_pdf), output=str(out), angle=90)
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "SIGNED_DOCUMENT"


def test_rewrite_with_allow_signed_warns_signature_invalidated(signed_pdf, tmp_path):
    out = tmp_path / "rot.pdf"
    proc, report = run_cli(
        "rotate",
        "--spec",
        spec(tmp_path, input=str(signed_pdf), output=str(out), angle=90),
        "--allow-signed",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any(w["code"] == "SIGNATURE_INVALIDATED" for w in report["warnings"])


def test_split_is_a_content_operation_and_needs_the_flag_on_restricted_files(
    restricted_pdf, tmp_path
):
    # Policy: `info` is the only purely read-only command. Anything whose output
    # carries the document's content — splitting included — needs --allow-restricted.
    out = tmp_path / "part.pdf"
    proc, report = run_cli(
        "split",
        "--spec",
        spec(tmp_path, input=str(restricted_pdf), output=str(out), mode="remove_pages", remove="1"),
    )
    assert proc.returncode == 1
    assert report["error"]["code"] == "RESTRICTED_DOCUMENT"
    proc, report = run_cli(
        "split",
        "--spec",
        spec(tmp_path, input=str(restricted_pdf), output=str(out), mode="remove_pages", remove="1"),
        "--allow-restricted",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any(w["code"] == "PERMISSIONS_DROPPED" for w in report["warnings"])
