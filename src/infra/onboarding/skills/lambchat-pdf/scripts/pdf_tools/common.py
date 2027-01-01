"""Shared plumbing for pdf_tools: JSON report, gates, page ranges, lazy imports.

Every subcommand builds a :class:`Report`, prints it as JSON on stdout and
exits 0 (success / success_with_warnings) or 1 (error). Usage errors exit 2.
Nothing here imports a PDF library at module level: subcommands pull in the
tier they need via :func:`require`, so a missing optional tier is a clean,
explainable error instead of a traceback.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

# Error codes: iLoveAPI file/task vocabulary + this project's gate codes
# (research report §7.6). Kept as plain strings so the CLI contract is obvious.
WRONG_PASSWORD = "WrongPassword"
DAMAGED_FILE = "DamagedFile"
OUT_OF_RANGE = "OutOfRange"
NON_CONFORMANT = "NonConformant"


class PdfToolsError(Exception):
    """Typed failure; `code` lands in the JSON report, `message` is English.

    exit_code 2 marks a problem with the request itself (usage / spec) that the
    model must fix before retrying; 1 is everything else.
    """

    def __init__(
        self, code: str, message: str, *, file_status: str | None = None, exit_code: int = 1
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.file_status = file_status
        self.exit_code = exit_code


class SpecInvalidError(PdfToolsError):
    def __init__(self, message: str):
        super().__init__("SpecInvalid", message, exit_code=2)


class OutOfRangeError(PdfToolsError):
    def __init__(self, message: str):
        super().__init__(OUT_OF_RANGE, message, file_status=OUT_OF_RANGE)


class UsageError(PdfToolsError):
    def __init__(self, message: str):
        super().__init__("UsageError", message, exit_code=2)


class Report:
    """The one output shape every subcommand emits."""

    def __init__(self, command: str):
        self.command = command
        self.status = "success"
        self.files: list[dict[str, Any]] = []
        self.warnings: list[dict[str, str]] = []
        self.details: dict[str, Any] = {}
        self.error: dict[str, str] | None = None
        self.exit_code = 0

    def file(self, path: str | Path, status: str = "FileSuccess", out: str | Path | None = None):
        self.files.append(
            {"in": str(path), "out": str(out) if out is not None else None, "status": status}
        )
        return self.files[-1]

    def warn(self, code: str, message: str):
        if self.status == "success":
            self.status = "success_with_warnings"
        self.warnings.append({"code": code, "message": message})

    def fail(self, code: str, message: str, *, exit_code: int = 1):
        self.status = "error"
        self.error = {"code": code, "message": message}
        self.exit_code = exit_code
        return self

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "command": self.command,
            "files": self.files,
            "warnings": self.warnings,
            "details": self.details,
        }
        if self.error is not None:
            out["error"] = self.error
        return out


# ------------------------------------------------------------------- pylibs


def pylibs_dir() -> Path | None:
    """Where `setup` installs wheels: $LAMBCHAT_SHARED/pylibs, overridable."""
    env = os.environ.get("PDF_TOOLS_PYLIBS")
    if env:
        return Path(env)
    shared = os.environ.get("LAMBCHAT_SHARED")
    return Path(shared) / "pylibs" if shared else None


def add_pylibs_to_syspath() -> Path | None:
    """Put the bootstrap target first on sys.path so `setup`-installed wheels win."""
    d = pylibs_dir()
    if d is not None and d.is_dir() and str(d) not in sys.path:
        sys.path.insert(0, str(d))
    return d


# ------------------------------------------------------------ lazy imports

# tier -> the distribution names (importable module names) it must provide
TIERS = {
    "core": ("pypdf", "pypdfium2"),
    "pikepdf": ("pikepdf",),
    "reportlab": ("reportlab",),
    "fonttools": ("fontTools",),
    "pymupdf": ("pymupdf",),
}


def setup_command(tier: str) -> str:
    """The `setup` invocation for this very install, runnable from any cwd.

    Uses the entry script's absolute path (works for both the `-m` and the
    script form) so the model can paste it as-is; `python3 -m pdf_tools` would
    only work from inside `scripts/`.
    """
    entry = Path(__file__).resolve().parent / "__main__.py"  # common.py sits next to it
    return f'python3 "{entry}" setup --tiers {tier}'


def require(tier: str) -> None:
    """Raise L0/L1Unavailable with the exact `setup` command to run, or return."""
    import importlib.util

    missing = [m for m in TIERS[tier] if importlib.util.find_spec(m) is None]
    if not missing:
        return
    level = "L1" if tier == "pymupdf" else "L0"
    raise PdfToolsError(
        f"{level}Unavailable",
        f"missing module(s) {missing} for tier '{tier}'; run: {setup_command(tier)}",
    )


# ------------------------------------------------------------- page ranges


def parse_pages(expr: str | list[int] | int | None, total: int) -> list[int]:
    """iLoveAPI page-range syntax -> 1-based page numbers (deduped, ordered).

    `all` / None, `1,3,4-9`, `3-end`, `-2-end` (negative = from the end),
    `9-5` (reversed bounds are normalised). An int or list of ints passes
    through. Strict: any bound outside 1..total is OutOfRangeError — "to the end"
    is spelled `3-end`, a range that runs past the last page is a mistake the
    model should hear about, not something to clamp silently.
    """
    if expr is None:
        return list(range(1, total + 1))
    if isinstance(expr, int):
        expr = [expr]
    if isinstance(expr, list):
        if not all(isinstance(p, int) and not isinstance(p, bool) for p in expr):
            raise SpecInvalidError(f"page list must contain integers: {expr!r}")
        return _dedupe([_check_in_range(p, total) for p in expr])
    if not isinstance(expr, str):
        raise SpecInvalidError(f"page range must be a string, int or list: {expr!r}")
    text = expr.strip()
    if text in ("", "all", "All"):
        if text == "":
            raise SpecInvalidError("page range is empty")
        return list(range(1, total + 1))

    def bound(tok: str, *, allow_end: bool) -> int:
        if tok in ("end", "END"):
            if not allow_end:
                raise SpecInvalidError("'end' is only valid as the upper bound of a range")
            return total
        neg = tok.startswith("-") and tok[1:].isdigit()
        if neg or tok.isdigit():
            n = int(tok)
            if n == 0:
                raise SpecInvalidError("page numbers are 1-based; 0 is not a page")
            return total + n + 1 if neg else n
        raise SpecInvalidError(f"not a page number: {tok!r}")

    pages: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if "-" in part[1:]:  # a range (a leading '-' is a negative bound, not a separator)
            lo_s, hi_s = part[: part.rfind("-")], part[part.rfind("-") + 1 :]
            lo, hi = bound(lo_s, allow_end=False), bound(hi_s, allow_end=True)
            lo, hi = min(lo, hi), max(lo, hi)
            pages.extend(range(lo, hi + 1))
        else:
            pages.append(bound(part, allow_end=False))
    for p in pages:
        if p < 1 or p > total:
            raise OutOfRangeError(f"page {p} is outside 1..{total}")
    return _dedupe(pages)


def _check_in_range(p: int, total: int) -> int:
    if p < 1 or p > total:
        raise OutOfRangeError(f"page {p} is outside 1..{total}")
    return p


def _dedupe(pages: list[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for p in pages:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


# ------------------------------------------------------------------ gates


def inspect_gates(reader) -> dict[str, Any]:
    """Encryption / permission / signature / DocMDP facts from a decrypted pypdf reader.

    Verified in Phase 0 (report §7.6.1): pypdf exposes permission bits for
    AES-256 files; DocMDP is only visible through /Perms.
    """
    from pypdf.constants import UserAccessPermissions as U

    encrypted = bool(reader.is_encrypted)
    bits: dict[str, bool] = {}
    if encrypted:
        perms = getattr(reader, "user_access_permissions", None)
        if perms is not None:
            bits = {
                "print": bool(perms & U.PRINT),
                "modify": bool(perms & U.MODIFY),
                "extract": bool(perms & U.EXTRACT),
                "annotate": bool(perms & U.ADD_OR_MODIFY),
            }
    restricted = bool(bits) and not (bits["modify"] and bits["extract"])
    signed = False
    try:
        fields = reader.get_fields() or {}
        signed = any(str(f.get("/FT")) == "/Sig" for f in fields.values())
    except Exception:  # noqa: BLE001 - malformed AcroForm must not break info
        signed = False
    certified = False
    try:
        root = reader.trailer["/Root"]
        perms = root.get("/Perms")
        perms = perms.get_object() if perms is not None else None
        certified = perms is not None and "/DocMDP" in perms
    except Exception:  # noqa: BLE001
        certified = False
    return {
        "encrypted": encrypted,
        "needs_password": False,
        "restricted": restricted,
        "restricted_bits": bits,
        "signed": signed,
        "certified": certified,
    }


def resolve_password(
    password_env: str | None, password_file: str | None, password: str | None
) -> str | None:
    """Priority: --password-env > --password-file > --password. Never logged."""
    if password_env:
        if password_env not in os.environ:
            raise UsageError(f"environment variable {password_env!r} is not set")
        return os.environ[password_env]
    if password_file:
        p = Path(password_file)
        if not p.is_file():
            raise PdfToolsError("InputNotFound", f"password file not found: {password_file}")
        return p.read_text(encoding="utf-8").strip()
    return password


def check_gates(report: Report, gates: dict[str, Any], args) -> None:
    """Gate policy for every command whose output carries the document (§7.6).

    `info` is the only purely read-only command and does not call this. For
    the rest: restricted -> refuse without --allow-restricted; signed or
    DocMDP-certified -> refuse without --allow-signed. With the flag the
    operation proceeds and the report says what was lost.
    """
    if gates["restricted"]:
        if not getattr(args, "allow_restricted", False):
            raise PdfToolsError(
                "RESTRICTED_DOCUMENT",
                "file carries permission restrictions (no modify / no extract); tell the user the "
                "output will not keep them, then pass --allow-restricted",
            )
        report.warn(
            "PERMISSIONS_DROPPED",
            "permission restrictions were not carried over to the output",
        )
    if gates["signed"] or gates["certified"]:
        if not getattr(args, "allow_signed", False):
            raise PdfToolsError(
                "SIGNED_DOCUMENT",
                "file has a signature field / is DocMDP-certified; any rewrite invalidates it. "
                "Tell the user, then pass --allow-signed",
            )
        report.warn(
            "SIGNATURE_INVALIDATED",
            "the digital signature no longer validates; re-sign from the source file if needed",
        )


def open_reader(path: Path, password: str | None):
    """Open with pypdf; decrypt if needed. Typed errors, never a bare traceback."""
    require("core")
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    if not path.is_file():
        raise PdfToolsError("InputNotFound", f"input not found: {path}")
    try:
        reader = PdfReader(str(path))
    except PdfReadError as e:
        raise PdfToolsError(
            DAMAGED_FILE, f"cannot parse {path.name}: {e}", file_status=DAMAGED_FILE
        ) from e
    except Exception as e:  # noqa: BLE001 - pypdf raises several parser types
        raise PdfToolsError(
            DAMAGED_FILE, f"cannot parse {path.name}: {e}", file_status=DAMAGED_FILE
        ) from e
    if reader.is_encrypted:
        status = reader.decrypt(password or "")
        if status == 0:
            if password:
                raise PdfToolsError(WRONG_PASSWORD, "wrong password", file_status=WRONG_PASSWORD)
            raise PdfToolsError(
                "PasswordRequired",
                "password required: pass --password-env",
                file_status=WRONG_PASSWORD,
            )
    return reader


def resolve_output(
    src: Path,
    out: str | Path | None,
    suffix: str,
    out_dir: Path | None = None,
    *,
    forbidden: list[Path] | None = None,
    suffix_override: str | None = None,
) -> Path:
    """Default output next to the input with a suffix; refuse to overwrite any input."""
    if out is None:
        ext = suffix_override or src.suffix
        target = src.with_name(f"{src.stem}{suffix}{ext}")
    else:
        target = Path(out)
        if not target.is_absolute():
            target = (out_dir or src.parent) / target
    protected = [src, *(forbidden or [])]
    for p in protected:
        try:
            if target.resolve() == p.resolve():
                raise PdfToolsError("OverwriteRefused", "output must not be one of the input files")
        except OSError:
            continue
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


# Spec keys that name a file system path. Relative values are anchored to the
# session workspace (see anchor) so the model can write "contract.pdf" for an
# upload and get the output next to it — where artifact delivery looks.
_PATH_KEYS = ("input", "output", "image", "merge_after", "font_file", "password_file")
_PATH_LIST_KEYS = ("inputs", "images")


def anchor(value: Any) -> Any:
    """Resolve a relative path against $LAMBCHAT_WORKSPACE when the sandbox
    provides it (both cloud and local daemon inject it), else leave it
    cwd-relative. Absolute paths pass through untouched."""
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        return value
    workspace = os.environ.get("LAMBCHAT_WORKSPACE")
    return str(Path(workspace) / value) if workspace else value


def _anchor_spec(data: dict[str, Any]) -> None:
    for key in _PATH_KEYS:
        if key in data:
            data[key] = anchor(data[key])
    for key in _PATH_LIST_KEYS:
        if isinstance(data.get(key), list):
            data[key] = [anchor(v) for v in data[key]]


def load_spec(path: str | None, inline: dict[str, Any] | None = None) -> dict[str, Any]:
    if path is None and not inline:
        raise UsageError("--spec FILE is required")
    data: dict[str, Any] = {}
    if path is not None:
        p = Path(path)
        if not p.is_file():
            raise PdfToolsError("InputNotFound", f"spec file not found: {path}")
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise SpecInvalidError(f"spec is not valid JSON: {e}") from e
        if not isinstance(data, dict):
            raise SpecInvalidError("spec must be a JSON object")
    data.update({k: v for k, v in (inline or {}).items() if v is not None})
    _anchor_spec(data)
    return data


def need(spec: dict[str, Any], key: str, *types: type) -> Any:
    if key not in spec:
        raise SpecInvalidError(f"spec is missing required key {key!r}")
    v = spec[key]
    if types and not isinstance(v, types):
        raise SpecInvalidError(f"spec key {key!r} has the wrong type")
    return v


def emit(report: Report) -> int:
    sys.stdout.write(json.dumps(report.to_dict(), ensure_ascii=False, indent=1) + "\n")
    sys.stdout.flush()
    return report.exit_code
