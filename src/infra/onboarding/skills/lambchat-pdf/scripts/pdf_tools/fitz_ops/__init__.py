"""L1 subcommands (PyMuPDF 1.26.x, AGPL — sandbox-only, never in uv.lock).

Each module exposes run(spec, args, report, password=...) -> int and starts
with `require("pymupdf")`, so a missing L1 tier is a clean L1Unavailable
error naming the fix — never a silent downgrade (no black boxes)."""

from __future__ import annotations

import tempfile
from pathlib import Path

_FONT_CANDIDATES = {
    "win32": [
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\Deng.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
    ],
    "darwin": [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
    ],
    "linux": [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    ],
}


def find_cjk_font() -> str | None:
    """First existing real CJK font file on this platform, or None.

    `PDF_TOOLS_NO_CJK_FONT=1` forces None (diagnose a font-less sandbox, tests).
    """
    import os
    import sys

    if os.environ.get("PDF_TOOLS_NO_CJK_FONT") == "1":
        return None
    for p in _FONT_CANDIDATES.get(sys.platform, []):
        if Path(p).is_file():
            return p
    return None


def open_document(src: Path, password: str | None):
    import pymupdf

    try:
        doc = pymupdf.open(str(src))
    except Exception as e:  # noqa: BLE001
        from pdf_tools.common import PdfToolsError

        raise PdfToolsError(
            "DamagedFile", f"PyMuPDF cannot open {src.name}: {e}", file_status="DamagedFile"
        ) from e
    if doc.needs_pass and not doc.authenticate(password or ""):
        doc.close()
        from pdf_tools.common import PdfToolsError

        raise PdfToolsError("WrongPassword", "wrong password", file_status="WrongPassword")
    return doc


def load_platform_font(explicit: str | None, report) -> tuple:
    """(Font, source, fontfile) for non-embedded text.

    Resolution order for a replacement: the document's own embedded font
    (see resolve_font) -> for all-ASCII text PyMuPDF's built-in Helvetica
    (zero-dependency, proportional digits, identical on every platform) ->
    a real CJK font file on this machine -> MuPDF's built-in CJK font, which
    renders digits full-width and therefore warns.
    """
    import pymupdf

    if explicit:
        if not Path(explicit).is_file():
            from pdf_tools.common import PdfToolsError

            raise PdfToolsError("InputNotFound", f"font_file not found: {explicit}")
        return pymupdf.Font(fontfile=explicit), "explicit", explicit
    cjk = find_cjk_font()
    if cjk:
        return pymupdf.Font(fontfile=cjk), "platform", cjk
    # Not a warning yet: an all-ASCII replacement never uses this font (resolve_font
    # picks the built-in Helvetica first). warn_fullwidth_fallback() fires only when
    # a hit was actually drawn with it.
    return pymupdf.Font("china-s"), "builtin", None


def warn_fullwidth_fallback(report, source: str) -> None:
    """Warn once per command if any replacement was drawn with the china-s fallback."""
    if source != "builtin":
        return
    if any(w.get("code") == "FONT_FALLBACK_FULLWIDTH" for w in report.warnings):
        return
    report.warn(
        "FONT_FALLBACK_FULLWIDTH",
        "no real CJK font file found on this machine; non-ASCII replacements were drawn with the "
        "built-in CJK fallback, which renders digits full-width (install fonts-noto-cjk or pass font_file)",
    )


def _extract_embedded(doc, xref: int, cache: dict, tmp_files: list[Path]):
    if xref in cache:
        return cache[xref]
    font = None
    try:
        import pymupdf

        _name, ext, _subtype, buf = doc.extract_font(xref)
        if buf and ext in ("ttf", "otf", "ttc"):
            fd, tmp = tempfile.mkstemp(suffix=f".{ext}")
            import os

            with os.fdopen(fd, "wb") as fh:
                fh.write(buf)
            tmp_files.append(Path(tmp))
            font = pymupdf.Font(fontfile=tmp)
    except Exception:  # noqa: BLE001 - any failure just means "not reusable"
        font = None
    cache[xref] = font
    return font


def resolve_font(
    doc, page, span_font: str, text: str, *, platform, cache: dict, tmp_files: list[Path]
) -> tuple:
    """(Font, source): the matched span's embedded font if its cmap has every
    glyph (subsets usually do not — Phase 0 §7.3), else the platform choice
    (Helvetica for ASCII, a CJK file otherwise)."""
    import pymupdf

    wanted = span_font.split("+")[-1].split()[0]
    try:
        for row in page.get_fonts(full=True):
            xref, basefont = row[0], str(row[3]).split("+")[-1].split()[0]
            if xref <= 0 or basefont != wanted:
                continue
            font = _extract_embedded(doc, xref, cache, tmp_files)
            if font is not None and all(font.has_glyph(ord(c)) or c.isspace() for c in text):
                return font, "embedded"
    except Exception:  # noqa: BLE001
        pass
    if text.isascii() and platform[1] != "explicit":
        return pymupdf.Font("helv"), "builtin-helv"
    return platform[0], platform[1]


def line_bbox_for(spans: list[tuple[dict, tuple]], span: dict):
    return next(lb for s, lb in spans if s is span)


def crop_line(page, line_bbox, out: Path) -> str:
    """Crop the WHOLE line the hit sits on, so the model can see both neighbours."""
    import pymupdf

    clip = pymupdf.Rect(*line_bbox)
    clip = pymupdf.Rect(clip.x0 - 6, clip.y0 - 4, clip.x1 + 6, clip.y1 + 4) & page.rect
    page.get_pixmap(clip=clip, dpi=150).save(str(out))
    return str(out)
