"""`metadata`: edit document information fields (old -> new reported).

Content edits and metadata edits are separate commands on purpose (report
§7.6): replace-text never touches CreationDate/ModDate, and this command
never touches page content.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pdf_tools.common import (
    Report,
    SpecInvalidError,
    check_gates,
    inspect_gates,
    need,
    open_reader,
    resolve_output,
)

# spec key -> PDF Info key
FIELDS = {
    "title": "/Title",
    "author": "/Author",
    "subject": "/Subject",
    "keywords": "/Keywords",
    "creator": "/Creator",
    "producer": "/Producer",
    "creationDate": "/CreationDate",
    "modDate": "/ModDate",
}


def run(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    changes_spec = need(spec, "set", dict)
    unknown = [k for k in changes_spec if k not in FIELDS]
    if unknown:
        raise SpecInvalidError(f"unknown metadata key(s) {unknown}; allowed: {sorted(FIELDS)}")
    for k, v in changes_spec.items():
        if v is not None and not isinstance(v, str):
            raise SpecInvalidError(f"metadata value for {k!r} must be a string or null")

    info = reader.metadata or {}
    changes = {
        k: {"old": str(info[FIELDS[k]]) if FIELDS[k] in info else None, "new": v}
        for k, v in changes_spec.items()
    }
    if args.dry_run:
        report.details = {"changes": changes, "dry_run": True}
        return 0

    out = resolve_output(src, spec.get("output"), "-meta")
    writer = PdfWriter(clone_from=reader)
    # `writer.metadata` returns a fresh DocumentInformation on every access, so
    # edits go through the setter: copy, mutate, assign back.
    merged: dict = dict(writer.metadata or {})
    for k, v in changes_spec.items():
        if v is None:
            merged.pop(FIELDS[k], None)
        else:
            merged[FIELDS[k]] = v
    if merged:
        writer.metadata = merged
    else:
        writer.metadata = None
    with out.open("wb") as fh:
        writer.write(fh)
    report.file(src, out=out)
    report.details = {"changes": changes}
    try:
        has_xmp = reader.xmp_metadata is not None
    except Exception:  # noqa: BLE001
        has_xmp = False
    if has_xmp:
        report.warn(
            "XMP_NOT_UPDATED",
            "the document also carries an XMP metadata stream, which still holds the OLD values; "
            "strip it (sanitize) or edit it separately if the old values must not survive",
        )
    return 0
