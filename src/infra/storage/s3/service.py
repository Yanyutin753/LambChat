"""
S3 Storage Service - high-level interface for storage operations.

Supports multiple providers through configuration, with automatic backend selection.
Includes retry mechanism for transient upload failures.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import random
import re
import uuid
from collections.abc import Awaitable
from typing import Callable, Optional, TypeVar

from src.infra.async_utils import run_long_blocking_io
from src.infra.logging import get_logger
from src.infra.storage.s3.backends import (
    AliyunOssBackend,
    LocalStorageBackend,
    MinioS3Backend,
)
from src.infra.storage.s3.base import BinaryReadFile, BinaryWriteFile, S3StorageBackend
from src.infra.storage.s3.cutover import storage_write
from src.infra.storage.s3.direct_upload import DirectUploadStorage
from src.infra.storage.s3.types import S3Config, S3Provider, UploadResult
from src.infra.utils.datetime import utc_now

logger = get_logger(__name__)

T = TypeVar("T")

# Retry configuration
UPLOAD_MAX_RETRIES = 3
UPLOAD_RETRY_BACKOFF_BASE = 2  # seconds, exponential backoff base
UPLOAD_RETRY_BACKOFF_JITTER = 1  # seconds, random jitter


class S3StorageService:
    """
    S3 Storage Service

    Provides a high-level interface for S3-compatible storage operations.
    Supports multiple providers through configuration.
    """

    _instance: Optional["S3StorageService"] = None

    def __init__(self, config: Optional[S3Config] = None, *, managed: bool = False):
        self._managed = managed
        self._backend: Optional[S3StorageBackend] = None
        self._direct_upload: DirectUploadStorage | None = None
        self.configure(config or S3Config())

    @classmethod
    def get_instance(cls) -> "S3StorageService":
        """Get singleton instance"""
        if cls._instance is None:
            cls._instance = cls(managed=True)
        return cls._instance

    def configure(self, config: S3Config) -> None:
        """Configure the storage service"""
        if config.provider != S3Provider.LOCAL and config.public_bucket:
            raise ValueError("Application files require a private bucket")
        self._config = config
        self._backend = None
        self._direct_upload = None

    @property
    def is_local(self) -> bool:
        """Whether the storage backend is local filesystem."""
        return self._config.provider == S3Provider.LOCAL

    @property
    def direct_upload(self) -> DirectUploadStorage:
        if self._direct_upload is None:
            self._direct_upload = DirectUploadStorage(self._config, managed=self._managed)
        return self._direct_upload

    @staticmethod
    async def _retry_async(
        func: Callable[..., "Awaitable[T]"],
        max_retries: int = UPLOAD_MAX_RETRIES,
        label: str = "operation",
    ) -> T:
        """
        Execute an async function with exponential backoff retry on transient errors.

        Retries on network/timeout errors; does NOT retry on validation errors.
        """
        last_exc: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                return await func()
            except (ConnectionError, TimeoutError, OSError) as e:
                last_exc = e
                if attempt < max_retries:
                    backoff = UPLOAD_RETRY_BACKOFF_BASE**attempt + random.uniform(
                        0, UPLOAD_RETRY_BACKOFF_JITTER
                    )
                    logger.warning(
                        f"Upload {label} failed (attempt {attempt}/{max_retries}), "
                        f"retrying in {backoff:.1f}s: {e}"
                    )
                    await asyncio.sleep(backoff)
                else:
                    logger.error(f"Upload {label} failed after {max_retries} attempts: {e}")
            except Exception as e:
                # Non-transient errors (e.g. auth, validation) — raise immediately
                if "oss2" in type(e).__module__ or "minio" in type(e).__module__:
                    # Check if it's a server/network error from the SDK
                    err_lower = str(e).lower()
                    if any(
                        kw in err_lower
                        for kw in (
                            "connection",
                            "timeout",
                            "timed out",
                            "network",
                            "temporary",
                            "service unavailable",
                            "internal server error",
                            "503",
                            "500",
                            "502",
                        )
                    ):
                        last_exc = e
                        if attempt < max_retries:
                            backoff = UPLOAD_RETRY_BACKOFF_BASE**attempt + random.uniform(
                                0, UPLOAD_RETRY_BACKOFF_JITTER
                            )
                            logger.warning(
                                f"Upload {label} failed (attempt {attempt}/{max_retries}), "
                                f"retrying in {backoff:.1f}s: {e}"
                            )
                            await asyncio.sleep(backoff)
                            continue
                        logger.error(f"Upload {label} failed after {max_retries} attempts: {e}")
                raise

        raise last_exc  # type: ignore[misc]

    def _get_backend(self) -> S3StorageBackend:
        """Get or create the storage backend"""
        if self._backend is None:
            if self._config.provider == S3Provider.LOCAL:
                self._backend = LocalStorageBackend(self._config)
            elif self._config.provider == S3Provider.ALIYUN:
                try:
                    if AliyunOssBackend is None:
                        raise ImportError
                    self._backend = AliyunOssBackend(self._config)
                except ImportError:
                    logger.warning(
                        "Aliyun OSS SDK not available, falling back to minio "
                        "(may have compatibility issues)"
                    )
                    self._backend = MinioS3Backend(self._config)
            else:
                self._backend = MinioS3Backend(self._config)

        return self._backend

    @storage_write
    async def upload_file(
        self,
        file: BinaryReadFile,
        folder: str,
        filename: str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
        *,
        skip_size_limit: bool = False,
    ) -> UploadResult:
        """Upload a file to storage with retry on transient failures."""
        generated_context = None
        if folder in ("revealed_files", "tool_binaries") or folder.startswith(
            ("revealed_projects/", "generated-images/")
        ):
            from src.infra.logging.context import TraceContext

            generated_context = TraceContext.get_request_context()
            if not generated_context.user_id:
                raise ValueError("Generated files require an owner")
            if folder.startswith("generated-images/") and folder != (
                f"generated-images/{generated_context.user_id}"
            ):
                raise ValueError("Generated image folder must match its owner")
        # Check file size via current position
        start_pos = await run_long_blocking_io(file.tell)
        if not skip_size_limit:
            await run_long_blocking_io(file.seek, 0, 2)
            file_size = await run_long_blocking_io(file.tell) - start_pos
            await run_long_blocking_io(file.seek, start_pos)
            if file_size > self._config.internal_max_upload_size:
                max_mb = self._config.internal_max_upload_size / (1024 * 1024)
                raise ValueError(
                    f"File size ({file_size / (1024 * 1024):.1f}MB) exceeds "
                    f"internal upload limit ({max_mb:.0f}MB)"
                )

        timestamp = utc_now().strftime("%Y%m%d_%H%M%S")
        safe_filename = self._sanitize_filename(filename)
        unique_suffix = uuid.uuid4().hex[:8]
        key = f"{folder}/{timestamp}_{unique_suffix}_{safe_filename}"

        backend = self._get_backend()
        # Project bundles retain version-local keys because pruning deletes whole versions.
        dedupe_scope = None
        if generated_context is not None and not folder.startswith("revealed_projects/"):
            dedupe_scope = generated_context.user_id
            if folder == "tool_binaries":
                dedupe_scope = f"{dedupe_scope}:{generated_context.session_id}"
        elif folder.startswith(("avatars/", "parsed-documents/")):
            dedupe_scope = folder
        if dedupe_scope:

            def digest_file() -> tuple[str, int]:
                digest = hashlib.sha256()
                size = 0
                try:
                    while chunk := file.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                    return digest.hexdigest(), size
                finally:
                    file.seek(start_pos)

            digest, size = await run_long_blocking_io(digest_file)
            owner = hashlib.sha256(dedupe_scope.encode()).hexdigest()[:32]
            ext = safe_filename.rsplit(".", 1)[-1].lower() if "." in safe_filename else "bin"
            media = hashlib.sha256((content_type or "").encode()).hexdigest()[:12]
            key = f"{folder}/{owner}/{digest}-{media}.{ext}"
            if await backend.exists(key):
                result = UploadResult(
                    key=key,
                    size=size,
                    content_type=content_type or "application/octet-stream",
                    url=await self.get_presigned_url(key),
                )
                if generated_context is not None:
                    assert generated_context.user_id is not None
                    from src.infra.upload.file_record import get_file_record_storage

                    await get_file_record_storage().register_generated(
                        result,
                        generated_context.user_id,
                        generated_context.session_id,
                        filename=filename,
                    )
                await self._prepare_media_cover(file, key, start_pos)
                return result

        async def _upload_attempt() -> UploadResult:
            await run_long_blocking_io(file.seek, start_pos)
            return await backend.upload(file, key, content_type, metadata)

        result = await self._retry_async(
            _upload_attempt,
            label=f"file://{key}",
        )
        await self._prepare_media_cover(file, key, start_pos)
        if generated_context is not None:
            from src.infra.upload.file_record import get_file_record_storage

            assert generated_context.user_id is not None
            await get_file_record_storage().register_generated(
                result,
                generated_context.user_id,
                generated_context.session_id,
                filename=filename,
            )
        return result

    async def upload_bytes(
        self,
        data: bytes,
        folder: str,
        filename: str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
        *,
        skip_size_limit: bool = False,
    ) -> UploadResult:
        """Upload bytes to storage with retry on transient failures."""
        if not skip_size_limit and len(data) > self._config.internal_max_upload_size:
            max_mb = self._config.internal_max_upload_size / (1024 * 1024)
            raise ValueError(
                f"Data size ({len(data) / (1024 * 1024):.1f}MB) exceeds "
                f"internal upload limit ({max_mb:.0f}MB)"
            )

        return await self.upload_file(
            io.BytesIO(data),
            folder,
            filename,
            content_type,
            metadata,
            skip_size_limit=True,
        )

    @storage_write
    async def upload_to_key(
        self,
        data: bytes,
        key: str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
        *,
        skip_size_limit: bool = False,
    ) -> UploadResult:
        """Upload bytes to a specific key (caller controls the full key)."""
        if not skip_size_limit and len(data) > self._config.internal_max_upload_size:
            max_mb = self._config.internal_max_upload_size / (1024 * 1024)
            raise ValueError(
                f"Data size ({len(data) / (1024 * 1024):.1f}MB) exceeds "
                f"internal upload limit ({max_mb:.0f}MB)"
            )

        return await self.upload_stream_to_key(
            io.BytesIO(data),
            key,
            content_type,
            metadata,
            skip_size_limit=True,
        )

    @storage_write
    async def upload_stream_to_key(
        self,
        file: BinaryReadFile,
        key: str,
        content_type: Optional[str] = None,
        metadata: Optional[dict[str, str]] = None,
        *,
        skip_size_limit: bool = False,
    ) -> UploadResult:
        """Upload a file-like object to a specific key without materializing it as bytes."""
        start_pos = await run_long_blocking_io(file.tell)
        if not skip_size_limit:
            await run_long_blocking_io(file.seek, 0, 2)
            file_size = await run_long_blocking_io(file.tell) - start_pos
            await run_long_blocking_io(file.seek, start_pos)
            if file_size > self._config.internal_max_upload_size:
                max_mb = self._config.internal_max_upload_size / (1024 * 1024)
                raise ValueError(
                    f"File size ({file_size / (1024 * 1024):.1f}MB) exceeds "
                    f"internal upload limit ({max_mb:.0f}MB)"
                )

        backend = self._get_backend()

        async def _upload_attempt() -> UploadResult:
            await run_long_blocking_io(file.seek, start_pos)
            return await backend.upload(file, key, content_type, metadata)

        if not key.startswith(("covers/", "thumbs/")) and await backend.exists(key):
            await self._delete_derived_previews(key)
        result = await self._retry_async(
            _upload_attempt,
            label=f"stream://{key}",
        )
        await self._prepare_media_cover(file, key, start_pos)
        if not self._config.public_bucket and "?" not in result.url:
            max_expires = 7 * 24 * 3600
            expires = min(self._config.presigned_url_expires, max_expires)
            result.url = await self._retry_async(
                lambda: backend.get_presigned_url(key, expires),
                label=f"presign://{key}",
            )

        return result

    async def _prepare_media_cover(self, file, key: str, start_pos: int) -> None:
        from src.infra.storage.s3.media_cover import media_cover_key, prepare_media_cover

        cover = media_cover_key(key)
        if cover:
            try:
                await run_long_blocking_io(file.seek, start_pos)
                await prepare_media_cover(self, key, file)
            except Exception:
                logger.warning(
                    "Media uploaded but cover preparation failed for %s", key, exc_info=True
                )

    async def upload_avatar(self, user_id: str, data: bytes, filename: str) -> UploadResult:
        """Upload user avatar"""
        return await self.upload_bytes(
            data=data,
            folder=f"avatars/{user_id}",
            filename=filename,
            content_type=self._get_image_content_type(filename),
        )

    @storage_write
    async def delete_user_files(self, user_id: str) -> int:
        """Delete all files for a user. Returns number of files deleted."""
        deleted_count = 0
        backend = self._get_backend()

        if hasattr(backend, "_client"):
            try:
                client = backend._client
                bucket = self._config.bucket_name

                for prefix in (f"avatars/{user_id}", user_id):
                    while True:
                        objects = await self.list_files(prefix)
                        if not objects:
                            break

                        def _remove_objects():
                            for key in objects:
                                client.remove_object(bucket_name=bucket, object_name=key)

                        await run_long_blocking_io(_remove_objects)
                        deleted_count += len(objects)

                return deleted_count
            except Exception as e:
                logger.warning(f"Batch delete failed, falling back to individual deletes: {e}")

        # Fallback: individual deletes
        for prefix in (f"avatars/{user_id}", user_id):
            while True:
                objects = await self.list_files(prefix)
                if not objects:
                    break
                deleted_this_batch = 0
                for key in objects:
                    if await self.delete_file(key):
                        deleted_count += 1
                        deleted_this_batch += 1
                if deleted_this_batch == 0:
                    logger.warning(
                        "No progress deleting files for user=%s prefix=%s; stopping cleanup",
                        user_id,
                        prefix,
                    )
                    break

        return deleted_count

    async def _delete_derived_previews(self, key: str) -> None:
        if key.startswith(("covers/", "thumbs/")):
            return
        backend = self._get_backend()
        for preview in (
            f"covers/560x315/{key}.jpg",
            f"covers/560x315/{key}.failed",
            f"thumbs/560/{key}.jpg",
        ):
            if await backend.exists(preview):
                await backend.delete(preview)

    @storage_write
    async def delete_file(self, key: str) -> bool:
        """Delete derived previews before the original so failed cleanup can retry."""
        await self._delete_derived_previews(key)
        return await self._get_backend().delete(key)

    async def download_file(self, key: str) -> bytes:
        """Download a file and return its content as bytes"""
        backend = self._get_backend()
        file_size = await backend.get_size(key)
        if file_size > self._config.internal_max_upload_size:
            max_mb = self._config.internal_max_upload_size / (1024 * 1024)
            raise ValueError(
                f"File size ({file_size / (1024 * 1024):.1f}MB) exceeds "
                f"internal download limit ({max_mb:.0f}MB)"
            )
        return await backend.download(key)

    async def download_to_file(
        self,
        key: str,
        file: BinaryWriteFile,
        *,
        chunk_size: int = 1024 * 1024,
    ) -> int:
        """Download a file into a file-like sink without materializing bytes."""
        return await self._get_backend().download_to_file(key, file, chunk_size=chunk_size)

    async def download_stream(self, key: str, chunk_size: int = 1024 * 1024):
        """Stream a file without materializing the full object in memory."""
        async for chunk in self._get_backend().download_stream(key, chunk_size=chunk_size):
            yield chunk

    async def file_exists(self, key: str) -> bool:
        """Check if a file exists"""
        return await self._get_backend().exists(key)

    async def get_size(self, key: str) -> int | None:
        """Get object size in bytes, or None when unavailable"""
        try:
            return await self._get_backend().get_size(key)
        except Exception:
            return None

    def get_file_path(self, key: str):
        """Get local filesystem path for a key (local backend only)."""
        backend = self._get_backend()
        if not isinstance(backend, LocalStorageBackend):
            raise RuntimeError("get_file_path is only available for local storage")
        return backend._get_file_path(key)

    async def get_file_url(self, key: str) -> str:
        """Get public URL for a file"""
        return await self._get_backend().get_url(key)

    async def get_presigned_url(
        self, key: str, expires: int | None = None, process: str | None = None
    ) -> str:
        """Get presigned URL for a file (for private buckets).

        ``expires`` defaults to the configured ``presigned_url_expires``
        (capped at 7 days, the OSS V1 signature limit).
        `process` requests provider-side processing (e.g. OSS image crop)
        and is signed into the URL; backends without support raise TypeError.
        """
        backend = self._get_backend()
        resolved = (
            min(self._config.presigned_url_expires, 7 * 24 * 3600) if expires is None else expires
        )
        if process is None:
            return await backend.get_presigned_url(key, resolved)
        return await backend.get_presigned_url(key, resolved, process=process)

    async def get_cover_presigned_url(
        self, key: str, expires_at: int, process: str | None = None
    ) -> str:
        """Presigned GET URL with an absolute expiry (stable per day).

        Raises AttributeError on backends without cover signing.
        """
        backend = self._get_backend()
        return await backend.sign_url_at(key, expires_at, process)

    async def list_files(self, folder: str) -> list[str]:
        """List files in a folder"""
        return await self._get_backend().list_objects(prefix=folder)

    async def close(self) -> None:
        """Close the storage service"""
        if self._direct_upload:
            await self._direct_upload.close()
            self._direct_upload = None
        if self._backend:
            await self._backend.close()
            self._backend = None

    def _sanitize_filename(self, filename: str) -> str:
        """Sanitize filename for safe storage"""
        safe = re.sub(r"[^\w\-_\.]", "_", filename)
        if len(safe) > 200:
            name, ext = safe.rsplit(".", 1) if "." in safe else (safe, "")
            safe = name[: 200 - len(ext) - 1] + "." + ext if ext else name[:200]
        return safe

    def _get_image_content_type(self, filename: str) -> str:
        """Get content type for image files"""
        ext = filename.lower().split(".")[-1] if "." in filename else ""
        content_types = {
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "png": "image/png",
            "gif": "image/gif",
            "webp": "image/webp",
            "svg": "image/svg+xml",
            "bmp": "image/bmp",
            "ico": "image/x-icon",
        }
        return content_types.get(ext, "application/octet-stream")

    def validate_file(
        self,
        filename: str,
        file_size: int,
        allowed_extensions: Optional[list[str]] = None,
    ) -> tuple[bool, str]:
        """Validate file before upload. Returns (is_valid, error_message)."""
        if file_size > self._config.max_file_size:
            max_mb = self._config.max_file_size / (1024 * 1024)
            return False, f"File size exceeds maximum of {max_mb:.1f}MB"

        ext = filename.lower().split(".")[-1] if "." in filename else ""
        extensions = allowed_extensions or self._config.allowed_extensions
        if ext not in extensions:
            return False, f"File type '.{ext}' is not allowed"

        return True, ""


# Global storage service instance
_storage_service: Optional[S3StorageService] = None


def get_storage_service() -> S3StorageService:
    """Get the global storage service instance"""
    global _storage_service
    if _storage_service is None:
        _storage_service = S3StorageService.get_instance()
    return _storage_service


async def init_storage(config: S3Config) -> None:
    """Initialize storage service with configuration"""
    global _storage_service
    _storage_service = S3StorageService(config, managed=True)


async def close_storage() -> None:
    """Close storage service"""
    global _storage_service
    if _storage_service:
        await _storage_service.close()
    _storage_service = None
    S3StorageService._instance = None


def _parse_bool(value: object) -> bool:
    """Parse boolean value from various types."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ("true", "1", "yes", "on")
    return bool(value)


def get_s3_enabled() -> bool:
    """Get S3 enabled status from settings"""
    from src.kernel.config import settings

    return _parse_bool(settings.S3_ENABLED)


async def get_s3_config_from_settings() -> S3Config:
    """Build S3Config from cached application settings."""
    from src.kernel.config import settings

    if not get_s3_enabled():
        return settings.get_s3_config()

    provider_map = {
        "aws": S3Provider.AWS,
        "aliyun": S3Provider.ALIYUN,
        "tencent": S3Provider.TENCENT,
        "minio": S3Provider.MINIO,
        "custom": S3Provider.CUSTOM,
        "local": S3Provider.LOCAL,
    }

    storage_path = getattr(settings, "LOCAL_STORAGE_PATH", "./uploads") or "./uploads"

    return S3Config(
        provider=provider_map.get(str(settings.S3_PROVIDER).lower(), S3Provider.AWS),
        endpoint_url=settings.S3_ENDPOINT_URL if settings.S3_ENDPOINT_URL else None,
        access_key=str(settings.S3_ACCESS_KEY) if settings.S3_ACCESS_KEY else "",
        secret_key=str(settings.S3_SECRET_KEY) if settings.S3_SECRET_KEY else "",
        region=str(settings.S3_REGION) if settings.S3_REGION else "us-east-1",
        bucket_name=str(settings.S3_BUCKET_NAME) if settings.S3_BUCKET_NAME else "",
        custom_domain=settings.S3_CUSTOM_DOMAIN if settings.S3_CUSTOM_DOMAIN else None,
        path_style=_parse_bool(settings.S3_PATH_STYLE),
        public_bucket=_parse_bool(settings.S3_PUBLIC_BUCKET),
        max_file_size=(int(settings.S3_MAX_FILE_SIZE) if settings.S3_MAX_FILE_SIZE else 10485760),
        internal_max_upload_size=(
            int(settings.S3_INTERNAL_UPLOAD_MAX_SIZE)
            if settings.S3_INTERNAL_UPLOAD_MAX_SIZE
            else 50 * 1024 * 1024
        ),
        presigned_url_expires=(
            int(settings.S3_PRESIGNED_URL_EXPIRES)
            if settings.S3_PRESIGNED_URL_EXPIRES
            else 7 * 24 * 3600
        ),
        storage_path=storage_path,
    )


async def get_or_init_storage() -> S3StorageService:
    """Initialize (if needed) and return the global storage service.

    This is the single entry-point that infra-layer code should use
    instead of importing from API routes.
    """
    from src.infra.settings.storage_migration import ensure_state, make_config

    global _storage_service
    config = make_config((await ensure_state())["values"])

    svc = get_storage_service()
    if svc._config != config:
        # Held references must keep their original backend; their write fence rejects stale writes.
        _storage_service = S3StorageService(config, managed=True)
    return get_storage_service()
