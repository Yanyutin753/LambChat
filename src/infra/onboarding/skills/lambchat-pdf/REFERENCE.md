# pdf_tools reference

Deterministic PDF operations for the sandbox. JSON in (`--spec FILE`), JSON out (stdout). The script form runs from any directory — no `cd`, no `PYTHONPATH` (cmd.exe: `%LAMBCHAT_SHARED%`):

```
python3 "$LAMBCHAT_SHARED/lambchat-pdf/scripts/pdf_tools/__main__.py" <command> --spec spec.json
                      [--dry-run] [--allow-restricted] [--allow-signed]
                      [--password-env NAME | --password-file PATH | --password STR]
```

(Equivalent when the cwd holds the package: `python3 -m pdf_tools …`.) Every path in the spec and on the command line may be absolute, or relative — a relative path is resolved against the session workspace (`$LAMBCHAT_WORKSPACE`) when that variable is set, otherwise against the cwd. Keep outputs in the session workspace: that is where artifact delivery looks for new files. Use a fresh spec file name per command: the sandbox tracks file versions and refuses to overwrite an existing spec with stale knowledge (`file_conflict`) once a command has run in between.

## Report shape (every command)

```json
{
  "status": "success | success_with_warnings | error",
  "command": "merge",
  "files": [{"in": "...", "out": "...", "status": "FileSuccess | WrongPassword | DamagedFile | OutOfRange"}],
  "warnings": [{"code": "PERMISSIONS_DROPPED", "message": "..."}],
  "details": {},
  "error": {"code": "RESTRICTED_DOCUMENT", "message": "..."}
}
```

Exit codes: **0** done (always read `warnings`), **1** error (`error.code`), **2** the spec or flags are wrong (`SpecInvalid`, `UsageError`, `NonConformant`) — fix and retry. `--dry-run` validates everything, reports the plan under `details.dry_run: true`, writes nothing, exits 0.

Common spec keys: `input` (one path), `inputs` (list), `output` (optional; defaults next to the input with a suffix; the CLI refuses to overwrite an input), `pages` (iLoveAPI syntax, see below).

Page ranges: `all` (default), `1`, `3-9`, `3-end`, `-2-end` (last two pages), `1,3,4-9`, `9-5` (normalised). Strict: anything outside `1..N` is `OutOfRange` — "to the end" is `3-end`.

Password priority: `--password-env` > `--password-file` > `--password`. The password never appears in the report. Files that need a password are reported by `info` (`needs_password`) instead of failing.

Gates (every command except `info`): a permission-restricted file needs `--allow-restricted`; a signed or DocMDP-certified file needs `--allow-signed`. `info` only reports them.

## setup

Installs pinned wheels into `$LAMBCHAT_SHARED/pylibs` (override: `--target DIR`), one `pip install --no-deps` per wheel, resumable, no index hard-coded (pip's own config / `PIP_INDEX_URL` decides).

```
python3 "$LAMBCHAT_SHARED/lambchat-pdf/scripts/pdf_tools/__main__.py" setup [--target DIR] [--tiers core,pikepdf,reportlab,fonttools,pymupdf] [--budget SECONDS]
```

`details.tiers` reports every tier's `ok` / `missing`; `details.complete: false` + `details.remaining` means run `setup` again. Budget per invocation: 90 s on the local daemon (its exec timeout is 120 s), 780 s on cloud sandboxes (Cube/E2B wire: a command may run 15 min), so a full install fits one turn there. Override with `PDF_TOOLS_BUDGET_S` or `--budget SECONDS`. `details.budget_s` reports the budget that bounded the run; `details.next` says to run `setup` again when it yielded. Tiers: `core` pypdf + pypdfium2 · `pikepdf` packaging, lxml, pillow, pikepdf · `reportlab` charset-normalizer, reportlab · `fonttools` fonttools · `pymupdf` PyMuPDF 1.26.7 (AGPL, sandbox-only).

## info

`{ "input": "a.pdf" }` → `details`: `pages`, `page_sizes` [{width, height}], `has_text_layer`, `gates` {encrypted, needs_password, restricted, restricted_bits{print,modify,extract,annotate}, signed, certified}, `metadata` {title, author, subject, creator, producer, creationDate, modDate}, `size_bytes`. Warnings: `NO_TEXT_LAYER`, `PASSWORD_REQUIRED`, `RESTRICTED_DOCUMENT`, `SIGNED_DOCUMENT`.

## merge

`{ "inputs": ["a.pdf", "b.pdf"], "output": "merged.pdf", "passwords": {"2": "..."}, "password_envs": {"2": "ENV_NAME"} }` — per-file keys are the 1-based position or the file name. `details.pages`.

## split

`{ "input", "output", "mode": "ranges", "ranges": ["1-2", "3-end"] }` → zip of `<stem>-1-2.pdf` …
`{ "mode": "fixed_range", "chunk_size": 2 }` → zip of equal chunks
`{ "mode": "remove_pages", "remove": "2,4" }` → one PDF without those pages (`details.removed`).

## rotate

`{ "input", "output", "pages": "2", "angle": 90 }` — angle a multiple of 90; `details.rotated`.

## organize

`{ "input", "output", "order": [3, 1, 2] }` — a permutation of every page (`NonConformant` otherwise), or `{ "delete": "1,4" }`.

## crop

`{ "input", "output", "pages", "box": [x0, y0, x1, y1] }` — PDF points, origin bottom-left, must lie inside the page (`OutOfRange`). Sets the visible box only; the content is still in the file (`CROP_IS_A_BOX`). Use `redact` to remove it.

## pagenumber

`{ "input", "output", "text": "Page {n} of {p}", "position": "bottom-center", "pages", "first_cover": true, "facing_pages": true, "starting_number": 1, "font_size": 10, "margin": 36 }` — `{n}` page number, `{p}` total pages; position `top|bottom` × `left|center|right` (`vertical_position` / `horizontal_position` also accepted). Latin fonts only (Helvetica).

## watermark

`{ "input", "output", "mode": "text", "text": "DRAFT", "rotation": 45, "transparency": 30, "layer": "above|below", "mosaic": true, "pages", "font_size": 48 }` or `{ "mode": "image", "image": "mark.png" }`. `transparency` 1..100 (100 = opaque). `mosaic` tiles 3×3. Always warns `OVERLAY_NOT_REDACTION`: the original content stays in the file.

## metadata

`{ "input", "output", "set": { "title": "Quarterly report", "author": "Ada", "keywords": null } }` — keys: title, author, subject, keywords, creator, producer, creationDate, modDate; `null` removes. `details.changes` = old → new per key. If the file also has an XMP stream it is NOT updated (`XMP_NOT_UPDATED`).

## protect

`{ "input", "output", "user_password_env": "NEW_PW", "owner_password_env": "...", "allow": { "print": true, "modify": false, "extract": false, "annotate": true }, "aes256": true }` — the new password comes from the spec (`user_password_env` > `user_password_file` > `user_password`). Warns `PERMISSIONS_ARE_CONVENTION`.

## compress

`{ "input", "output", "level": "low | recommended | extreme" }` — lossless only (object streams, Flate recompression, content normalisation). `extreme` warns `LOSSY_COMPRESSION_UNAVAILABLE` (image downsampling would need Ghostscript). `details`: before_bytes, after_bytes, saved_percent.

## compare

`{ "inputs": ["a.pdf", "b.pdf"], "output": "diff.zip", "dpi": 100 }` → `details.identical`, `details.pages` [{page, pixel_diff_ratio, text_changed, diff_image}], `details.text_diff` (unified, `-old` / `+new`). One `diff-page-N.png` (A | B | amplified difference) per changed page; nothing written when identical. `PAGE_COUNT_DIFFERS` when the counts differ.

## pdf-to-jpg

`{ "input", "output": "pages.zip", "pages", "dpi": 150, "mode": "pages" }` → zip of `<stem>-page-N.jpg` (needs Pillow → `pikepdf` tier). `"mode": "extract"` pulls embedded images out instead (`.jpg` / `.jp2` untouched, raw pixels re-encoded to PNG; CCITT skipped with `IMAGE_SKIPPED`).

## image-to-pdf

`{ "images": ["a.png", "b.jpg"], "output", "pagesize": "fit | a4 | letter", "orientation": "auto | portrait | landscape", "margin": 0, "merge_after": "existing.pdf" }` — `fit` makes each page exactly the image (1 px = 1 pt); otherwise the image is centred and scaled to fit inside the margins (`margin` in mm).

## replace-text (pymupdf tier)

`{ "input", "output", "find": "2024-03-15", "replace": "2025-06-30" }` or `{ "replacements": [{ "find", "replace" }, ...] }`; optional `font_file`. Each hit is removed (true redaction) and the new text written on the same baseline, shrunk to fit the old width if wider. `details.changes[]`: page, bbox, find, replace, font, font_source (embedded | builtin-helv | platform | explicit | builtin), size, size_original, width_ratio, crop_image (the whole line). Warnings: `TEXT_NOT_FOUND` (one pair absent), `TEXT_SHRUNK_SIGNIFICANTLY`, `RESIDUAL_TEXT`, `FONT_FALLBACK_FULLWIDTH`. Metadata is left untouched; `TEXT_NOT_FOUND` as an error when nothing matches at all (the file may be a scan).

## redact (pymupdf tier)

`{ "input", "output", "find": "...", "fill": "black | white | none | [r, g, b]" }` (or `finds: [...]`). Two steps: `--dry-run` returns `details.locations`, `crop_images` and a `confirmation` token; then `--confirm <token>` applies it. The token is bound to the exact strings and locations — a token for another query is rejected (`ConfirmationRequired`). `details.residual_scan`: text_layer_hits, annotations, bookmarks, form_fields, metadata_hits, attachments; leftovers outside the text layer warn `RESIDUAL_TEXT` and can be removed with `--purge-residuals`.
