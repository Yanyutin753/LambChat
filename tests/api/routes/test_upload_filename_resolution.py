"""Tests for preserving and resolving original filenames across storage, upload, signed-url, and reveal_file."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest

from src.api.routes import upload, upload_preview, upload_signed_urls
from src.infra.logging.context import TraceContext
from src.infra.storage.s3.service import S3StorageService
from src.infra.storage.s3.types import S3Config, S3Provider, UploadResult
from src.infra.tool import _reveal_file_support, reveal_file_tool
from src.infra.upload.file_record import FileRecordStorage

HASH_BASENAME = "231aca5a34b5dc6bee3be46340d7e1dbf2f02ff505d82f655ff6fcbe9345d79c-1e86d1bc52f2.xlsx"
HASH_KEY = f"revealed_files/0123456789abcdef0123456789abcdef/{HASH_BASENAME}"
UPLOAD_HASH_BASENAME = "568a1b2c3d4e5f60.xlsx"
UPLOAD_HASH_KEY = f"document/owner-a/{UPLOAD_HASH_BASENAME}"


def _fake_request() -> SimpleNamespace:
    return SimpleNamespace(
        base_url="http://testserver/",
        headers={"host": "testserver"},
        url=SimpleNamespace(scheme="http"),
    )


def _async_of(value):
    async def _factory():
        return value

    return _factory


class _FakeS3Storage:
    is_local = False

    async def file_exists(self, key: str) -> bool:
        return True

    async def download_stream(self, key: str, chunk_size: int = 1024 * 1024):
        yield b"PK\x03\x04fake-xlsx"


class _FakeRecordCollection:
    def __init__(self, initial: dict[str, dict] | None = None) -> None:
        self.docs: dict[str, dict] = dict(initial or {})

    async def update_one(self, query: dict, update: dict, upsert: bool = False):
        key = query["key"]
        existing = self.docs.get(key)
        if existing is None:
            if not upsert:
                return SimpleNamespace(modified_count=0)
            doc = dict(update.get("$setOnInsert", {}))
            doc.update(update.get("$set", {}))
            self.docs[key] = doc
            return SimpleNamespace(modified_count=1)
        if "name" in query and existing.get("name") != query["name"]:
            return SimpleNamespace(modified_count=0)
        if "$set" in update:
            existing.update(update["$set"])
            return SimpleNamespace(modified_count=1)
        return SimpleNamespace(modified_count=0)

    async def find_one(self, query: dict):
        key = query.get("key")
        doc = self.docs.get(key)
        if doc is None:
            return None
        if "uploaded_by" in query and doc.get("uploaded_by") != query["uploaded_by"]:
            return None
        return dict(doc)


@pytest.mark.asyncio
async def test_register_generated_persists_original_filename_and_heals_legacy_hash_name() -> None:
    storage = FileRecordStorage()
    storage._indexes_ensured = True
    collection = _FakeRecordCollection()
    storage._collection = collection

    result = UploadResult(
        key=HASH_KEY,
        url="/" + HASH_KEY,
        size=1234,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    await storage.register_generated(
        result,
        "owner-a",
        "session-1",
        filename=r"C:\workspace\OB01_SOC_SPESS_VIC_testplan.xlsx",
    )
    assert collection.docs[HASH_KEY]["name"] == "OB01_SOC_SPESS_VIC_testplan.xlsx"

    # Legacy record that previously stored hash basename should heal when real filename arrives
    legacy_key = (
        f"revealed_files/0123456789abcdef0123456789abcdef/{HASH_BASENAME.replace('231a', '9999')}"
    )
    legacy_basename = legacy_key.rsplit("/", 1)[-1]
    collection.docs[legacy_key] = {
        "key": legacy_key,
        "hash": "generated:" + legacy_key,
        "uploaded_by": "owner-a",
        "name": legacy_basename,
    }
    legacy_result = UploadResult(
        key=legacy_key,
        url="/" + legacy_key,
        size=555,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    await storage.register_generated(
        legacy_result,
        "owner-a",
        "session-1",
        filename="季度报告（终版）.xlsx",
    )
    assert collection.docs[legacy_key]["name"] == "季度报告（终版）.xlsx"


@pytest.mark.asyncio
async def test_s3_upload_file_forwards_original_filename_to_register_generated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = SimpleNamespace(user_id="owner-a", session_id="chat-a")
    monkeypatch.setattr(TraceContext, "get_request_context", lambda: context)
    records = SimpleNamespace(register_generated=AsyncMock())
    monkeypatch.setattr("src.infra.upload.file_record.get_file_record_storage", lambda: records)
    storage = S3StorageService(S3Config(provider=S3Provider.LOCAL))
    objects: dict[str, bytes] = {}

    async def fake_upload(file, key, content_type, metadata):
        objects[key] = file.read()
        return UploadResult(
            key=key, url="/" + key, size=len(objects[key]), content_type=content_type or ""
        )

    storage._backend = SimpleNamespace(
        upload=AsyncMock(side_effect=fake_upload),
        exists=AsyncMock(side_effect=lambda key: key in objects),
        get_presigned_url=AsyncMock(side_effect=lambda key, *args: "/" + key),
    )

    first = await storage.upload_file(
        io.BytesIO(b"xlsx-bytes"),
        "revealed_files",
        "OB01_SOC_SPESS_VIC_testplan.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    assert records.register_generated.await_args.kwargs.get("filename") == (
        "OB01_SOC_SPESS_VIC_testplan.xlsx"
    )

    # Dedupe hit still forwards filename so legacy records can self-heal
    second = await storage.upload_file(
        io.BytesIO(b"xlsx-bytes"),
        "revealed_files",
        "OB01_SOC_SPESS_VIC_testplan.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    assert second.key == first.key
    assert records.register_generated.await_count == 2
    assert records.register_generated.await_args.kwargs.get("filename") == (
        "OB01_SOC_SPESS_VIC_testplan.xlsx"
    )


@pytest.mark.asyncio
async def test_resolve_file_display_name_falls_back_to_revealed_files_for_legacy_hash_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = SimpleNamespace(
        find_by_key=AsyncMock(
            return_value={
                "key": HASH_KEY,
                "hash": "generated:" + HASH_KEY,
                "uploaded_by": "owner-a",
                "name": HASH_BASENAME,
            }
        )
    )
    revealed_col = SimpleNamespace(
        find_one=AsyncMock(
            return_value={
                "user_id": "owner-a",
                "file_key": HASH_KEY,
                "file_name": "OB01_SOC_SPESS_VIC_testplan.xlsx",
            }
        )
    )
    monkeypatch.setattr(
        "src.infra.revealed_file.storage.get_revealed_file_storage",
        lambda: SimpleNamespace(collection=revealed_col),
    )

    resolved = await upload_preview.resolve_file_display_name(HASH_KEY, records)
    assert resolved == "OB01_SOC_SPESS_VIC_testplan.xlsx"


@pytest.mark.asyncio
async def test_proxy_stream_emits_x_lambchat_filename_without_overriding_generated_disposition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeS3Storage()
    record = {
        "key": HASH_KEY,
        "hash": "generated:" + HASH_KEY,
        "uploaded_by": "owner-a",
        "name": "测试计划（终版）.xlsx",
        "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    }
    records = SimpleNamespace(
        is_private_key=AsyncMock(return_value=False),
        find_by_key=AsyncMock(return_value=record),
    )
    monkeypatch.setattr("src.infra.upload.access.get_file_record_storage", lambda: records)
    monkeypatch.setattr(upload, "get_or_init_storage", _async_of(storage))
    monkeypatch.setattr(upload, "_file_record_storage", records)

    resp = await upload.get_file_proxy(
        HASH_KEY,
        _fake_request(),
        proxy=True,
        current_user=SimpleNamespace(sub="owner-a", permissions=["file:read"]),
    )

    assert resp.status_code == 200
    assert "filename" not in resp.headers.get("content-disposition", "")
    header_val = resp.headers.get("x-lambchat-filename")
    assert header_val is not None
    header_val.encode("latin-1")
    assert unquote(header_val) == "测试计划（终版）.xlsx"


@pytest.mark.asyncio
async def test_signed_url_returns_resolved_filename_for_authorized_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {
        "key": HASH_KEY,
        "hash": "generated:" + HASH_KEY,
        "uploaded_by": "owner-a",
        "name": "OB01_SOC_SPESS_VIC_testplan.xlsx",
    }
    records = SimpleNamespace(
        is_private_key=AsyncMock(return_value=False),
        find_by_key=AsyncMock(return_value=record),
    )
    monkeypatch.setattr(upload, "_file_record_storage", records)
    monkeypatch.setattr("src.infra.upload.access.get_file_record_storage", lambda: records)

    item = await upload_signed_urls.get_single_signed_url(
        key=HASH_KEY,
        request=_fake_request(),
        expires=3600,
        app_url=True,
        current_user=SimpleNamespace(sub="owner-a", permissions=["file:read"]),
    )

    assert item.error is None
    assert item.url and "file_token=" in item.url
    assert item.filename == "OB01_SOC_SPESS_VIC_testplan.xlsx"


@pytest.mark.asyncio
async def test_reveal_file_url_echo_restores_real_filename_from_revealed_files_and_file_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_storage = SimpleNamespace(
        file_exists=AsyncMock(return_value=True),
        get_size=AsyncMock(return_value=4096),
    )
    monkeypatch.setattr(reveal_file_tool, "_get_storage", _async_of(fake_storage))
    monkeypatch.setattr(_reveal_file_support, "_get_storage", _async_of(fake_storage))

    # Case 1: revealed_files has original row for hashed generated URL
    revealed_index = SimpleNamespace(
        find_by_file_key=AsyncMock(
            return_value={
                "file_name": "OB01_SOC_SPESS_VIC_testplan.xlsx",
                "file_key": HASH_KEY,
                "original_path": "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx",
                "file_size": 13500,
                "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "url": f"https://app.example.com/api/upload/file/{HASH_KEY}",
            }
        ),
        upsert_by_name=AsyncMock(),
    )
    monkeypatch.setattr(reveal_file_tool, "get_revealed_file_storage", lambda: revealed_index)

    runtime = SimpleNamespace(
        config={
            "configurable": {
                "base_url": "https://app.example.com",
                "context": SimpleNamespace(user_id="owner-a", session_id="sess-1"),
            }
        }
    )
    echo_url = f"https://app.example.com/api/upload/file/{HASH_KEY}"
    res1 = json.loads(await reveal_file_tool.reveal_file.coroutine(echo_url, runtime=runtime))
    assert res1["name"] == "OB01_SOC_SPESS_VIC_testplan.xlsx"
    assert res1["_meta"]["path"] == "/workspace/OB01_SOC_SPESS_VIC_testplan.xlsx"

    # Case 2: user uploaded file (only in file_records, not in revealed_files yet)
    revealed_index.find_by_file_key = AsyncMock(return_value=None)
    records = SimpleNamespace(
        find_by_key=AsyncMock(
            return_value={
                "key": UPLOAD_HASH_KEY,
                "uploaded_by": "owner-a",
                "name": "OB01_SOC_SPE_PERI_CSR_testplan.xlsx",
                "size": 13824,
                "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            }
        )
    )
    monkeypatch.setattr(
        "src.infra.upload.file_record.get_file_record_storage",
        lambda: records,
    )
    upload_url = f"https://app.example.com/api/upload/file/{UPLOAD_HASH_KEY}"
    res2 = json.loads(await reveal_file_tool.reveal_file.coroutine(upload_url, runtime=runtime))
    assert res2["name"] == "OB01_SOC_SPE_PERI_CSR_testplan.xlsx"
    assert res2["size"] == 13824
