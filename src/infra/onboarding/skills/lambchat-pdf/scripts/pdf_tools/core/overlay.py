"""Overlay commands drawn with reportlab and merged with pypdf.

pagenumber, watermark. Both are additive: the original content stays in the
file untouched, and the report says so (report §7.6: an overlay is never a
redaction).
"""

from __future__ import annotations

import io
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

VERTICAL = ("top", "bottom")
HORIZONTAL = ("left", "center", "right")


def _open_gated(spec: dict[str, Any], args, report: Report, password: str | None):
    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    return src, reader


def _overlay_page(width: float, height: float, draw) -> Any:
    """Build a one-page PDF with reportlab and return it as a pypdf page."""
    from pypdf import PdfReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width, height))
    draw(c)
    c.save()
    buf.seek(0)
    return PdfReader(buf).pages[0]


def _position(spec: dict[str, Any]) -> tuple[str, str]:
    v = spec.get("vertical_position", "bottom")
    h = spec.get("horizontal_position", "center")
    if "position" in spec:
        head, _, tail = str(spec["position"]).lower().partition("-")
        v = head
        if tail:
            h = tail
    if v not in VERTICAL or h not in HORIZONTAL:
        raise SpecInvalidError(f"position must be {'/'.join(VERTICAL)} x {'/'.join(HORIZONTAL)}")
    return v, h


def _write(writer, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as fh:
        writer.write(fh)


# --------------------------------------------------------------- pagenumber


def pagenumber(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    require("reportlab")
    src, reader = _open_gated(spec, args, report, password)
    n = len(reader.pages)
    pages = set(parse_pages(spec.get("pages"), n))
    template = need(spec, "text", str)
    if "{n}" not in template and "{p}" not in template:
        raise SpecInvalidError("'text' must contain {n} (page number) and/or {p} (total pages)")
    first_cover = bool(spec.get("first_cover", False))
    facing = bool(spec.get("facing_pages", False))
    start = int(spec.get("starting_number", 1))
    font_size = float(spec.get("font_size", 10))
    margin = float(spec.get("margin", 36))
    v_default, h_default = _position(spec)

    numbered: list[int] = []
    positions: list[str] = []
    writer = PdfWriter(clone_from=reader)
    for idx in range(1, n + 1):
        if idx not in pages or (first_cover and idx == 1):
            continue
        number = start + idx - 1 - (1 if first_cover else 0)
        label = template.replace("{n}", str(number)).replace("{p}", str(n))
        h = ("right" if idx % 2 == 1 else "left") if facing else h_default
        v = v_default
        page = writer.pages[idx - 1]
        width, height = float(page.mediabox.width), float(page.mediabox.height)

        def draw(c, label=label, v=v, h=h):
            from reportlab.lib.colors import black

            c.setFillColor(black)
            c.setFont("Helvetica", font_size)
            tw = c.stringWidth(label)
            x = {"left": margin, "center": (width - tw) / 2, "right": width - margin - tw}[h]
            y = {"bottom": margin, "top": height - margin - font_size}[v]
            c.drawString(x, y, label)

        page.merge_page(_overlay_page(width, height, draw))
        numbered.append(idx)
        positions.append(f"{v}-{h}")

    if args.dry_run:
        report.details = {"numbered": numbered, "positions": positions, "dry_run": True}
        return 0
    out = resolve_output(src, spec.get("output"), "-numbered")
    _write(writer, out)
    report.file(src, out=out)
    report.details = {"numbered": numbered, "positions": positions}
    return 0


# ---------------------------------------------------------------- watermark


def watermark(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    require("reportlab")
    src, reader = _open_gated(spec, args, report, password)
    n = len(reader.pages)
    pages = parse_pages(spec.get("pages"), n)
    mode = spec.get("mode", "text")
    text = spec.get("text")
    image = spec.get("image")
    if mode == "text" and not text:
        raise SpecInvalidError("text watermark needs 'text'")
    if mode == "image":
        if not image:
            raise SpecInvalidError("image watermark needs 'image' (a path)")
        if not Path(image).is_file():
            raise PdfToolsError("InputNotFound", f"watermark image not found: {image}")
    if mode not in ("text", "image"):
        raise SpecInvalidError("mode must be text or image")
    rotation = float(spec.get("rotation", 0)) % 360
    transparency = float(spec.get("transparency", 100))
    if not 1 <= transparency <= 100:
        raise SpecInvalidError("'transparency' is 1..100 (100 = opaque)")
    layer = spec.get("layer", "above")
    if layer not in ("above", "below"):
        raise SpecInvalidError("'layer' must be above or below")
    mosaic = bool(spec.get("mosaic", False))
    font_size = float(spec.get("font_size", 48))

    writer = PdfWriter(clone_from=reader)
    for idx in pages:
        page = writer.pages[idx - 1]
        width, height = float(page.mediabox.width), float(page.mediabox.height)

        def draw(c):
            from reportlab.lib.colors import Color, black

            c.setFillColor(black)
            alpha = transparency / 100.0
            c.saveState()
            try:
                c.setFillAlpha(alpha)
            except AttributeError:  # pragma: no cover - reportlab >= 3 supports it
                pass
            anchors = [(width / 2, height / 2)]
            if mosaic:  # 3 x 3 grid
                anchors = [
                    (width * fx, height * fy)
                    for fy in (1 / 6, 3 / 6, 5 / 6)
                    for fx in (1 / 6, 3 / 6, 5 / 6)
                ]
            for cx, cy in anchors:
                c.saveState()
                c.translate(cx, cy)
                c.rotate(rotation)
                if mode == "text":
                    size = font_size / 2 if mosaic else font_size
                    c.setFont("Helvetica", size)
                    c.setFillColor(Color(0, 0, 0, alpha=alpha))
                    c.drawCentredString(0, -size / 2, text)
                else:
                    from PIL import Image

                    with Image.open(str(image)) as im:
                        iw, ih = im.size
                    scale = min(width / iw, height / ih) * (0.25 if mosaic else 0.5)
                    w, hgt = iw * scale, ih * scale
                    c.drawImage(image, -w / 2, -hgt / 2, w, hgt, mask="auto")
                c.restoreState()
            c.restoreState()

        overlay = _overlay_page(width, height, draw)
        # over=False draws the overlay UNDER the existing content (layer=below)
        page.merge_page(overlay, over=(layer == "above"))

    if args.dry_run:
        report.details = {"watermarked": pages, "dry_run": True}
        return 0
    out = resolve_output(src, spec.get("output"), "-watermarked")
    _write(writer, out)
    report.file(src, out=out)
    report.details = {"watermarked": pages, "mode": mode, "layer": layer, "mosaic": mosaic}
    report.warn(
        "OVERLAY_NOT_REDACTION",
        "a watermark is drawn on top of (or under) the page; the original content remains fully in the file",
    )
    return 0
