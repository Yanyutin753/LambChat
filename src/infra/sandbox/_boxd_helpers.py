"""boxd-specific helper methods for SessionSandboxManager.

These are mixed into SessionSandboxManager via multiple inheritance.
All methods assume `self` provides the shared infra (cache, bindings, locks, etc.).

One boxd machine per user, bound by machine id in ``user_sandbox_bindings``.
A bound machine is never replaced silently: if it is gone, browsing and runs
report ``SandboxPeekError("recycled")`` and the binding is kept.
"""

import asyncio
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Optional

from deepagents.backends import CompositeBackend

from src.infra.async_utils import run_blocking_io as _run_blocking_io
from src.infra.async_utils import run_long_blocking_io as _run_long_blocking_io
from src.infra.backend.resource_authority import AuthorizedCompositeBackend
from src.infra.backend.skills_store import create_skills_backend
from src.infra.envvar.sync import sync_sandbox_env_vars
from src.infra.logging import get_logger

if TYPE_CHECKING:
    from ._adapters import BoxdSandboxAdapter

logger = get_logger(__name__)


def run_blocking_io(*args, **kwargs):
    from src.infra.sandbox import session_manager

    return getattr(session_manager, "run_blocking_io", _run_blocking_io)(*args, **kwargs)


def run_long_blocking_io(*args, **kwargs):
    """慢道间接层（沙箱 create/connect/stop 等秒级调用），测试可拦截。"""
    from src.infra.sandbox import session_manager

    return getattr(session_manager, "run_long_blocking_io", _run_long_blocking_io)(*args, **kwargs)


class _BoxdMixin:
    """boxd platform lifecycle methods for SessionSandboxManager."""

    if TYPE_CHECKING:
        _boxd_adapter: Optional["BoxdSandboxAdapter"]
        _cache: OrderedDict[str, tuple[str, CompositeBackend, object | None]]

        def _get_user_lock(self, user_id: str) -> asyncio.Lock: ...

        async def _get_binding(self, user_id: str) -> Any | None: ...

        async def _save_binding(
            self,
            user_id: str,
            sandbox_id: str,
            state: str,
            is_new: bool = False,
            previous_sandbox_id: str | None = None,
        ) -> None: ...

        def _evict_if_needed(self) -> None: ...

        def _session_work_dir(self, base_work_dir: str, session_id: str) -> str: ...

        def _scope_boxd_backend(
            self,
            provider_obj: object,
            user_id: str,
            work_dir: str,
        ) -> CompositeBackend: ...

        async def _ensure_work_dir(self, backend: CompositeBackend, work_dir: str) -> None: ...

    async def _get_or_create_boxd(
        self, session_id: str, user_id: str, *, create: bool = True
    ) -> tuple[CompositeBackend, str]:
        assert self._boxd_adapter is not None
        from src.infra.sandbox.session_manager import SandboxPeekError

        lock = self._get_user_lock(user_id)
        async with lock:
            if user_id in self._cache:
                self._cache.move_to_end(user_id)
                sandbox_id, _backend, provider_obj = self._cache[user_id]
                try:
                    is_usable = await run_blocking_io(
                        self._boxd_adapter.sandbox_is_running, provider_obj
                    )
                    if is_usable:
                        await self._save_binding(user_id, sandbox_id, "running")
                        return await self._scoped_boxd_workspace(provider_obj, session_id, user_id)
                except Exception as e:
                    logger.warning(f"[boxd] Cache hit but machine {sandbox_id} unhealthy: {e}")
                del self._cache[user_id]

            binding = await self._get_binding(user_id) or {}
            metadata_sandbox_id = binding.get("sandbox_id") if binding else None
            if metadata_sandbox_id:
                provider_obj = await run_long_blocking_io(
                    self._boxd_adapter.get_sandbox, metadata_sandbox_id
                )
                if provider_obj is None:
                    # The bound machine is gone; keep the binding for recovery.
                    raise SandboxPeekError("recycled")
                try:
                    backend = self._build_boxd_composite_backend(provider_obj, user_id)
                    self._cache[user_id] = (metadata_sandbox_id, backend, provider_obj)
                    self._evict_if_needed()
                    await self._save_binding(user_id, metadata_sandbox_id, "running")
                    return await self._scoped_boxd_workspace(provider_obj, session_id, user_id)
                except Exception:
                    self._cache.pop(user_id, None)
                    raise

            if not create:
                raise SandboxPeekError("not_created")
            return await self._create_and_bind_boxd(session_id, user_id)

    async def _scoped_boxd_workspace(
        self, provider_obj: object, session_id: str, user_id: str
    ) -> tuple[CompositeBackend, str]:
        assert self._boxd_adapter is not None
        base_work_dir = self._boxd_adapter.get_work_dir(provider_obj)
        work_dir = self._session_work_dir(base_work_dir, session_id)
        scoped_backend = self._scope_boxd_backend(provider_obj, user_id, work_dir)
        await self._ensure_work_dir(scoped_backend, work_dir)
        await sync_sandbox_env_vars(scoped_backend, user_id)
        return scoped_backend, work_dir

    async def _create_and_bind_boxd(
        self, session_id: str, user_id: str
    ) -> tuple[CompositeBackend, str]:
        assert self._boxd_adapter is not None
        adapter = self._boxd_adapter

        def _sync_create():
            machine, work_dir = adapter.create_sandbox(user_id=user_id)
            return machine, work_dir, adapter.get_sandbox_id(machine)

        provider_obj, _work_dir, sandbox_id = await run_long_blocking_io(_sync_create)
        backend = self._build_boxd_composite_backend(provider_obj, user_id)
        try:
            scoped = await self._scoped_boxd_workspace(provider_obj, session_id, user_id)
            await self._save_binding(user_id, sandbox_id, "running", is_new=True)
        except Exception as e:
            # The new machine holds no user data yet and no binding points to it:
            # delete it so it does not linger unbound.
            logger.error(f"[boxd] Created machine {sandbox_id} but failed to bind it: {e}")
            try:
                await run_long_blocking_io(adapter.kill_sandbox, provider_obj)
            except Exception as delete_error:
                logger.warning(
                    f"[boxd] Could not delete unbound machine {sandbox_id}: {delete_error}"
                )
            raise
        self._cache[user_id] = (sandbox_id, backend, provider_obj)
        self._evict_if_needed()
        logger.info(
            f"[boxd] Created machine {sandbox_id} for user {user_id} (session={session_id})"
        )
        return scoped

    def _build_boxd_composite_backend(self, provider_obj: object, user_id: str) -> CompositeBackend:
        from src.infra.backend.boxd import BoxdBackend, BoxdMachine

        assert isinstance(provider_obj, BoxdMachine)
        return AuthorizedCompositeBackend(
            user_id=user_id,
            default=BoxdBackend(machine=provider_obj),
            routes={"/skills/": create_skills_backend(user_id=user_id)},
        )

    async def _stop_boxd(self, user_id: str) -> bool:
        """Hibernate the user's machine. Works across pods by reconnecting from the binding."""
        assert self._boxd_adapter is not None
        lock = self._get_user_lock(user_id)
        async with lock:
            sandbox_id: str | None = None
            provider_obj: object | None = None
            if user_id in self._cache:
                sandbox_id, _, provider_obj = self._cache[user_id]
            else:
                binding = await self._get_binding(user_id) or {}
                sandbox_id = binding.get("sandbox_id") if binding else None
                if sandbox_id:
                    # Look up the status first: never start a stopped machine just to hibernate it.
                    status = await run_blocking_io(self._boxd_adapter.get_status, sandbox_id)
                    if status is None:
                        return False
                    if status in self._boxd_adapter.ASLEEP_STATES:
                        await self._save_binding(user_id, sandbox_id, "paused")
                        return True
                    provider_obj = self._boxd_adapter.machine_for(sandbox_id)
            if not sandbox_id or provider_obj is None:
                return False
            try:
                await run_long_blocking_io(self._boxd_adapter.stop_sandbox, provider_obj)
                self._cache.pop(user_id, None)
                await self._save_binding(user_id, sandbox_id, "paused")
                logger.info(f"[boxd] Hibernated machine {sandbox_id} for user {user_id}")
                return True
            except Exception as e:
                logger.error(f"[boxd] Failed to hibernate machine {sandbox_id}: {e}")
                return False
