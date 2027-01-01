"""`info`: the pre-flight every other command should be preceded by.

Reports page count and sizes, whether a text layer exists, the encryption /
permission / signature / DocMDP gates, and the document metadata. Read-only
operations are allowed on restricted files (report §7.6): the gate facts are
information, warnings only. A file that needs a password is REPORTED, not an
error — the model learns here that it must ask the user.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from pdf_tools.common import PdfToolsError, Report, inspect_gates, need, open_reader

# extract_text() over the first few pages is enough to tell text from scan
_TEXT_SAMPLE_PAGES = 5
_META_KEYS = {
    "title": "/Title",
    "author": "/Author",
    "subject": "/Subject",
    "creator": "/Creator",
    "producer": "/Producer",
    "creationDate": "/CreationDate",
    "modDate": "/ModDate",
}


def _gates_locked() -> dict[str, Any]:
    return {
        "encrypted": True,
        "needs_password": True,
        "restricted": None,
        "restricted_bits": None,
        "signed": None,
        "certified": None,
    }


def run(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    src = Path(need(spec, "input", str))
    try:
        reader = open_reader(src, password)
    except PdfToolsError as e:
        report.file(src, e.file_status or "UnknownError")
        if e.code == "PasswordRequired":
            report.details = {
                "pages": None,
                "page_sizes": None,
                "has_text_layer": None,
                "gates": _gates_locked(),
            }
            report.warn(
                "PASSWORD_REQUIRED",
                "file is open-password protected; ask the user and pass --password-env",
            )
            return 0
        raise

    pages = reader.pages
    gates = inspect_gates(reader)
    sample = pages[:_TEXT_SAMPLE_PAGES]
    text_chars = 0
    for p in sample:
        try:
            text_chars += len((p.extract_text() or "").strip())
        except Exception:  # noqa: BLE001 - a page we cannot text-mine still has a size
            text_chars += 0
    has_text = text_chars > 0

    meta_raw = reader.metadata or {}
    metadata = {k: (str(meta_raw[v]) if v in meta_raw else None) for k, v in _META_KEYS.items()}

    report.file(src)
    report.details = {
        "pages": len(pages),
        "page_sizes": [
            {"width": float(p.mediabox.width), "height": float(p.mediabox.height)} for p in pages
        ],
        "has_text_layer": has_text,
        "gates": gates,
        "metadata": metadata,
        "size_bytes": src.stat().st_size,
    }
    if not has_text:
        report.warn(
            "NO_TEXT_LAYER",
            "no text layer found: scanned/image-only PDF; OCR is required before text operations",
        )
    if gates["restricted"]:
        report.warn(
            "RESTRICTED_DOCUMENT",
            "permission bits forbid modify/extract; reading is allowed, rewriting needs --allow-restricted",
        )
    if gates["signed"] or gates["certified"]:
        report.warn(
            "SIGNED_DOCUMENT",
            "document carries a signature field / DocMDP certification; any rewrite invalidates it and needs --allow-signed",
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit("run via python -m pdf_tools info")
