"""`compress`: lossless, structural compression with pikepdf (qpdf).

Three levels follow iLoveAPI's names but Phase 1 is honest about what is
lossless: object streams, stream (re)compression and content-stream
normalisation. `extreme` — image downsampling — would need Ghostscript
(AGPL, not shipped) or a decoder pass; the report says so instead of
pretending.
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
    require,
    resolve_output,
)

LEVELS = ("low", "recommended", "extreme")


def run(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    import pikepdf

    require("pikepdf")
    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    level = spec.get("level", "recommended")
    if level not in LEVELS:
        raise SpecInvalidError(f"level must be one of {LEVELS}")
    before = src.stat().st_size
    if args.dry_run:
        report.details = {
            "level": level,
            "method": "structural",
            "before_bytes": before,
            "dry_run": True,
        }
        return 0

    out = resolve_output(src, spec.get("output"), "-compressed")
    aggressive = level in ("recommended", "extreme")
    with pikepdf.open(src, password=password or "") as pdf:
        pdf.save(
            out,
            compress_streams=True,
            recompress_flate=aggressive,
            object_stream_mode=(
                pikepdf.ObjectStreamMode.generate
                if aggressive
                else pikepdf.ObjectStreamMode.preserve
            ),
            normalize_content=aggressive,
        )
    after = out.stat().st_size
    report.file(src, out=out)
    report.details = {
        "level": level,
        "method": "structural",
        "before_bytes": before,
        "after_bytes": after,
        "saved_percent": round((1 - after / before) * 100, 1) if before else 0.0,
    }
    if level == "extreme":
        report.warn(
            "LOSSY_COMPRESSION_UNAVAILABLE",
            "'extreme' would downsample images; only lossless structural compression was applied",
        )
    if after >= before:
        report.warn("NO_GAIN", "the input was already compressed; output is not smaller")
    return 0
