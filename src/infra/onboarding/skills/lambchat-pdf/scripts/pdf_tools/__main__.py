"""CLI entry.

Two ways to start it, both ending in the same place:

    python3 -m pdf_tools <command> [--spec spec.json] [gate flags]        # cwd/PYTHONPATH has the package
    python3 <path>/pdf_tools/__main__.py <command> [--spec spec.json] …   # any cwd (script form)

The script form is what the skill tells the model to use: it needs no `cd`
and no PYTHONPATH, so the command runs from the session workspace, where
uploads land and where artifact delivery looks for new files.

Exit codes: 0 success / success_with_warnings, 1 error, 2 usage/spec error.
The three gate flags are deliberately separate CLI flags (not spec keys) so
they show up in the tool-call arguments as an audit trail (report §7.6).
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

if not __package__:  # script form: make the package importable from any cwd
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pdf_tools.common import (  # noqa: E402
    PdfToolsError,
    Report,
    UsageError,
    add_pylibs_to_syspath,
    anchor,
    emit,
    load_spec,
    resolve_password,
)

# command -> module exposing run(spec, args, report, password=...) -> int.
# One entry point module per group; names follow iLovePDF's tool vocabulary.
COMMANDS: dict[str, str] = {
    "setup": "pdf_tools.setup",
    "info": "pdf_tools.core.info",
    "merge": "pdf_tools.core.structure:merge",
    "split": "pdf_tools.core.structure:split",
    "rotate": "pdf_tools.core.structure:rotate",
    "organize": "pdf_tools.core.structure:organize",
    "crop": "pdf_tools.core.structure:crop",
    "metadata": "pdf_tools.core.metadata",
    "protect": "pdf_tools.core.protect",
    "pagenumber": "pdf_tools.core.overlay:pagenumber",
    "watermark": "pdf_tools.core.overlay:watermark",
    "pdf-to-jpg": "pdf_tools.core.images:pdf_to_jpg",
    "image-to-pdf": "pdf_tools.core.images:image_to_pdf",
    "compress": "pdf_tools.core.compress",
    "compare": "pdf_tools.core.compare",
    "replace-text": "pdf_tools.fitz_ops.replace_text",
    "redact": "pdf_tools.fitz_ops.redact",
}


def _load(entry: str):
    """'pkg.mod' -> module.run   |   'pkg.mod:func' -> that function."""
    modname, _, func = entry.partition(":")
    module = importlib.import_module(modname)
    return getattr(module, func) if func else module.run


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # noqa: D401 - argparse contract
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    p = _Parser(prog="pdf_tools", description="Deterministic PDF operations. JSON in, JSON out.")
    p.add_argument("command", choices=sorted(COMMANDS))
    p.add_argument("--spec", help="JSON spec file (see REFERENCE.md)")
    p.add_argument("--out", help="override the spec's output path")
    g = p.add_argument_group("password", "priority: env > file > literal; never echoed")
    g.add_argument("--password-env", metavar="NAME")
    g.add_argument("--password-file", metavar="PATH")
    g.add_argument("--password", metavar="STR")
    p.add_argument(
        "--allow-signed",
        action="store_true",
        help="rewrite a signed / DocMDP-certified file (invalidates the signature)",
    )
    p.add_argument(
        "--allow-restricted",
        action="store_true",
        help="rewrite a permission-restricted file (drops the restrictions)",
    )
    p.add_argument("--dry-run", action="store_true", help="list what would change; write nothing")
    p.add_argument(
        "--confirm", metavar="TOKEN", help="redact: the confirmation token from --dry-run"
    )
    p.add_argument(
        "--purge-residuals",
        action="store_true",
        help="redact: also delete matching bookmarks / annotations / metadata values",
    )
    p.add_argument("--target", help="setup: wheel target dir (default $LAMBCHAT_SHARED/pylibs)")
    p.add_argument("--tiers", help="setup: comma list of core,pikepdf,reportlab,fonttools,pymupdf")
    p.add_argument(
        "--budget", type=float, help="setup: seconds per invocation before yielding (default 90)"
    )
    return p


def main(argv: list[str] | None = None) -> int:
    add_pylibs_to_syspath()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except UsageError as e:
        return emit(Report("?").fail(e.code, e.message, exit_code=2))

    report = Report(args.command)
    try:
        run = _load(COMMANDS[args.command])
        if args.command == "setup":
            report.exit_code = run(args, report)
        else:
            password = resolve_password(
                args.password_env, anchor(args.password_file), args.password
            )
            spec = load_spec(anchor(args.spec))
            if args.out:
                spec["output"] = anchor(args.out)
            report.exit_code = run(spec, args, report, password=password)
    except PdfToolsError as e:
        report.fail(e.code, e.message, exit_code=e.exit_code)
    except Exception as e:  # noqa: BLE001 - the model reads JSON, not tracebacks
        report.fail("InternalError", f"{type(e).__name__}: {e}")
    return emit(report)


if __name__ == "__main__":
    sys.exit(main())
