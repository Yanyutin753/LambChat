"""`replace-text` (L1): in-place text replacement by redact-then-reinsert.

Only PyMuPDF can truly remove the old glyphs; this command never degrades to
drawing a box over them. Per replacement the report records page, bbox,
old -> new, font used, width ratio and a crop of the whole line, so the model
verifies a small image instead of re-rendering the page. Metadata is left
untouched (content edits and metadata edits are separate commands).
"""

from __future__ import annotations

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


def _pairs(spec: dict[str, Any]) -> list[tuple[str, str]]:
    if "replacements" in spec:
        items = need(spec, "replacements", list)
        if not items:
            raise SpecInvalidError("'replacements' must not be empty")
        pairs = []
        for i, item in enumerate(items, 1):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("find"), str)
                or not isinstance(item.get("replace"), str)
            ):
                raise SpecInvalidError(
                    f"replacements[{i}] must be an object with string 'find' and 'replace'"
                )
            pairs.append((item["find"], item["replace"]))
    else:
        pairs = [(need(spec, "find", str), need(spec, "replace", str))]
    for find, replace in pairs:
        if not find or "\n" in find or "\n" in replace:
            raise SpecInvalidError(
                "'find' must be non-empty and neither string may contain a line break"
            )
    return pairs


def _best_span(spans: list[tuple[dict, tuple]], rect):
    import pymupdf

    best, best_area = None, 0.0
    for s, _lb in spans:
        inter = pymupdf.Rect(s["bbox"]) & rect
        area = inter.get_area() if not inter.is_empty else 0.0
        if area > best_area:
            best, best_area = s, area
    return best


def run(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    require(
        "pymupdf"
    )  # before `import pymupdf`: a missing tier must be L1Unavailable, not a traceback
    import pymupdf

    from pdf_tools.fitz_ops import (
        crop_line,
        load_platform_font,
        open_document,
        resolve_font,
        warn_fullwidth_fallback,
    )

    pairs = _pairs(spec)
    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    out = resolve_output(src, spec.get("output"), "-edited")

    doc = open_document(src, password)
    tmp_files: list[Path] = []
    try:
        # 1. locate: every (page, hit rect, span, pair index)
        found: list[tuple[int, Any, dict, list[tuple[dict, tuple]], int]] = []
        per_pair = [0] * len(pairs)
        for pno in range(len(doc)):
            page = doc[pno]
            spans = [
                (s, ln["bbox"])
                for b in page.get_text("dict")["blocks"]
                if b.get("type") == 0
                for ln in b["lines"]
                for s in ln["spans"]
            ]
            for pi, (find, _replace) in enumerate(pairs):
                for rect in page.search_for(find):
                    span = _best_span(spans, rect)
                    if span is None:
                        continue
                    found.append((pno, rect, span, spans, pi))
                    per_pair[pi] += 1
        if not found:
            raise PdfToolsError(
                "TEXT_NOT_FOUND",
                "none of the 'find' strings occur in the document (use info first: a scan has no text layer)",
            )
        for (find, _r), n in zip(pairs, per_pair, strict=True):
            if n == 0:
                report.warn(
                    "TEXT_NOT_FOUND",
                    f"{find!r} does not occur; the other replacements were applied",
                )

        def describe() -> list[dict[str, Any]]:
            return [
                {
                    "page": pno + 1,
                    "bbox": [round(v, 2) for v in rect],
                    "find": pairs[pi][0],
                    "replace": pairs[pi][1],
                }
                for pno, rect, _s, _sp, pi in found
            ]

        if args.dry_run:
            report.details = {"dry_run": True, "replacements": len(found), "changes": describe()}
            return 0

        # 2. resolve fonts BEFORE redaction (it may prune page font resources)
        platform = load_platform_font(spec.get("font_file"), report)
        cache: dict[int, Any] = {}
        resolved = []
        for pno, rect, span, spans, pi in found:
            font, source = resolve_font(
                doc,
                doc[pno],
                span["font"],
                pairs[pi][1],
                platform=platform,
                cache=cache,
                tmp_files=tmp_files,
            )
            resolved.append((pno, rect, span, spans, pi, font, source))

        # 3. redact all hits on a page, then write the new text back in place
        changes: list[dict[str, Any]] = []
        by_page: dict[int, list] = {}
        for item in resolved:
            by_page.setdefault(item[0], []).append(item)
        for pno, items in by_page.items():
            page = doc[pno]
            for _p, rect, span, _sp, _pi, _f, _s in items:
                bg = _background_at(page, rect)
                page.add_redact_annot(rect, fill=bg)
            page.apply_redactions(images=0, graphics=0)
            for _p, rect, span, spans, pi, font, source in items:
                replace = pairs[pi][1]
                old_w = rect.width
                size = float(span["size"])
                natural = font.text_length(replace, fontsize=size)
                fitted = size if natural <= old_w else size * old_w / natural
                # x = the HIT's left edge (a span can be a whole line); y = span baseline
                origin = pymupdf.Point(rect.x0, span["origin"][1])
                tw = pymupdf.TextWriter(page.rect)
                tw.append(origin, replace, font=font, fontsize=fitted)
                tw.write_text(page, color=pymupdf.sRGB_to_rgb(span["color"]))
                line_bbox = next(lb for s, lb in spans if s is span)
                k = len(changes) + 1
                crop = crop_line(page, line_bbox, out.parent / f"{out.stem}.p{pno + 1}.n{k}.png")
                detail = {
                    "page": pno + 1,
                    "bbox": [round(v, 2) for v in rect],
                    "find": pairs[pi][0],
                    "replace": replace,
                    "font": font.name,
                    "font_source": source,
                    "size": round(fitted, 2),
                    "width_ratio": round(natural / old_w, 3) if old_w else None,
                    "crop_image": crop,
                }
                if fitted < size:
                    detail["size_original"] = round(size, 2)
                changes.append(detail)
                if fitted < size * 0.85:
                    report.warn(
                        "TEXT_SHRUNK_SIGNIFICANTLY",
                        f"page {pno + 1}: new text shrunk to {fitted:.1f}pt to fit the original width",
                    )
                warn_fullwidth_fallback(report, source)

        # 4. residual check, font subsetting (only matters for embedded files), save
        for find, _r in pairs:
            left = sum(len(doc[p].search_for(find)) for p in range(len(doc)))
            if left:
                report.warn(
                    "RESIDUAL_TEXT",
                    f"{left} occurrence(s) of {find!r} are still findable after the edit",
                )
        try:
            doc.subset_fonts()
        except Exception as e:  # noqa: BLE001 - subsetting is an optimisation, never a failure
            report.warn(
                "SUBSET_SKIPPED",
                f"font subsetting skipped ({type(e).__name__}); output may be larger",
            )
        doc.save(str(out), garbage=4, deflate=True)
    finally:
        doc.close()
        for p in tmp_files:
            p.unlink(missing_ok=True)

    report.file(src, out=out)
    report.details = {"replacements": len(changes), "changes": changes}
    return 0


def _background_at(page, rect) -> tuple[float, float, float]:
    """Sample the pixel just left of the text as the redaction fill colour."""
    import pymupdf

    clip = pymupdf.Rect(rect.x0 - 2, rect.y0 - 2, rect.x0, rect.y1) & page.rect
    if clip.is_empty:
        return (1.0, 1.0, 1.0)
    pix = page.get_pixmap(clip=clip, alpha=False)
    if pix.width == 0 or pix.height == 0:
        return (1.0, 1.0, 1.0)
    r, g, b = pix.pixel(0, 0)[:3]
    return (r / 255.0, g / 255.0, b / 255.0)
