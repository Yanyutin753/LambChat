"""`protect`: AES-256 encryption with a user password.

The new password follows the same priority as input passwords
(env > file > literal) but comes from the SPEC (`user_password_env`, ...),
because it is not the --password of the CLI (which opens the input).
Permission bits are only a convention: anyone with the owner password — or a
tool that ignores the bits — can drop them. The report says so.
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
    resolve_password,
)

ALLOW_KEYS = ("print", "modify", "extract", "annotate")


def _spec_password(spec: dict[str, Any], role: str) -> str | None:
    for suffix in ("env", "file"):
        v = spec.get(f"{role}_password_{suffix}")
        if v:
            return (
                resolve_password(v, None, None)
                if suffix == "env"
                else resolve_password(None, v, None)
            )
    v = spec.get(f"{role}_password")
    return v if v else None


def run(spec: dict[str, Any], args, report: Report, *, password: str | None = None) -> int:
    from pypdf import PdfWriter
    from pypdf.constants import UserAccessPermissions
    from pypdf.constants import UserAccessPermissions as U

    src = Path(need(spec, "input", str))
    reader = open_reader(src, password)
    check_gates(report, inspect_gates(reader), args)
    user_pw = _spec_password(spec, "user")
    if not user_pw:
        raise SpecInvalidError(
            "protect needs a new password: user_password_env NAME (preferred), user_password_file PATH or user_password"
        )
    owner_pw = _spec_password(spec, "owner") or user_pw
    allow = spec.get("allow", {}) or {}
    unknown = [k for k in allow if k not in ALLOW_KEYS]
    if unknown:
        raise SpecInvalidError(f"unknown permission(s) {unknown}; allowed: {ALLOW_KEYS}")
    # Start from pypdf's default (every bit set) and clear what `allow` denies.
    # The same bits are what `info` reads back (inspect_gates), so the two agree.
    flag = UserAccessPermissions.all()
    if allow.get("print", True) is False:
        flag &= ~U.PRINT
    if allow.get("annotate", True) is False:
        flag &= ~U.ADD_OR_MODIFY
    if allow.get("extract", True) is False:
        flag &= ~U.EXTRACT
    if allow.get("modify", True) is False:
        flag &= ~U.MODIFY

    algo = "AES-256" if spec.get("aes256", True) else "RC4-128"
    perms_out = {k: bool(allow.get(k, True)) for k in ALLOW_KEYS}
    if args.dry_run:
        report.details = {"encryption": algo, "permissions": perms_out, "dry_run": True}
        return 0

    out = resolve_output(src, spec.get("output"), "-protected")
    writer = PdfWriter(clone_from=reader)
    writer.encrypt(
        user_password=user_pw, owner_password=owner_pw, permissions_flag=flag, algorithm=algo
    )
    with out.open("wb") as fh:
        writer.write(fh)
    report.file(src, out=out)
    report.details = {"encryption": algo, "permissions": perms_out}
    report.warn(
        "PERMISSIONS_ARE_CONVENTION",
        "permission bits are only a convention enforced by compliant viewers; the owner password can always remove them",
    )
    return 0
