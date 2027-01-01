"""Image conversions: pdf-to-jpg (render or extract) and image-to-pdf.

Rendering needs a JPEG encoder, i.e. Pillow, which arrives with the pikepdf
tier — so pdf-to-jpg `require`s that tier even though pypdfium2 does the
rasterising. Extract mode pulls embedded image streams out untouched (DCT /
JPX) or re-encodes raw pixels to PNG (Flate).
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

from pdf_tools.common import (
    PdfToolsError,
    Report,
    SpecInvalidError,
    check_gates,
    inspect_gates,
    need,
    open_reader,
    parse_pages,
    require,
    resolve_output,
)

PAPER = {  # points
    "a4": (595.2756, 841.8898),
    "letter": (612.0, 792.0),
    "fit": None,
}
MM = 72.0 / 25.4


# --------------------------------------------------------------- pdf-to-jpg


def _render_jpegs(
    src: Path, password: str | None, pages: list[int], dpi: int
) -> list[tuple[str, bytes]]:
    import pypdfium2 as pdfium

    try:
        doc = pdfium.PdfDocument(str(src), password=password or "")
    except pdfium.PdfiumError as e:
        raise PdfToolsError(
            "DamagedFile", f"pdfium cannot open {src.name}: {e}", file_status="DamagedFile"
        ) from e
    out = []
    for pno in pages:
        if pno < 1 or pno > len(doc):
            raise PdfToolsError("OutOfRange", f"page {pno} outside 1..{len(doc)}")
        page = doc[pno - 1]
        bitmap = page.render(scale=dpi / 72.0)
        img = bitmap.to_pil().convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        out.append((f"{src.stem}-page-{pno}.jpg", buf.getvalue()))
        page.close()
    doc.close()
    return out


def _extract_images(src: Path, password: str | None, report: Report) -> list[tuple[str, bytes]]:
    import pikepdf

    out = []
    with pikepdf.open(src, password=password or "") as pdf:
        for pno, page in enumerate(pdf.pages, 1):
            res = page.obj.get("/Resources")
            xobjs = res.get("/XObject") if res is not None else None
            if xobjs is None:
                continue
            for i, (_name, obj) in enumerate(xobjs.items(), 1):
                if str(obj.get("/Subtype")) != "/Image":
                    continue
                filt = str(obj.get("/Filter", ""))
                w, h = int(obj.get("/Width", 0)), int(obj.get("/Height", 0))
                if "DCTDecode" in filt:
                    out.append((f"{src.stem}-p{pno}-img{i}.jpg", obj.read_raw_bytes()))
                elif "JPXDecode" in filt:
                    out.append((f"{src.stem}-p{pno}-img{i}.jp2", obj.read_raw_bytes()))
                elif "CCITTFaxDecode" in filt:
                    report.warn(
                        "IMAGE_SKIPPED", f"page {pno} image {i}: CCITT fax encoding not converted"
                    )
                else:  # FlateDecode / raw pixels -> re-encode as PNG
                    from PIL import Image

                    raw = obj.read_bytes()
                    cs = str(obj.get("/ColorSpace", "/DeviceRGB"))
                    bpc = int(obj.get("/BitsPerComponent", 8))
                    if bpc != 8:
                        report.warn(
                            "IMAGE_SKIPPED",
                            f"page {pno} image {i}: {bpc} bits per component not converted",
                        )
                        continue
                    if "DeviceGray" in cs or cs == "/G":
                        pil_img = Image.frombytes("L", (w, h), raw)
                    elif "DeviceCMYK" in cs or cs == "/CMYK":
                        pil_img = Image.frombytes("CMYK", (w, h), raw).convert("RGB")
                    else:
                        pil_img = Image.frombytes("RGB", (w, h), raw)
                    buf = io.BytesIO()
                    pil_img.save(buf, format="PNG")
                    out.append((f"{src.stem}-p{pno}-img{i}.png", buf.getvalue()))
    return out


def pdf_to_jpg(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    n = len(reader.pages)
    pages = parse_pages(spec.get("pages"), n)
    mode = spec.get("mode", "pages")
    if mode not in ("pages", "extract"):
        raise SpecInvalidError("mode must be pages (render) or extract (embedded images)")
    dpi = int(spec.get("dpi", 150))
    if not 36 <= dpi <= 600:
        raise SpecInvalidError(
            "'dpi' must be 36..600 (higher would rasterise a page into gigabytes)"
        )
    require("pikepdf")  # for Pillow: pypdfium2 rasterises, Pillow encodes JPEG/PNG
    if args.dry_run:
        report.details = {"mode": mode, "pages": pages, "dpi": dpi, "dry_run": True}
        return 0

    if mode == "pages":
        items = _render_jpegs(src, password, pages, dpi)
        out = resolve_output(src, spec.get("output"), "-pages", suffix_override=".zip")
        report.details = {"outputs": [name for name, _ in items]}
    else:
        items = _extract_images(src, password, report)
        out = resolve_output(src, spec.get("output"), "-images", suffix_override=".zip")
        report.details = {"extracted": len(items), "outputs": [name for name, _ in items]}
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as zf:
        for name, data in items:
            zf.writestr(name, data)
    report.file(src, out=out)
    return 0


# --------------------------------------------------------------- image-to-pdf


def _paper(spec: dict[str, Any], iw: int, ih: int) -> tuple[float, float]:
    pagesize = str(spec.get("pagesize", "a4")).lower()
    if pagesize not in PAPER:
        raise SpecInvalidError(f"pagesize must be one of {sorted(PAPER)}")
    orientation = str(spec.get("orientation", "auto")).lower()
    if orientation not in ("auto", "portrait", "landscape"):
        raise SpecInvalidError("orientation must be auto, portrait or landscape")
    paper = PAPER[pagesize]
    if paper is None:  # "fit": the page IS the image
        return float(iw), float(ih)
    w, h = paper
    if orientation == "portrait" or (orientation == "auto" and ih >= iw):
        return w, h
    return h, w


def image_to_pdf(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfReader, PdfWriter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    require("reportlab")
    images = need(spec, "images", list) or ([spec["input"]] if spec.get("input") else [])
    if not images or not all(isinstance(p, str) for p in images):
        raise SpecInvalidError("'images' must be a non-empty list of image paths")
    margin_mm = float(spec.get("margin", 0))
    merge_after = spec.get("merge_after")

    first = Path(images[0])
    out = resolve_output(first, spec.get("output"), "", suffix_override=".pdf")
    if merge_after:
        out = resolve_output(
            Path(merge_after), spec.get("output"), "-appended", suffix_override=".pdf"
        )

    if args.dry_run:
        report.details = {"pages": len(images), "merge_after": merge_after, "dry_run": True}
        return 0

    buf = io.BytesIO()
    made: list[tuple[float, float]] = []
    pagesize = str(spec.get("pagesize", "a4")).lower()
    margin = margin_mm * MM
    c = canvas.Canvas(buf)  # one document; page size is set per page below
    for path in images:
        p = Path(path)
        if not p.is_file():
            raise PdfToolsError("InputNotFound", f"image not found: {path}")
        reader = ImageReader(str(p))
        iw, ih = reader.getSize()
        pw, ph = _paper(spec, iw, ih)
        if pagesize == "fit":
            scale = 1.0  # page IS the image (1 px = 1 pt)
        else:
            scale = min((pw - 2 * margin) / iw, (ph - 2 * margin) / ih)
        w, h = iw * scale, ih * scale
        c.setPageSize((pw, ph))
        c.drawImage(reader, (pw - w) / 2, (ph - h) / 2, w, h)
        c.showPage()
        made.append((pw, ph))
    c.save()
    buf.seek(0)
    new_doc = PdfReader(buf)

    if merge_after:
        writer = PdfWriter(clone_from=PdfReader(str(merge_after)))
    else:
        writer = PdfWriter()
    for page in new_doc.pages:
        writer.add_page(page)
    with out.open("wb") as fh:
        writer.write(fh)
    for p in images:
        report.file(p, out=out)
    report.details = {
        "pages": len(made),
        "page_sizes": [{"width": round(w, 2), "height": round(h, 2)} for w, h in made],
    }
    return 0
