"""`compare`: pixel diff (pypdfium2 render + Pillow) and text diff per page.

iLovePDF's tutorials recommend a side-by-side compare after every edit; for
the agent that means a JSON verdict plus one diff image per changed page —
never a full render of every page.
"""

from __future__ import annotations

import difflib
import io
import zipfile
from pathlib import Path
from typing import Any

from pdf_tools.common import PdfToolsError, Report, need, open_reader, require


def _render(path: Path, password: str | None, pno: int, dpi: int):
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(path), password=password or "")
    try:
        page = doc[pno - 1]
        img = page.render(scale=dpi / 72.0).to_pil().convert("RGB")
        page.close()
        return img
    finally:
        doc.close()


def _text(reader, pno: int) -> str:
    try:
        return reader.pages[pno - 1].extract_text() or ""
    except Exception:  # noqa: BLE001 - unreadable page text is an empty diff, not a crash
        return ""


def run(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from PIL import Image, ImageChops

    require("pikepdf")  # Pillow
    inputs = need(spec, "inputs", list)
    if len(inputs) != 2:
        raise PdfToolsError("SpecInvalidError", "compare needs exactly two 'inputs'", exit_code=2)
    a, b = Path(inputs[0]), Path(inputs[1])
    ra, rb = open_reader(a, password), open_reader(b, password)
    dpi = int(spec.get("dpi", 100))
    na, nb = len(ra.pages), len(rb.pages)
    if na != nb:
        report.warn("PAGE_COUNT_DIFFERS", f"{a.name} has {na} page(s), {b.name} has {nb}")

    pages: list[dict[str, Any]] = []
    diffs: list[tuple[str, bytes]] = []
    for pno in range(1, max(na, nb) + 1):
        if pno > na or pno > nb:
            pages.append({"page": pno, "only_in": a.name if pno > nb else b.name})
            continue
        ia, ib = _render(a, password, pno, dpi), _render(b, password, pno, dpi)
        if ia.size != ib.size:
            ib = ib.resize(ia.size)
        delta = ImageChops.difference(ia, ib).convert("L")
        changed = ia.size[0] * ia.size[1] - delta.histogram()[0]  # non-zero pixels
        ratio = round(changed / (ia.size[0] * ia.size[1]), 6)
        la, lb = _text(ra, pno), _text(rb, pno)
        text_changed = la != lb
        entry: dict[str, Any] = {
            "page": pno,
            "pixel_diff_ratio": ratio,
            "text_changed": text_changed,
        }
        if ratio > 0 or text_changed:
            buf = io.BytesIO()
            # side by side: A | B | amplified difference
            w, h = ia.size
            canvas_img = Image.new("RGB", (w * 3, h), "white")
            canvas_img.paste(ia, (0, 0))
            canvas_img.paste(ib, (w, 0))
            canvas_img.paste(delta.point(lambda v: 255 if v else 0).convert("RGB"), (2 * w, 0))
            canvas_img.save(buf, format="PNG")
            name = f"diff-page-{pno}.png"
            diffs.append((name, buf.getvalue()))
            entry["diff_image"] = name
        pages.append(entry)

    text_diff = "\n".join(
        difflib.unified_diff(
            "\n".join(_text(ra, p) for p in range(1, na + 1)).splitlines(),
            "\n".join(_text(rb, p) for p in range(1, nb + 1)).splitlines(),
            fromfile=a.name,
            tofile=b.name,
            lineterm="",
            n=0,
        )
    )
    identical = na == nb and all(
        p.get("pixel_diff_ratio") == 0 and not p.get("text_changed") for p in pages
    )
    report.file(a)
    report.file(b)
    report.details = {"identical": identical, "pages": pages, "text_diff": text_diff}
    if diffs and not args.dry_run:
        out = spec.get("output") or str(a.with_name(f"{a.stem}-vs-{b.stem}.zip"))
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in diffs:
                zf.writestr(name, data)
        report.details["diff_images"] = str(out_path)
    return 0
