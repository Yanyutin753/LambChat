"""
User-Sandbox 绑定管理器

管理 User 与 Sandbox 的绑定关系，支持 Daytona、E2B、CubeSandbox 和 boxd 平台。
- 沙箱绑定关系存储在 MongoDB user_sandbox_bindings 集合中
- 每个用户对应一个沙箱，跨 session 共享
- 沙箱在空闲时自动 stop/archive (Daytona) 或超时销毁 (E2B)
- 使用 deepagents.CompositeBackend 组合 Sandbox 和 Skills Store

平台特定的生命周期逻辑分别放在 _daytona_helpers、_e2b_helpers、
_cubesandbox_helpers、_boxd_helpers 模块中，通过 mixin 组合到本类。
"""

import asyncio
import hashlib
import re
import shlex
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Literal, Optional, cast

if TYPE_CHECKING:
    from cubesandbox import Sandbox as CubeSandbox
    from daytona import Daytona
    from e2b import Sandbox as E2BSandbox

from deepagents.backends import CompositeBackend
from deepagents.backends.protocol import SandboxBackendProtocol

from src.infra.async_utils import (
    run_blocking_io,
    run_long_blocking_io,  # noqa: F401  # helpers 慢道 seam 目标
)
from src.infra.backend.daytona import DaytonaBackend
from src.infra.backend.lazy_sandbox import provider_shared_work_dir
from src.infra.backend.resource_authority import AuthorizedCompositeBackend
from src.infra.backend.skills_store import create_skills_backend
from src.infra.envvar.sync import sync_sandbox_env_vars
from src.infra.logging import get_logger
from src.infra.utils.datetime import utc_now_iso
from src.kernel.config import settings

from ._adapters import (
    _MAX_CACHE_ENTRIES,
    _MAX_LOCKS,
    _MAX_READY_WORK_DIRS,
    BINDING_COLLECTION,
    DEFAULT_DAYTONA_TIMEOUT,
    READY_STATES,
    RESUMABLE_STATES,
    TRANSITIONAL_STATES,
    UNAVAILABLE_STATES,
    BoxdSandboxAdapter,
    CubeSandboxAdapter,
    E2BSandboxAdapter,
)
from ._boxd_helpers import _BoxdMixin
from ._cubesandbox_helpers import _CubeSandboxMixin
from ._daytona_helpers import _DaytonaMixin
from ._e2b_helpers import _E2BMixin

logger = get_logger(__name__)

# Re-export for backward compatibility (tests access sandbox_module.BINDING_COLLECTION)
__all__ = [
    "SessionSandboxManager",
    "SandboxPeekError",
    "close_session_sandbox_manager",
    "get_session_sandbox_manager",
]


class SandboxPeekError(Exception):
    """``get_or_create(..., create=False)``（浏览路径）无法返回现有沙箱。

    reason:
    - ``not_created``：该用户从未创建过云端沙箱（无绑定）——浏览不应触发
      新建（烧钱且展示空工作区会误导「文件丢了」）。
    - ``recycled``：绑定的沙箱不可用；保留绑定供恢复，禁止自动换成空工作区。
    """

    def __init__(self, reason: Literal["not_created", "recycled"]):
        self.reason = reason
        super().__init__(reason)


class SessionSandboxManager(_DaytonaMixin, _E2BMixin, _CubeSandboxMixin, _BoxdMixin):
    """管理 User 与 Sandbox 的绑定关系（每个用户一个沙箱，跨 session 共享）"""

    _index_task: asyncio.Task[None] | None = None
    _index_ensured = False

    def __init__(self):
        self._daytona_client: Optional["Daytona"] = None
        self._e2b_adapter: Optional[E2BSandboxAdapter] = None
        self._cube_adapter: Optional[CubeSandboxAdapter] = None
        self._boxd_adapter: Optional[BoxdSandboxAdapter] = None
        self._active_platform: str = ""
        self._collection: Any = None
        self._cache: OrderedDict[str, tuple[str, CompositeBackend, object | None]] = OrderedDict()
        self._ready_work_dirs: OrderedDict[str, None] = OrderedDict()
        self._locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._locks_mutex = threading.Lock()

        self._active_platform = settings.SANDBOX_PLATFORM.lower()
        if self._active_platform == "e2b":
            self._e2b_adapter = self._build_e2b_adapter()
        elif self._active_platform == "cubesandbox":
            self._cube_adapter = self._build_cube_adapter()
        elif self._active_platform == "boxd":
            self._boxd_adapter = self._build_boxd_adapter()

    @staticmethod
    def _build_e2b_adapter() -> E2BSandboxAdapter:
        return E2BSandboxAdapter(
            api_key=settings.E2B_API_KEY,
            template=settings.E2B_TEMPLATE,
            timeout=settings.E2B_TIMEOUT,
            auto_pause=getattr(settings, "E2B_AUTO_PAUSE", True),
            auto_resume=getattr(settings, "E2B_AUTO_RESUME", True),
        )

    @staticmethod
    def _build_cube_adapter() -> CubeSandboxAdapter:
        return CubeSandboxAdapter(
            api_url=settings.CUBE_API_URL,
            template=settings.CUBE_TEMPLATE,
            proxy_node_ip=settings.CUBE_PROXY_NODE_IP,
            proxy_port_http=settings.CUBE_PROXY_PORT_HTTP,
            sandbox_domain=settings.CUBE_SANDBOX_DOMAIN,
            timeout=settings.CUBE_TIMEOUT,
            request_timeout=settings.CUBE_REQUEST_TIMEOUT,
            auto_pause=getattr(settings, "CUBE_AUTO_PAUSE", True),
            auto_resume=getattr(settings, "CUBE_AUTO_RESUME", True),
            restart_policy=getattr(settings, "CUBE_RESTART_POLICY", "OnFailure"),
        )

    @staticmethod
    def _build_boxd_adapter() -> BoxdSandboxAdapter:
        return BoxdSandboxAdapter(
            api_key=settings.BOXD_API_KEY,
            org=settings.BOXD_ORG,
            region=settings.BOXD_REGION,
            snapshot=settings.BOXD_SNAPSHOT,
            name_prefix=settings.BOXD_NAME_PREFIX,
        )

    def _sync_platform_adapters(self) -> None:
        """平台热切换立即生效。

        适配器在构造时按当时平台快照创建；面板切换 SANDBOX_PLATFORM 后
        （pubsub 已刷新 settings），旧平台的适配器与缓存后端必须立刻作废，
        否则进程会继续用旧平台处理新 run（2026-10-14 生产事故：构造于
        Cube 期的 worker 在切回 e2b 后所有 run 仍走 Cube，二进制文件经同步
        路径损坏、async 车道因 Cube key 缺失恒降级线程车道）。
        """
        platform = settings.SANDBOX_PLATFORM.lower()
        if platform == self._active_platform:
            return
        logger.warning(
            "[SandboxManager] Sandbox platform switched at runtime: %s -> %s; "
            "dropping stale adapters and cached backends",
            self._active_platform,
            platform,
        )
        if platform != "e2b":
            self._e2b_adapter = None
        if platform != "cubesandbox":
            self._cube_adapter = None
        if platform != "boxd":
            self._boxd_adapter = None
        self._cache.clear()
        self._active_platform = platform
        if platform == "e2b" and self._e2b_adapter is None:
            self._e2b_adapter = self._build_e2b_adapter()
        elif platform == "cubesandbox" and self._cube_adapter is None:
            self._cube_adapter = self._build_cube_adapter()
        elif platform == "boxd" and self._boxd_adapter is None:
            self._boxd_adapter = self._build_boxd_adapter()

    # ── Infrastructure / state plumbing ─────────────────────────────

    @property
    def _bindings(self):
        """延迟加载 MongoDB 集合"""
        if self._collection is None:
            from src.infra.storage.mongodb import get_mongo_client

            client = get_mongo_client()
            db = client[settings.MONGODB_DB]
            self._collection = db[BINDING_COLLECTION]
            self._schedule_index()
        assert self._collection is not None
        return self._collection

    def _schedule_index(self) -> None:
        cls = type(self)
        if cls._index_ensured:
            return
        task = cls._index_task
        if task is not None and not task.done():
            return
        try:
            task = asyncio.create_task(self._ensure_index())
        except RuntimeError:
            return
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        cls._index_task = task
        cls._index_ensured = True

    async def _ensure_index(self):
        """异步创建索引"""
        try:
            await self._collection.create_index(
                "user_id",
                unique=True,
                name="user_id_unique_idx",
                background=True,
            )
        except Exception as e:
            logger.warning(f"Failed to create index on {BINDING_COLLECTION}: {e}")

    def _get_user_lock(self, user_id: str) -> asyncio.Lock:
        """获取用户级锁（线程安全，LRU 淘汰）"""
        with self._locks_mutex:
            if user_id in self._locks:
                # 移到末尾表示最近使用
                self._locks.move_to_end(user_id)
            else:
                # 超出上限时淘汰最久未使用的锁
                while len(self._locks) >= _MAX_LOCKS:
                    evicted = False
                    for existing_user_id, existing_lock in list(self._locks.items()):
                        if existing_lock.locked():
                            continue
                        self._locks.pop(existing_user_id, None)
                        evicted = True
                        break
                    # 如果所有锁都在使用中，宁可临时超出上限也不要破坏互斥语义
                    if not evicted:
                        break
                self._locks[user_id] = asyncio.Lock()
            return self._locks[user_id]

    def _binding_platform(self) -> str:
        """Return the active sandbox platform used to scope persisted bindings."""
        return settings.SANDBOX_PLATFORM.lower()

    async def cloud_status(self, user_id: str) -> dict:
        """云端沙箱状态速览（零副作用，不触碰沙箱本体）。

        供桌面「云端电脑」面板显示状态徽标：state 取自绑定落库值
        （"running"/"paused"/…；None=从未创建）。真实存活态在浏览
        （get_or_create(create=False)）时自然校验——E2B 的无副作用状态
        查询不可得（connect 即 resume），这里只报记录值。
        """
        if not settings.ENABLE_SANDBOX:
            return {"platform": None, "state": "disabled"}
        platform = self._binding_platform()
        if platform not in ("e2b", "daytona", "cubesandbox", "boxd"):
            return {"platform": platform, "state": "disabled"}
        binding = await self._get_binding(user_id) or {}
        state = (binding or {}).get("sandbox_state") if binding else None
        return {"platform": platform, "state": state or "not_created"}

    async def _get_binding(self, user_id: str) -> Optional[dict]:
        """从 MongoDB 获取当前平台的用户沙箱绑定"""
        doc = await self._bindings.find_one({"user_id": user_id})
        if not doc:
            return None

        platform = self._binding_platform()
        platform_binding = (doc.get("sandboxes") or {}).get(platform)
        if platform_binding:
            scoped_doc = dict(doc)
            scoped_doc.update(platform_binding)
            scoped_doc["sandbox_work_dir"] = platform_binding.get("sandbox_work_dir")
            scoped_doc["sandbox_platform"] = platform
            return scoped_doc

        # Backward compatibility for records written before platform-scoped
        # bindings existed. Once saved again, the platform slot is populated.
        legacy_platform = doc.get("sandbox_platform")
        if legacy_platform is None or legacy_platform == platform:
            return doc
        return None

    def _evict_if_needed(self) -> None:
        """淘汰最久未使用的缓存条目（LRU），防止内存泄漏。

        仅移除内存引用，不停止沙箱（平台有自己的 auto-stop/auto-archive 生命周期）。
        下次访问会从 MongoDB binding 重新创建。
        """
        while len(self._cache) > _MAX_CACHE_ENTRIES:
            evicted_user_id, (sandbox_id, _, _) = self._cache.popitem(last=False)
            logger.info(
                f"[SessionSandboxManager] Evicted LRU cache entry: "
                f"user={evicted_user_id}, sandbox={sandbox_id}"
            )

    # ── Work-directory management ───────────────────────────────────

    def _session_work_dir(self, base_work_dir: str, session_id: str) -> str:
        """Return a stable, shell-safe workspace directory for a session."""
        safe_session_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", session_id).strip(".-")
        if base_work_dir.rstrip("/") == "/workspace" and (
            safe_session_id != session_id
            or len(session_id) > 80
            or session_id.startswith("encoded-")
        ):
            safe_session_id = "encoded-" + hashlib.sha256(session_id.encode()).hexdigest()
        if not safe_session_id:
            safe_session_id = "session"
        return f"{base_work_dir.rstrip('/')}/sessions/{safe_session_id[:80]}"

    async def _ensure_work_dir(self, backend: CompositeBackend, work_dir: str) -> None:
        sandbox_backend = cast(SandboxBackendProtocol, backend.default)
        sandbox_id = str(getattr(sandbox_backend, "id", "unknown"))
        shared_dir = provider_shared_work_dir(work_dir)
        pending = []
        for target in (work_dir, shared_dir):
            cache_key = f"{sandbox_id}:{target}"
            if cache_key in self._ready_work_dirs:
                self._ready_work_dirs.move_to_end(cache_key)
                continue
            pending.append((cache_key, target))
        if pending:
            command = "mkdir -p " + " ".join(shlex.quote(target) for _, target in pending)
            result = await sandbox_backend.aexecute(command)
            if getattr(result, "exit_code", 0) != 0:
                raise RuntimeError(f"Failed to create sandbox directories: {result.output}")
            for cache_key, _ in pending:
                self._ready_work_dirs[cache_key] = None
        while len(self._ready_work_dirs) > _MAX_READY_WORK_DIRS:
            self._ready_work_dirs.popitem(last=False)

    # ── Backend scoping ──────────────────────────────────────────────

    def _scope_daytona_backend(
        self,
        backend: CompositeBackend,
        user_id: str,
        work_dir: str,
    ) -> CompositeBackend:
        default = backend.default
        if not isinstance(default, DaytonaBackend):
            return backend
        daytona_backend = DaytonaBackend(
            sandbox=default._sandbox,
            timeout=default._timeout,
            env_vars=default.env_vars,
            work_dir=work_dir,
        )
        return AuthorizedCompositeBackend(
            user_id=user_id,
            default=daytona_backend,
            routes={"/skills/": create_skills_backend(user_id=user_id)},
        )

    def _scope_e2b_backend(
        self,
        provider_obj: object,
        user_id: str,
        work_dir: str,
    ) -> CompositeBackend:
        from src.infra.backend.e2b import E2BBackend

        scoped = E2BBackend(sandbox=cast("E2BSandbox", provider_obj), work_dir=work_dir)
        self._share_async_connection(scoped, user_id, provider_obj)
        return AuthorizedCompositeBackend(
            user_id=user_id,
            default=scoped,
            routes={"/skills/": create_skills_backend(user_id=user_id)},
        )

    def _scope_cube_backend(
        self,
        provider_obj: object,
        user_id: str,
        work_dir: str,
    ) -> CompositeBackend:
        from src.infra.backend.cubesandbox import CubeSandboxBackend

        scoped = CubeSandboxBackend(sandbox=cast("CubeSandbox", provider_obj), work_dir=work_dir)
        self._share_async_connection(scoped, user_id, provider_obj)
        return AuthorizedCompositeBackend(
            user_id=user_id,
            default=scoped,
            routes={"/skills/": create_skills_backend(user_id=user_id)},
        )

    def _scope_boxd_backend(
        self,
        provider_obj: object,
        user_id: str,
        work_dir: str,
    ) -> CompositeBackend:
        from src.infra.backend.boxd import BoxdBackend, BoxdMachine

        assert isinstance(provider_obj, BoxdMachine)
        return AuthorizedCompositeBackend(
            user_id=user_id,
            default=BoxdBackend(machine=provider_obj, work_dir=work_dir),
            routes={"/skills/": create_skills_backend(user_id=user_id)},
        )

    def _share_async_connection(self, scoped, user_id: str, provider_obj: object) -> None:
        from src.infra.backend.e2b import E2BBackend

        cached = self._cache.get(user_id)
        if cached and cached[2] is provider_obj:
            owner = cached[1].default
            if isinstance(owner, E2BBackend) and type(owner) is type(scoped):
                # SDK transport is sandbox-scoped; paths and run environments stay private.
                scoped._async_connection = owner._async_connection

    # ── Binding persistence ─────────────────────────────────────────

    def _provision_cloud_storage(self, user_id: str, existing: dict | None) -> dict:
        """Use provider volumes, never replace a registered missing volume."""
        platform = self._binding_platform()
        if platform == "e2b":
            raise RuntimeError("E2B beta volumes do not support reliable workspace file locking")
        if platform == "boxd":
            raise RuntimeError("boxd machines keep their own disk; persistent volumes are not used")
        name = (
            "lambchat-"
            + hashlib.sha256(f"{settings.MONGODB_DB}:{user_id}".encode()).hexdigest()[:40]
        )
        volume: Any
        if platform == "daytona":
            volume = self._get_daytona_client().volume.get(
                existing["name"] if existing else name, create=existing is None
            )
            volume_id = volume.id
            if existing and volume_id != existing["volume_id"]:
                raise RuntimeError("The workspace volume identity has changed")
        else:
            from cubesandbox import Volume

            assert self._cube_adapter is not None
            self._cube_adapter._sync_from_settings()
            opts: dict[str, Any] = {"config": self._cube_adapter._get_config()}
            volume_class: Any = Volume
            if existing:
                volume = volume_class.connect(existing["volume_id"], **opts)
            else:
                matches = [item for item in volume_class.list(**opts) if item.name == name]
                if len(matches) > 1:
                    raise RuntimeError("Multiple volumes match this workspace; recovery required")
                volume = (
                    volume_class.connect(matches[0].volume_id, **opts)
                    if matches
                    else volume_class.create(name, **opts)
                )
            volume_id = volume.volume_id
            if existing and (volume_id != existing["volume_id"] or volume.name != existing["name"]):
                raise RuntimeError("The workspace volume identity has changed")
        return existing or {"volume_id": volume_id, "name": name, "mount_path": "/workspace"}

    async def _prepare_cloud_storage(self, user_id: str) -> dict | None:
        """Persist storage independently before creating its replaceable runtime."""
        platform = self._binding_platform()
        doc = await self._bindings.find_one({"user_id": user_id}) or {}
        existing = (doc.get("cloud_storage") or {}).get(platform)
        binding = (doc.get("sandboxes") or {}).get(platform)
        if binding is None and doc.get("sandbox_platform") in (None, platform):
            binding = doc
        if not existing and (binding or {}).get("sandbox_id"):
            raise RuntimeError("Cannot mount a new volume over an existing workspace")
        enabled = {item.strip() for item in settings.SANDBOX_PERSISTENT_VOLUME_PLATFORMS.split(",")}
        if not existing and platform not in enabled:
            return None
        # Binding CAS and storage registration require a confirmed unique owner index.
        await self._bindings.create_index(
            "user_id", unique=True, name="user_id_unique_idx", background=True
        )
        storage = await run_long_blocking_io(self._provision_cloud_storage, user_id, existing)
        if not existing:
            # A competing creator may win; never overwrite its storage descriptor.
            from pymongo.errors import DuplicateKeyError

            try:
                await self._bindings.update_one(
                    {"user_id": user_id, f"cloud_storage.{platform}": {"$exists": False}},
                    {"$set": {f"cloud_storage.{platform}": storage}},
                    upsert=True,
                )
            except DuplicateKeyError:
                winner = await self._bindings.find_one({"user_id": user_id}) or {}
                winner_storage = (winner.get("cloud_storage") or {}).get(platform)
                if not winner_storage:
                    raise
                return await run_long_blocking_io(
                    self._provision_cloud_storage, user_id, winner_storage
                )
        return storage

    async def _verify_cloud_storage(self, backend: CompositeBackend, storage: dict | None) -> None:
        if storage is None:
            return
        result = await cast(SandboxBackendProtocol, backend.default).aexecute(
            "mountpoint -q -- " + shlex.quote(storage["mount_path"])
        )
        if getattr(result, "exit_code", None) != 0:
            raise RuntimeError("Persistent workspace mount could not be verified")

    async def _cloud_work_dir(self, user_id: str, fallback: str, backend: CompositeBackend) -> str:
        binding = await self._get_binding(user_id) or {}
        root = binding.get("sandbox_work_dir")
        if root:
            storage = (binding.get("cloud_storage") or {}).get(self._binding_platform())
            if not storage or root != storage["mount_path"]:
                raise RuntimeError("Workspace storage identity is unavailable")
            await self._verify_cloud_storage(backend, storage)
        return root or fallback

    async def _save_binding(
        self,
        user_id: str,
        sandbox_id: str,
        state: str,
        is_new: bool = False,
        previous_sandbox_id: str | None = None,
    ) -> None:
        """保存/更新用户的沙箱绑定，保留恢复来源并拒绝覆盖并发绑定。"""
        now = utc_now_iso()
        platform = self._binding_platform()
        update = {
            "$set": {
                "sandbox_platform": platform,
                "sandbox_id": sandbox_id,
                "sandbox_state": state,
                "sandbox_last_used_at": now,
                f"sandboxes.{platform}.sandbox_id": sandbox_id,
                f"sandboxes.{platform}.sandbox_state": state,
                f"sandboxes.{platform}.sandbox_last_used_at": now,
                f"sandboxes.{platform}.sandbox_platform": platform,
            },
        }
        # 仅在首次创建时设置 sandbox_created_at
        if is_new:
            doc = await self._bindings.find_one({"user_id": user_id}) or {}
            storage = (doc.get("cloud_storage") or {}).get(platform)
            if storage:
                update["$set"]["sandbox_work_dir"] = storage["mount_path"]
                update["$set"][f"sandboxes.{platform}.sandbox_work_dir"] = storage["mount_path"]
            update["$set"]["sandbox_created_at"] = now
            update["$set"][f"sandboxes.{platform}.sandbox_created_at"] = now
        else:
            update["$setOnInsert"] = {
                "sandbox_created_at": now,
                f"sandboxes.{platform}.sandbox_created_at": now,
            }

        doc = await self._bindings.find_one({"user_id": user_id}) or {}
        scoped = (doc.get("sandboxes") or {}).get(platform) or {}
        current_id = scoped.get("sandbox_id")
        if not current_id and doc.get("sandbox_platform") in (None, platform):
            current_id = doc.get("sandbox_id")
        if current_id and current_id not in (sandbox_id, previous_sandbox_id):
            raise RuntimeError("Workspace binding changed; refusing to replace it")
        query: dict[str, Any] = {"user_id": user_id}
        if scoped.get("sandbox_id"):
            query[f"sandboxes.{platform}.sandbox_id"] = current_id
        else:
            query[f"sandboxes.{platform}.sandbox_id"] = {"$exists": False}
            if current_id:
                query["sandbox_id"] = current_id
        if previous_sandbox_id:
            update["$addToSet"] = {
                f"sandboxes.{platform}.previous_sandbox_ids": previous_sandbox_id
            }
        result = await self._bindings.update_one(query, update, upsert=not bool(doc))
        if result is not None and not result.matched_count and not result.upserted_id:
            raise RuntimeError("Workspace binding changed during recovery")

    # ── Public API ──────────────────────────────────────────────────

    async def get_or_create(
        self,
        session_id: str,
        user_id: str,
        *,
        create: bool = True,
    ) -> tuple[CompositeBackend, str]:
        """
        获取或创建沙箱

        返回 CompositeBackend，组合了 Sandbox 和 Skills Store。
        LLM 可以通过 /skills/ 路径读写用户技能。

        沙箱按用户维度绑定，同一用户的多个 session 共享同一个沙箱。

        流程：
        1. 检查内存缓存（user_id 维度）
        2. 检查 MongoDB 中的 user_sandbox_bindings
        3. 如果存在，查询 Daytona 状态
        4. Stopped/Archived → start() 恢复
        5. 仅首次使用创建沙箱；旧绑定恢复失败时保留原绑定并报错

        Args:
            session_id: 当前会话 ID（仅用于日志追踪，不影响沙箱绑定）
            user_id: 用户 ID（沙箱绑定的实际维度）
            create: False = 浏览路径「只连不建」——无绑定报
                SandboxPeekError("not_created")、沙箱被回收报
                SandboxPeekError("recycled")，绝不新建（run 路径保持默认 True）。
                恢复 paused/stop 沙箱仍允许（用户点开浏览即明确意图）。

        Returns:
            tuple[CompositeBackend, str]: (composite_backend, work_dir)
        """
        if not user_id:
            raise ValueError(
                "user_id is required for sandbox binding. "
                "Anonymous users cannot use sandbox features."
            )

        self._sync_platform_adapters()

        if self._e2b_adapter:
            return await self._get_or_create_e2b(session_id, user_id, create=create)
        if self._cube_adapter:
            return await self._get_or_create_cubesandbox(session_id, user_id, create=create)
        if self._boxd_adapter:
            return await self._get_or_create_boxd(session_id, user_id, create=create)

        lock = self._get_user_lock(user_id)

        async with lock:
            # 1. 检查内存缓存
            if user_id in self._cache:
                self._cache.move_to_end(user_id)  # LRU: mark as recently used
                sandbox_id, backend, _ = self._cache[user_id]
                logger.debug(
                    f"[SessionSandboxManager] Cache hit: user={user_id}, sandbox={sandbox_id}"
                )
                try:
                    base_work_dir = await self._get_work_dir(sandbox_id)
                    base_work_dir = await self._cloud_work_dir(
                        user_id, base_work_dir, self._cache[user_id][1]
                    )
                    work_dir = self._session_work_dir(base_work_dir, session_id)
                    scoped_backend = self._scope_daytona_backend(backend, user_id, work_dir)
                    await self._ensure_work_dir(scoped_backend, work_dir)
                    await sync_sandbox_env_vars(scoped_backend, user_id)
                    await self._save_binding(user_id, sandbox_id, "running")
                    return scoped_backend, work_dir
                except Exception as e:
                    logger.warning(
                        f"[SessionSandboxManager] Failed to get work_dir from cached sandbox {sandbox_id}: {e}. "
                        "Preserving the existing workspace binding."
                    )
                    del self._cache[user_id]

            # 2. 从 MongoDB 获取绑定
            binding = await self._get_binding(user_id) or {}
            metadata_sandbox_id: str | None = binding.get("sandbox_id") if binding else None

            if metadata_sandbox_id:
                sandbox_id = metadata_sandbox_id
                # 3. 查询 Daytona 状态
                state = await self._get_sandbox_state(sandbox_id)
                logger.info(
                    f"[SessionSandboxManager] Found sandbox {sandbox_id} with state={state}"
                )

                # 3.1 如果处于中间状态，等待完成
                if state in TRANSITIONAL_STATES:
                    state = await self._wait_for_final_state(sandbox_id, state)
                    logger.info(
                        f"[SessionSandboxManager] Sandbox {sandbox_id} transitioned to state={state}"
                    )

                if state in RESUMABLE_STATES:
                    # 4. 尝试恢复
                    try:
                        await self._start_sandbox(sandbox_id)
                        backend = await self._create_backend(sandbox_id, user_id=user_id)
                        self._cache[user_id] = (sandbox_id, backend, None)
                        self._evict_if_needed()
                        await self._save_binding(user_id, sandbox_id, "running")
                        base_work_dir = await self._get_work_dir(sandbox_id)
                        base_work_dir = await self._cloud_work_dir(
                            user_id, base_work_dir, self._cache[user_id][1]
                        )
                        work_dir = self._session_work_dir(base_work_dir, session_id)
                        scoped_backend = self._scope_daytona_backend(backend, user_id, work_dir)
                        await self._ensure_work_dir(scoped_backend, work_dir)
                        await sync_sandbox_env_vars(scoped_backend, user_id)
                        return scoped_backend, work_dir
                    except Exception as e:
                        logger.warning(
                            f"[SessionSandboxManager] Failed to resume sandbox {sandbox_id}: {e}. "
                            "Preserving the existing workspace binding."
                        )
                        if user_id in self._cache:
                            del self._cache[user_id]

                elif state in READY_STATES:
                    try:
                        backend = await self._create_backend(sandbox_id, user_id=user_id)
                        self._cache[user_id] = (sandbox_id, backend, None)
                        self._evict_if_needed()
                        await self._save_binding(user_id, sandbox_id, "running")
                        base_work_dir = await self._get_work_dir(sandbox_id)
                        base_work_dir = await self._cloud_work_dir(
                            user_id, base_work_dir, self._cache[user_id][1]
                        )
                        work_dir = self._session_work_dir(base_work_dir, session_id)
                        scoped_backend = self._scope_daytona_backend(backend, user_id, work_dir)
                        await self._ensure_work_dir(scoped_backend, work_dir)
                        await sync_sandbox_env_vars(scoped_backend, user_id)
                        return scoped_backend, work_dir
                    except Exception as e:
                        logger.warning(
                            f"[SessionSandboxManager] Failed to get work_dir from sandbox {sandbox_id}: {e}. "
                            "Preserving the existing workspace binding."
                        )
                        if user_id in self._cache:
                            del self._cache[user_id]

                elif state in UNAVAILABLE_STATES:
                    logger.info(
                        f"[SessionSandboxManager] Sandbox {sandbox_id} is unavailable (state={state})"
                    )

            # 5. 创建新沙箱并绑定（浏览路径只连不建：无绑定=未创建，
            #    有绑定但落到这里=沙箱不可用/被回收）
            if metadata_sandbox_id:
                storage = (binding.get("cloud_storage") or {}).get(self._binding_platform())
                if (
                    create
                    and state in {"destroyed", "deleted"}
                    and storage
                    and binding.get("sandbox_work_dir") == storage["mount_path"]
                ):
                    return await self._create_and_bind(
                        session_id, user_id, previous_sandbox_id=metadata_sandbox_id
                    )
                raise SandboxPeekError("recycled")
            if not create:
                raise SandboxPeekError("not_created")
            return await self._create_and_bind(session_id, user_id)

    async def stop(self, user_id: str) -> bool:
        """
        停止用户的沙箱

        持有用户锁执行，防止与 get_or_create 竞态。

        Args:
            user_id: 用户 ID

        Returns:
            是否成功停止
        """
        if not user_id:
            raise ValueError(
                "user_id is required for sandbox binding. "
                "Anonymous users cannot use sandbox features."
            )

        self._sync_platform_adapters()

        if self._e2b_adapter:
            return await self._stop_e2b(user_id)
        if self._cube_adapter:
            return await self._stop_cubesandbox(user_id)
        if self._boxd_adapter:
            return await self._stop_boxd(user_id)

        lock = self._get_user_lock(user_id)

        async with lock:
            sandbox_id: str | None = None

            if user_id in self._cache:
                sandbox_id, _, _ = self._cache[user_id]
            else:
                binding = await self._get_binding(user_id) or {}
                sandbox_id = binding.get("sandbox_id") if binding else None

            if not sandbox_id:
                return False

            def _sync_stop():
                client = self._get_daytona_client()
                sandbox = client.get(sandbox_id)
                sandbox.stop(timeout=30)

            try:
                await run_blocking_io(
                    _sync_stop,
                    timeout=DEFAULT_DAYTONA_TIMEOUT,
                )
                # stop 成功后清除缓存，避免下次 get_or_create cache hit 后对 stopped 沙箱操作失败
                self._cache.pop(user_id, None)
                await self._save_binding(user_id, sandbox_id, "stopped")
                logger.info(
                    f"[SessionSandboxManager] Stopped sandbox {sandbox_id} for user {user_id}"
                )
                return True
            except asyncio.TimeoutError:
                logger.error(f"[SessionSandboxManager] Timeout stopping sandbox {sandbox_id}")
                return False
            except Exception as e:
                logger.error(f"[SessionSandboxManager] Failed to stop sandbox {sandbox_id}: {e}")
                return False

    # ── Cache management ────────────────────────────────────────────

    def clear_cache(self, user_id: str) -> None:
        """清除内存缓存（用于测试或强制刷新）"""
        self._cache.pop(user_id, None)

    def get_cached_backend(self, user_id: str):
        """Return the currently cached backend for a user, if one exists."""
        entry = self._cache.get(user_id)
        if entry is None:
            return None
        return entry[1]

    async def close_all(self) -> None:
        """停止所有缓存中的沙箱并清理资源（应用关闭时调用）"""
        # 复制一份，避免迭代过程中修改
        entries = list(self._cache.items())
        for user_id, (sandbox_id, _backend, provider_obj) in entries:
            try:
                await self.stop(user_id)
            except Exception as e:
                logger.warning(
                    f"[SessionSandboxManager] Failed to stop sandbox {sandbox_id} "
                    f"for user {user_id} during shutdown: {e}"
                )
        self._cache.clear()
        with self._locks_mutex:
            self._locks.clear()
        task = type(self)._index_task
        type(self)._index_task = None
        type(self)._index_ensured = False
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._collection = None
        logger.info("[SessionSandboxManager] All sandboxes stopped and resources cleaned up")


# Singleton
_session_sandbox_manager: Optional[SessionSandboxManager] = None


def get_session_sandbox_manager() -> SessionSandboxManager:
    """获取 SessionSandboxManager 单例"""
    global _session_sandbox_manager
    if _session_sandbox_manager is None:
        _session_sandbox_manager = SessionSandboxManager()
    return _session_sandbox_manager


async def close_session_sandbox_manager() -> None:
    global _session_sandbox_manager
    manager = _session_sandbox_manager
    _session_sandbox_manager = None
    if manager is not None:
        await manager.close_all()
