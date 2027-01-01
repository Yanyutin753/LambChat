---
name: lambchat-pdf
description: "Merge, split, protect, redact and edit text in existing PDF files with checked outputs."
tags: [starter, documents, pdf]
---

# PDF assistant

Use for ANY change to an existing PDF: merge, split, rotate, organize, crop, page numbers, watermark, metadata, protect, compress, compare, image conversion, replace text, redact. Do not write ad-hoc pypdf / PyMuPDF code for these — run the deterministic CLI: one `execute` per step, JSON in, JSON out.

## Setup (once per sandbox)

1. Transfer this skill's `scripts/` directory: `transfer_path` `/skills/lambchat-pdf/scripts` → `/workspace/.shared/lambchat-pdf/` (persists across sessions; `ls` first to reuse). `/skills/` is virtual, not a shell path.
2. Run `python3 "$LAMBCHAT_SHARED/lambchat-pdf/scripts/pdf_tools/__main__.py" setup` (cmd.exe: `%LAMBCHAT_SHARED%`). Before the FIRST run tell the user: components of roughly 13–134 MB will be downloaded into the sandbox's shared directory and this may take a few minutes. Wheels install in tiers into `$LAMBCHAT_SHARED/pylibs`. Each run stops at a time budget (90 s on the local daemon, 13 min on cloud sandboxes) to stay under the exec limit; if the report says `complete: false`, run `setup` again — it resumes where it stopped. Install only what the task needs with `--tiers`: `core` (≈13 MB: info, merge, split, rotate, organize, crop, metadata, protect), `pikepdf` (≈+40 MB: compress, compare, pdf-to-jpg), `reportlab` (≈+9 MB: pagenumber, watermark, image-to-pdf), `fonttools` (≈+20 MB), `pymupdf` (≈+51 MB: replace-text, redact).
3. Every command: `python3 "$LAMBCHAT_SHARED/lambchat-pdf/scripts/pdf_tools/__main__.py" <command> --spec spec.json` — no `cd`, no `PYTHONPATH`; run it as-is from the session workspace. Write the spec with `write_file` first — a fresh file name per command (`merge-spec.json`, `redact-spec.json`, …): re-writing a spec that an earlier command already ran reads back as `file_conflict`, and the cost is an extra read. Always check the write result before running. Paths in the spec and `--spec` are relative to the session workspace (`$LAMBCHAT_WORKSPACE`), where uploads land; keep outputs there too so they can be delivered. The JSON report goes to stdout: exit 0 = done (read `warnings`), 1 = error (`error.code`), 2 = fix the spec (`SpecInvalid` / `UsageError`).

## Rules

1. Run `info` before changing anything. `pages`, `has_text_layer`, `gates` (encrypted / restricted / signed / certified) and metadata decide the route: no text layer means a scan — OCR is NOT available here, say so; `needs_password` means ask the user; `restricted` / `signed` means rule 3.
2. Never overwrite the input. Output defaults next to the input (or `output` in the spec); the CLI refuses `output == input`. Multi-file results come back as a zip.
3. Gate flags are deliberate. `--allow-restricted` drops the permission bits from the output; `--allow-signed` invalidates the signature. Pass them only after telling the user exactly what is lost and getting a confirmation. The report then carries `PERMISSIONS_DROPPED` / `SIGNATURE_INVALIDATED`.
4. Redact is two steps. `redact --dry-run` lists every hit with a crop and a `confirmation` token; show the user, then run `redact --confirm <token>`. Never redact by drawing a box: watermark / overlays keep the text (`OVERLAY_NOT_REDACTION`).
5. `replace-text` is for short in-place swaps (dates, names, amounts). `find` must match the text exactly. The report lists every change with a whole-line crop image: look at the crops, do not re-render the page. For re-layout or long rewrites, rebuild the document instead.
6. Passwords: `--password-env NAME` > `--password-file PATH` > `--password STR`; never write a password into the spec or echo it. Prefer the user's environment-variables feature.
7. Report facts, not claims. `warnings` are part of the result (`NO_TEXT_LAYER`, `XMP_NOT_UPDATED`, `CROP_IS_A_BOX`, `LOSSY_COMPRESSION_UNAVAILABLE`, …). Link the actual output file.

## Commands

`info` · `merge` · `split` · `rotate` · `organize` · `crop` · `pagenumber` · `watermark` · `metadata` · `protect` · `compress` · `compare` · `pdf-to-jpg` · `image-to-pdf` · `replace-text` (pymupdf) · `redact` (pymupdf). Parameters: read `REFERENCE.md`.

Not provided on purpose: a standalone unlock (dropping restrictions on its own), signing, Office↔PDF conversion, OCR.

## Languages

Respond in the user's language.
- en: Merge, split, protect, redact and edit text in existing PDF files with checked outputs.
- zh: 合并、拆分、加密、涂黑并修改现有 PDF 文件中的文字，检查实际输出。
- ja: 既存のPDFを結合・分割・保護・塗りつぶし（ redaction ）、文中の文字を置き換えて出力を確認します。
- ko: 기존 PDF를 병합·분할·보호·블랙아웃하고 텍스트를 바꾸어 결과를 확인합니다.
- ru: Объединение, разделение, защита, редактирование текста в существующих PDF с проверкой результата.
