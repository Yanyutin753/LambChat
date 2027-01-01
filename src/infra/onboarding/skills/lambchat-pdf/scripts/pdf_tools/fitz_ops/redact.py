"""`redact` (L1): true removal of text — glyphs deleted, not covered.

Hard rule (report §7.6): redaction is a two-step, user-confirmed operation.
`--dry-run` lists every hit with a crop and issues a `confirmation` token
bound to the exact hit locations; the real run must present that token via
`--confirm`, otherwise nothing is written. After applying, a residual scan
reports where the string still occurs (text layer, annotations, bookmarks,
form fields, metadata); `--purge-residuals` additionally deletes matching
bookmarks / annotations / metadata values.
"""

from __future__ import annotations

import hashlib
import json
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
    require,
    resolve_output,
)

FILLS = {"black": (0.0, 0.0, 0.0), "white": (1.0, 1.0, 1.0), "none": None}


def _finds(spec: dict[str, Any]) -> list[str]:
    if "finds" in spec:
        finds = need(spec, "finds", list)
    else:
        finds = [need(spec, "find", str)]
    if not finds or not all(isinstance(f, str) and f and "\n" not in f for f in finds):
        raise SpecInvalidError(
            "redact needs 'find' (string) or 'finds' (non-empty list of strings), no line breaks"
        )
    return finds


def _token(finds: list[str], hits: list[tuple[int, Any]]) -> str:
    """Bound to the find strings and the rounded hit rectangles, so a token
    issued for one query never authorises another."""
    payload = json.dumps(
        {"finds": finds, "hits": [[pno, [round(v, 1) for v in rect]] for pno, rect in hits]},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def run(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    require(
        "pymupdf"
    )  # before `import pymupdf`: a missing tier must be L1Unavailable, not a traceback

    from pdf_tools.fitz_ops import crop_line, open_document

    finds = _finds(spec)
    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    out = resolve_output(src, spec.get("output"), "-redacted")
    fill_name = spec.get("fill", "black")
    if fill_name not in FILLS and not (isinstance(fill_name, list) and len(fill_name) == 3):
        raise SpecInvalidError("'fill' must be black | white | none or [r, g, b] in 0..1")
    fill = tuple(float(v) for v in fill_name) if isinstance(fill_name, list) else FILLS[fill_name]

    doc = open_document(src, password)
    try:
        hits: list[tuple[int, Any, list[tuple[dict, tuple]]]] = []
        for pno in range(len(doc)):
            page = doc[pno]
            spans = [
                (s, ln["bbox"])
                for b in page.get_text("dict")["blocks"]
                if b.get("type") == 0
                for ln in b["lines"]
                for s in ln["spans"]
            ]
            for f in finds:
                for rect in page.search_for(f):
                    hits.append((pno, rect, spans))
        if not hits:
            raise PdfToolsError("TEXT_NOT_FOUND", "none of the strings occur in the document")
        token = _token(finds, [(p, r) for p, r, _ in hits])

        if args.dry_run:
            crops = []
            for k, (pno, rect, spans) in enumerate(hits, 1):
                page = doc[pno]
                if spans:
                    span, line_bbox = max(spans, key=lambda sb: _overlap(sb[0], rect))
                    crops.append(
                        crop_line(page, line_bbox, out.parent / f"{out.stem}.p{pno + 1}.n{k}.png")
                    )
            report.details = {
                "dry_run": True,
                "hits": len(hits),
                "locations": [
                    {"page": pno + 1, "bbox": [round(v, 2) for v in rect]} for pno, rect, _ in hits
                ],
                "crop_images": crops,
                "confirmation": token,
                "next": "show the user the locations, then re-run with --confirm " + token,
            }
            return 0

        if getattr(args, "confirm", None) != token:
            raise PdfToolsError(
                "ConfirmationRequired",
                "redact is irreversible and must be confirmed by the user: run with --dry-run first, "
                "show the user the listed locations, then pass --confirm <confirmation token>",
            )

        for pno, rect, _spans in hits:
            doc[pno].add_redact_annot(rect, fill=fill)
        for pno in {p for p, _r, _s in hits}:
            doc[pno].apply_redactions(images=0, graphics=0)

        scan = _residual_scan(doc, finds)
        if getattr(args, "purge_residuals", False):
            _purge(doc, finds, scan)
            scan = _residual_scan(doc, finds)
        if scan["text_layer_hits"]:
            raise PdfToolsError(
                "RESIDUAL_TEXT",
                f"{scan['text_layer_hits']} occurrence(s) still findable after redaction; output NOT written",
            )
        doc.save(str(out), garbage=4, deflate=True, clean=True)
    finally:
        doc.close()

    report.file(src, out=out)
    report.details = {"redacted": len(hits), "fill": fill_name, "residual_scan": scan}
    for key in ("annotations", "bookmarks", "form_fields", "metadata_hits"):
        if scan[key]:
            report.warn(
                "RESIDUAL_TEXT",
                f"{scan[key]} occurrence(s) remain in {key} (visible to anyone who looks); re-run with --purge-residuals",
            )
    return 0


def _overlap(s: dict, rect) -> float:
    import pymupdf

    inter = pymupdf.Rect(s["bbox"]) & rect
    return inter.get_area() if not inter.is_empty else 0.0


def _residual_scan(doc, finds: list[str]) -> dict[str, int]:
    def count_in(text: str) -> int:
        return sum(text.count(f) for f in finds)

    text_hits = sum(len(doc[p].search_for(f)) for p in range(len(doc)) for f in finds)
    annots = 0
    for p in range(len(doc)):
        for a in doc[p].annots() or []:
            annots += 1 if count_in(a.info.get("content") or "") else 0
    toc = doc.get_toc()
    bookmarks = sum(1 for _lvl, title, _pg in toc if count_in(title))
    fields = 0
    for p in range(len(doc)):
        for w in doc[p].widgets() or []:
            fields += 1 if count_in(str(w.field_value or "")) else 0
    meta = sum(1 for v in (doc.metadata or {}).values() if v and count_in(v))
    return {
        "text_layer_hits": text_hits,
        "annotations": annots,
        "bookmarks": bookmarks,
        "form_fields": fields,
        "metadata_hits": meta,
        "attachments": doc.embfile_count(),
    }


def _purge(doc, finds: list[str], scan: dict[str, int]) -> None:
    def has(text: str) -> bool:
        return any(f in text for f in finds)

    if scan["bookmarks"]:
        doc.set_toc([entry for entry in doc.get_toc() if not has(entry[1])])
    if scan["annotations"]:
        for p in range(len(doc)):
            for a in list(doc[p].annots() or []):
                if has(a.info.get("content") or ""):
                    doc[p].delete_annot(a)
    if scan["metadata_hits"]:
        md = {k: (None if v and has(v) else v) for k, v in (doc.metadata or {}).items()}
        doc.set_metadata(md)
