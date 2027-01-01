"""Page-level structural operations that pypdf does on its own.

merge, split, rotate, organize, crop. Each is one deterministic `execute`
call; the agent chains them on disk for free (iLoveAPI's /task/next idea).
"""

from __future__ import annotations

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
    resolve_output,
    resolve_password,
)


def _open_gated(spec: dict[str, Any], args, report: Report, password: str | None):
    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    return src, reader


def _write(writer, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as fh:
        writer.write(fh)


def _dry_run(args, report: Report, details: dict[str, Any]) -> int:
    report.details = {**details, "dry_run": True}
    return 0


# ------------------------------------------------------------------- merge


def merge(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    inputs = need(spec, "inputs", list)
    if not inputs or not all(isinstance(p, str) for p in inputs):
        raise SpecInvalidError("'inputs' must be a non-empty list of paths")
    out = resolve_output(
        Path(inputs[0]), spec.get("output"), "-merged", forbidden=[Path(p) for p in inputs]
    )
    per_pw = spec.get("passwords", {}) or {}
    per_env = spec.get("password_envs", {}) or {}

    def _lookup(table: dict, i: int, path: str) -> str | None:
        """Per-file keys may be the 1-based position or the file name."""
        p = Path(path)
        for key in (str(i), p.name, p.stem, path):
            if key in table:
                return table[key]
        return None

    writer = PdfWriter()
    for i, path in enumerate(inputs, 1):
        pw = password
        env_name = _lookup(per_env, i, path)
        if env_name:
            pw = resolve_password(env_name, None, None)
        elif _lookup(per_pw, i, path) is not None:
            pw = _lookup(per_pw, i, path)
        try:
            reader = open_reader(Path(path), pw)
        except PdfToolsError as e:
            report.file(path, e.file_status or "UnknownError", out=out)
            raise
        for page in reader.pages:
            writer.add_page(page)
        report.file(path, out=out)
    if args.dry_run:
        return _dry_run(args, report, {"pages": len(writer.pages)})
    _write(writer, out)
    report.details = {"pages": len(writer.pages)}
    return 0


# ------------------------------------------------------------------- split


def _chunks(pages: list[int], size: int) -> list[list[int]]:
    return [pages[i : i + size] for i in range(0, len(pages), size)]


def _part_name(stem: str, part: list[int]) -> str:
    return f"{stem}-{part[0]}.pdf" if len(part) == 1 else f"{stem}-{part[0]}-{part[-1]}.pdf"


def split(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    src, reader = _open_gated(spec, args, report, password)
    n = len(reader.pages)
    mode = spec.get("mode", "ranges")
    all_pages = list(range(1, n + 1))

    if mode == "ranges":
        parts = [parse_pages(r, n) for r in need(spec, "ranges", list)]
        if not parts:
            raise SpecInvalidError("'ranges' must be a non-empty list")
    elif mode == "fixed_range":
        size = need(spec, "chunk_size", int)
        if size < 1:
            raise SpecInvalidError("'chunk_size' must be >= 1")
        parts = _chunks(all_pages, size)
    elif mode == "remove_pages":
        remove = parse_pages(spec.get("remove", spec.get("pages")), n)
        parts = [[p for p in all_pages if p not in set(remove)]]
    else:
        raise SpecInvalidError(
            f"unknown split mode {mode!r}; use ranges | fixed_range | remove_pages"
        )

    if mode == "remove_pages":
        out = resolve_output(src, spec.get("output"), "-trimmed")
        if args.dry_run:
            return _dry_run(args, report, {"removed": remove, "kept": parts[0]})
        writer = PdfWriter()
        for p in parts[0]:
            writer.add_page(reader.pages[p - 1])
        _write(writer, out)
        report.file(src, out=out)
        report.details = {"removed": remove, "kept": parts[0]}
        return 0

    out = resolve_output(src, spec.get("output"), "-split", suffix_override=".zip")
    names = [_part_name(src.stem, part) for part in parts]
    if args.dry_run:
        return _dry_run(args, report, {"outputs": names})
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for part, name in zip(parts, names, strict=True):
            writer = PdfWriter()
            for p in part:
                writer.add_page(reader.pages[p - 1])
            import io

            buf = io.BytesIO()
            writer.write(buf)
            zf.writestr(name, buf.getvalue())
    report.file(src, out=out)
    report.details = {"outputs": names}
    return 0


# ------------------------------------------------------------------ rotate


def rotate(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    src, reader = _open_gated(spec, args, report, password)
    n = len(reader.pages)
    pages = parse_pages(spec.get("pages"), n)
    angle = need(spec, "angle", int)
    if angle % 90 != 0:
        raise SpecInvalidError("'angle' must be a multiple of 90")
    angle = angle % 360
    if args.dry_run:
        return _dry_run(args, report, {"rotated": pages, "angle": angle})
    out = resolve_output(src, spec.get("output"), "-rotated")
    writer = PdfWriter(clone_from=reader)
    for p in pages:
        writer.pages[p - 1].rotate(angle)
    _write(writer, out)
    report.file(src, out=out)
    report.details = {"rotated": pages, "angle": angle}
    return 0


# ---------------------------------------------------------------- organize


def organize(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    src, reader = _open_gated(spec, args, report, password)
    n = len(reader.pages)
    order, delete = spec.get("order"), spec.get("delete")
    if order is not None and delete is not None:
        raise SpecInvalidError("give either 'order' or 'delete', not both")
    if order is not None:
        order = parse_pages(order, n)
        if sorted(order) != list(range(1, n + 1)):
            raise PdfToolsError(
                "NonConformant", f"'order' must list every page exactly once (1..{n})", exit_code=2
            )
        if args.dry_run:
            return _dry_run(args, report, {"order": order})
        writer = PdfWriter()
        for p in order:
            writer.add_page(reader.pages[p - 1])
        details = {"order": order}
    elif delete is not None:
        deleted = parse_pages(delete, n)
        keep = [p for p in range(1, n + 1) if p not in set(deleted)]
        if not keep:
            raise PdfToolsError(
                "NonConformant", "deleting every page leaves no document", exit_code=2
            )
        if args.dry_run:
            return _dry_run(args, report, {"deleted": deleted})
        writer = PdfWriter()
        for p in keep:
            writer.add_page(reader.pages[p - 1])
        details = {"deleted": deleted}
    else:
        raise SpecInvalidError(
            "organize needs 'order' (a permutation of all pages) or 'delete' (pages to drop)"
        )

    out = resolve_output(src, spec.get("output"), "-organized")
    _write(writer, out)
    report.file(src, out=out)
    report.details = details
    return 0


# -------------------------------------------------------------------- crop


def crop(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter

    src, reader = _open_gated(spec, args, report, password)
    n = len(reader.pages)
    pages = parse_pages(spec.get("pages"), n)
    box = need(spec, "box", list)
    if len(box) != 4 or not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in box
    ):
        raise SpecInvalidError(
            "'box' must be [x0, y0, x1, y1] numbers (PDF points, origin bottom-left)"
        )
    x0, y0, x1, y1 = (float(v) for v in box)
    if x1 <= x0 or y1 <= y0:
        raise SpecInvalidError("'box' must have x1 > x0 and y1 > y0")
    for p in pages:
        mb = reader.pages[p - 1].mediabox
        if (
            x0 < float(mb.left)
            or y0 < float(mb.bottom)
            or x1 > float(mb.right)
            or y1 > float(mb.top)
        ):
            raise PdfToolsError(
                "OutOfRange",
                f"box {box} is outside page {p} ({float(mb.width):.1f} x {float(mb.height):.1f})",
            )
    if args.dry_run:
        return _dry_run(args, report, {"cropped": pages, "box": box})
    out = resolve_output(src, spec.get("output"), "-cropped")
    writer = PdfWriter(clone_from=reader)
    for p in pages:
        page = writer.pages[p - 1]
        page.cropbox.lower_left = (x0, y0)
        page.cropbox.upper_right = (x1, y1)
    _write(writer, out)
    report.file(src, out=out)
    report.details = {"cropped": pages, "box": box}
    report.warn(
        "CROP_IS_A_BOX",
        "cropping only sets the visible box; the content outside it is still in the file "
        "(use redact to remove it for real)",
    )
    return 0
