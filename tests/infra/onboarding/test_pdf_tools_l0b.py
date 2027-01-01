"""L0 overlay, image, compress and compare subcommands of pdf_tools.

pagenumber / watermark (reportlab overlay), pdf-to-jpg (pypdfium2 render or
pikepdf extraction), image-to-pdf (Pillow + pypdf), compress (pikepdf
structural), compare (pypdfium2 render + Pillow + text diff).
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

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


def text_pdf(path: Path, lines: list[str], pages: int = 1, compress: bool = True) -> Path:
    """Page 1 carries `lines`; later pages carry static text independent of `lines`,
    so compare tests can change page 1 only."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=(400, 500), pageCompression=compress)
    c.setFont("Helvetica", 12)
    for p in range(pages):
        page_lines = lines if p == 0 else [f"Static page {p + 1}"]
        for i, line in enumerate(page_lines):
            c.drawString(50, 450 - i * 20, line)
        c.showPage()
    c.save()
    return path


def png_bytes(w: int, h: int, color=(255, 0, 0)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def page_texts(path: Path) -> list[str]:
    from pypdf import PdfReader

    return [(p.extract_text() or "").strip() for p in PdfReader(str(path)).pages]


# --------------------------------------------------------------- pagenumber


def test_pagenumber_stamps_every_page_with_a_template(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Body text"], pages=3)
    out = tmp_path / "numbered.pdf"
    proc, report = run_cli(
        "pagenumber",
        "--spec",
        spec(
            tmp_path,
            input=str(src),
            output=str(out),
            text="Page {n} of {p}",
            position="bottom-center",
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    texts = page_texts(out)
    assert all(f"Page {i} of 3" in t for i, t in enumerate(texts, 1))
    assert report["details"]["numbered"] == [1, 2, 3]


def test_pagenumber_first_cover_skips_page_one(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Body"], pages=3)
    out = tmp_path / "numbered.pdf"
    proc, report = run_cli(
        "pagenumber",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), text="{n}", first_cover=True),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    texts = page_texts(out)
    assert "1" not in texts[0] and texts[0] == "Body"
    assert "1" in texts[1] and "2" in texts[2]
    assert report["details"]["numbered"] == [2, 3]


def test_pagenumber_facing_pages_alternate_sides(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Body"], pages=4)
    out = tmp_path / "numbered.pdf"
    proc, report = run_cli(
        "pagenumber",
        "--spec",
        spec(
            tmp_path,
            input=str(src),
            output=str(out),
            text="{n}",
            facing_pages=True,
            position="bottom",
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # recto (odd) pages sit on the right of a spread, so their number goes right
    assert report["details"]["positions"] == ["bottom-right", "bottom-left"] * 2


def test_pagenumber_rejects_an_unknown_position(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Body"])
    proc, report = run_cli(
        "pagenumber",
        "--spec",
        spec(tmp_path, input=str(src), output=str(tmp_path / "n.pdf"), position="middle-sideways"),
    )
    assert proc.returncode == 2
    assert report["error"]["code"] == "SpecInvalid"


# ---------------------------------------------------------------- watermark


def test_text_watermark_is_drawn_on_every_page_and_warns_it_is_not_redaction(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Secret content"], pages=2)
    out = tmp_path / "wm.pdf"
    proc, report = run_cli(
        "watermark",
        "--spec",
        spec(
            tmp_path,
            input=str(src),
            output=str(out),
            mode="text",
            text="DRAFT",
            rotation=45,
            transparency=30,
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert all("DRAFT" in t for t in page_texts(out))
    assert "Secret content" in page_texts(out)[0]  # overlay never removes content
    assert "Static page 2" in page_texts(out)[1]
    assert any(w["code"] == "OVERLAY_NOT_REDACTION" for w in report["warnings"])
    assert report["details"]["watermarked"] == [1, 2]


def test_image_watermark_embeds_the_image(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Body"])
    img = tmp_path / "mark.png"
    img.write_bytes(png_bytes(40, 40))
    out = tmp_path / "wm.pdf"
    proc, report = run_cli(
        "watermark",
        "--spec",
        spec(tmp_path, input=str(src), output=str(out), mode="image", image=str(img), mosaic=True),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["mosaic"] is True


def test_watermark_rejects_missing_text_or_image(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Body"])
    proc, report = run_cli(
        "watermark",
        "--spec",
        spec(tmp_path, input=str(src), output=str(tmp_path / "w.pdf"), mode="text"),
    )
    assert proc.returncode == 2
    assert report["error"]["code"] == "SpecInvalid"


# --------------------------------------------------------------- pdf-to-jpg


def test_pdf_to_jpg_renders_every_page_into_a_zip_of_jpegs(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Hello"], pages=2)
    out = tmp_path / "pages.zip"
    proc, report = run_cli(
        "pdf-to-jpg", "--spec", spec(tmp_path, input=str(src), output=str(out), dpi=72)
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    from PIL import Image

    with zipfile.ZipFile(out) as z:
        names = sorted(z.namelist())
        assert names == ["doc-page-1.jpg", "doc-page-2.jpg"]
        first = Image.open(io.BytesIO(z.read(names[0])))
    assert first.format == "JPEG"
    assert first.size == (400, 500)  # 72 dpi => 1 px per pt
    assert report["details"]["outputs"] == names


def test_pdf_to_jpg_pages_subset(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Hello"], pages=3)
    out = tmp_path / "pages.zip"
    proc, report = run_cli(
        "pdf-to-jpg", "--spec", spec(tmp_path, input=str(src), output=str(out), pages="2", dpi=72)
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with zipfile.ZipFile(out) as z:
        assert z.namelist() == ["doc-page-2.jpg"]


def test_pdf_to_jpg_extract_mode_pulls_embedded_images(tmp_path):
    from reportlab.pdfgen import canvas

    img = tmp_path / "photo.png"
    img.write_bytes(png_bytes(120, 80, (0, 128, 255)))
    src = tmp_path / "doc.pdf"
    c = canvas.Canvas(str(src), pagesize=(400, 500))
    c.drawImage(str(img), 50, 300, width=120, height=80)
    c.save()
    out = tmp_path / "images.zip"
    proc, report = run_cli(
        "pdf-to-jpg", "--spec", spec(tmp_path, input=str(src), output=str(out), mode="extract")
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    with zipfile.ZipFile(out) as z:
        assert len(z.namelist()) == 1
        data = z.read(z.namelist()[0])
    assert data[:8] == b"\x89PNG\r\n\x1a\n"  # the embedded pixels come out re-encoded as PNG
    assert report["details"]["extracted"] == 1


# --------------------------------------------------------------- image-to-pdf


def test_image_to_pdf_makes_one_page_per_image_with_fit_page_size(tmp_path):
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    a.write_bytes(png_bytes(300, 200))
    b.write_bytes(png_bytes(100, 400, (0, 255, 0)))
    out = tmp_path / "album.pdf"
    proc, report = run_cli(
        "image-to-pdf",
        "--spec",
        spec(tmp_path, images=[str(a), str(b)], output=str(out), pagesize="fit"),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    from pypdf import PdfReader

    pages = PdfReader(str(out)).pages
    assert [(float(p.mediabox.width), float(p.mediabox.height)) for p in pages] == [
        (300.0, 200.0),
        (100.0, 400.0),
    ]
    assert report["details"]["pages"] == 2


def test_image_to_pdf_a4_portrait_letterboxes(tmp_path):
    a = tmp_path / "a.png"
    a.write_bytes(png_bytes(300, 200))
    out = tmp_path / "album.pdf"
    proc, report = run_cli(
        "image-to-pdf",
        "--spec",
        spec(
            tmp_path,
            images=[str(a)],
            output=str(out),
            pagesize="a4",
            orientation="portrait",
            margin=0,
        ),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    from pypdf import PdfReader

    page = PdfReader(str(out)).pages[0]
    assert round(float(page.mediabox.width)) == 595 and round(float(page.mediabox.height)) == 842


def test_image_to_pdf_merge_after_appends_to_an_existing_pdf(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Body"])
    a = tmp_path / "a.png"
    a.write_bytes(png_bytes(100, 100))
    out = tmp_path / "combined.pdf"
    proc, report = run_cli(
        "image-to-pdf",
        "--spec",
        spec(tmp_path, images=[str(a)], output=str(out), merge_after=str(src), pagesize="fit"),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    from pypdf import PdfReader

    assert len(PdfReader(str(out)).pages) == 2


# ----------------------------------------------------------------- compress


def test_compress_structural_shrinks_uncompressed_streams_and_keeps_text(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Line one", "Line two"] * 40, pages=2, compress=False)
    out = tmp_path / "small.pdf"
    proc, report = run_cli(
        "compress", "--spec", spec(tmp_path, input=str(src), output=str(out), level="recommended")
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    d = report["details"]
    assert d["before_bytes"] == src.stat().st_size
    assert d["after_bytes"] == out.stat().st_size < d["before_bytes"]
    assert d["method"] == "structural"
    assert page_texts(out)[0].startswith("Line one")


def test_compress_extreme_is_honest_about_not_downsampling_images(tmp_path):
    src = text_pdf(tmp_path / "doc.pdf", ["Line"])
    proc, report = run_cli(
        "compress",
        "--spec",
        spec(tmp_path, input=str(src), output=str(tmp_path / "s.pdf"), level="extreme"),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any(w["code"] == "LOSSY_COMPRESSION_UNAVAILABLE" for w in report["warnings"])


# ------------------------------------------------------------------ compare


def test_compare_reports_identical_documents_as_equal(tmp_path):
    a = text_pdf(tmp_path / "a.pdf", ["Alpha", "Beta"], pages=2)
    b = text_pdf(tmp_path / "b.pdf", ["Alpha", "Beta"], pages=2)
    proc, report = run_cli(
        "compare",
        "--spec",
        spec(tmp_path, inputs=[str(a), str(b)], output=str(tmp_path / "diff.zip"), dpi=72),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert report["details"]["identical"] is True
    assert [p["pixel_diff_ratio"] for p in report["details"]["pages"]] == [0.0, 0.0]
    assert not (tmp_path / "diff.zip").exists()


def test_compare_reports_changed_text_and_writes_diff_images_only_for_changed_pages(tmp_path):
    a = text_pdf(tmp_path / "a.pdf", ["Total: 100", "Static"], pages=2)
    b = text_pdf(tmp_path / "b.pdf", ["Total: 900", "Static"], pages=2)
    out = tmp_path / "diff.zip"
    proc, report = run_cli(
        "compare", "--spec", spec(tmp_path, inputs=[str(a), str(b)], output=str(out), dpi=72)
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    d = report["details"]
    assert d["identical"] is False
    p1, p2 = d["pages"][0], d["pages"][1]
    assert p1["text_changed"] is True and p1["pixel_diff_ratio"] > 0
    assert p2["text_changed"] is False
    assert ("-Total: 100" in d["text_diff"]) and ("+Total: 900" in d["text_diff"])
    with zipfile.ZipFile(out) as z:
        assert z.namelist() == ["diff-page-1.png"]


def test_compare_refuses_documents_with_different_page_counts_as_a_warning(tmp_path):
    a = text_pdf(tmp_path / "a.pdf", ["Alpha"], pages=1)
    b = text_pdf(tmp_path / "b.pdf", ["Alpha"], pages=2)
    proc, report = run_cli(
        "compare",
        "--spec",
        spec(tmp_path, inputs=[str(a), str(b)], output=str(tmp_path / "diff.zip")),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any(w["code"] == "PAGE_COUNT_DIFFERS" for w in report["warnings"])
    assert (
        report["details"]["pages"][1] is None
        or report["details"]["pages"][1].get("only_in") == "b.pdf"
    )
