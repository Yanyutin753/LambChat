"""Sandbox platform adapters and shared constants.

Provides thin lifecycle adapters for E2B, CubeSandbox and boxd platforms,
plus state taxonomy constants used across the sandbox subsystem.
"""

import asyncio
import os
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    pass

from src.infra.logging import get_logger

logger = get_logger(__name__)

# ── Daytona API / state constants ──────────────────────────────────

# Daytona API 操作的默认超时（秒）
DEFAULT_DAYTONA_TIMEOUT = 120

# 等待沙箱状态轮询间隔（秒）
STATE_POLL_INTERVAL = 3

# 等待中间状态完成的最大等待时间（秒）
STATE_WAIT_TIMEOUT = 180

# 需要等待的中间状态
TRANSITIONAL_STATES = {
    "creating",
    "restoring",
    "starting",
    "stopping",
    "building_snapshot",
    "pulling_snapshot",
    "pending_build",
    "archiving",
    "resizing",
}

# 可用的最终状态
READY_STATES = {"running", "started"}

# A stalled discovery request blocks workspace initialization and occupies a fast I/O worker.
_CUBE_DISCOVERY_REQUEST_TIMEOUT = 10.0

# 需要恢复的暂停状态
RESUMABLE_STATES = {"stopped", "archived"}

# CubeSandbox 已暂停或正在暂停：无需再拍 pause snapshot
CUBE_ASLEEP_STATES = frozenset({"paused", "pausing"})

# CubeSandbox v0.9.0+ 自动重启（如 OOMKilled / 崩溃）的过渡状态
CUBE_RESTARTING_STATES = frozenset({"restarting", "backoff"})

# 等待 CubeSandbox 自动冷重启完成的最大超时与轮询间隔（秒）
CUBE_RESTART_WAIT_TIMEOUT = 45.0
CUBE_RESTART_POLL_INTERVAL = 1.0

_CUBE_RESTART_POLICY_MAP: dict[str, str] = {
    "onfailure": "OnFailure",
    "on_failure": "OnFailure",
    "on-failure": "OnFailure",
    "always": "Always",
}


def normalize_cube_restart_policy(value: str | None) -> str | None:
    """将配置值归一化为 CubeAPI ``restartPolicy``（``Never``/空值返回 None 以省略）。"""
    if not value:
        return None
    normalized = value.strip().lower()
    if not normalized or normalized == "never":
        return None
    canonical = _CUBE_RESTART_POLICY_MAP.get(normalized)
    if canonical is None:
        logger.warning("[CubeSandbox] Ignoring unsupported restartPolicy: %r", value)
    return canonical


def cube_restart_state(info: dict[str, Any] | None) -> str:
    """从 CubeAPI 沙箱详情提取小写化的 ``restartStatus.restartState``。"""
    if not isinstance(info, dict):
        return ""
    restart_status = info.get("restartStatus")
    if not isinstance(restart_status, dict):
        return ""
    return str(restart_status.get("restartState") or "").lower()


def is_cube_restarting(info: dict[str, Any] | None) -> bool:
    """判断沙箱是否正处于 CubeSandbox 平台自动重启/退避等待中。"""
    return cube_restart_state(info) in CUBE_RESTARTING_STATES


def cube_restart_count(info: dict[str, Any] | None) -> int:
    """从 CubeAPI 沙箱详情提取 ``restartStatus.restartCount``（无效或缺失返回 0）。"""
    if not isinstance(info, dict):
        return 0
    restart_status = info.get("restartStatus")
    if not isinstance(restart_status, dict):
        return 0
    raw = restart_status.get("restartCount")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(raw, 0)


def _cube_error_reason(info: dict[str, Any] | None) -> str | None:
    if not isinstance(info, dict):
        return None
    reason = info.get("errorReason")
    if reason:
        return str(reason)
    restart_status = info.get("restartStatus")
    if isinstance(restart_status, dict):
        last_exit = restart_status.get("lastExitReason")
        if last_exit:
            return str(last_exit)
    return None


class CubeSandboxRestartError(RuntimeError):
    """CubeSandbox 自动重启等待失败（终态、超时或控制面查询异常）。"""

    def __init__(
        self,
        sandbox_id: str,
        message: str,
        *,
        state: str = "",
        restart_state: str = "",
        error_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.sandbox_id = sandbox_id
        self.state = state
        self.restart_state = restart_state
        self.error_reason = error_reason


def _check_cube_restart_poll(
    sandbox_id: str,
    info: dict[str, Any],
    *,
    deadline: float,
    timeout: float,
) -> dict[str, Any] | None:
    """评估单次重启轮询结果：恢复则返回 info，仍重启返回 None，失败或超时抛异常。"""
    state = str(info.get("state", "")).lower()
    restart_state = cube_restart_state(info)
    error_reason = _cube_error_reason(info)
    if not is_cube_restarting(info):
        if state in READY_STATES:
            logger.info("[CubeSandbox] Sandbox %s recovered to running after restart", sandbox_id)
            return info
        logger.warning(
            "[CubeSandbox] Sandbox %s stopped restarting "
            "(state=%s restart_state=%s error_reason=%s)",
            sandbox_id,
            state or "unknown",
            restart_state or "none",
            error_reason or "none",
        )
        raise CubeSandboxRestartError(
            sandbox_id,
            f"Sandbox {sandbox_id} stopped restarting "
            f"(state={state or 'unknown'}, restartState={restart_state or 'none'}, "
            f"errorReason={error_reason or 'none'})",
            state=state,
            restart_state=restart_state,
            error_reason=error_reason,
        )
    if time.monotonic() >= deadline:
        logger.warning(
            "[CubeSandbox] Timed out after %.1fs waiting for sandbox %s to restart "
            "(state=%s restart_state=%s error_reason=%s)",
            timeout,
            sandbox_id,
            state or "unknown",
            restart_state or "none",
            error_reason or "none",
        )
        raise CubeSandboxRestartError(
            sandbox_id,
            f"Timed out after {timeout:.1f}s waiting for sandbox {sandbox_id} to restart "
            f"(state={state or 'unknown'}, restartState={restart_state or 'none'}, "
            f"errorReason={error_reason or 'none'})",
            state=state,
            restart_state=restart_state,
            error_reason=error_reason,
        )
    return None


def wait_for_cube_restart(
    sandbox_id: str,
    get_info: Callable[[], dict[str, Any]],
    *,
    timeout: float | None = None,
    poll_interval: float | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """同步轮询控制面等待处于 Restarting/BackOff 的沙箱恢复到 running。"""
    effective_timeout = CUBE_RESTART_WAIT_TIMEOUT if timeout is None else timeout
    effective_poll = CUBE_RESTART_POLL_INTERVAL if poll_interval is None else poll_interval
    do_sleep = time.sleep if sleep_fn is None else sleep_fn
    deadline = time.monotonic() + effective_timeout
    while True:
        try:
            info = get_info()
        except Exception as e:
            logger.warning(
                "[CubeSandbox] Failed polling restart status for %s: %s",
                sandbox_id,
                e,
            )
            raise CubeSandboxRestartError(
                sandbox_id,
                f"Failed polling restart status for sandbox {sandbox_id}: {e}",
                state="unknown",
                restart_state="",
                error_reason=str(e),
            ) from e
        recovered = _check_cube_restart_poll(
            sandbox_id,
            info,
            deadline=deadline,
            timeout=effective_timeout,
        )
        if recovered is not None:
            return recovered
        do_sleep(effective_poll)


async def await_cube_restart(
    sandbox_id: str,
    get_info: Callable[[], dict[str, Any]],
    *,
    timeout: float | None = None,
    poll_interval: float | None = None,
) -> dict[str, Any]:
    """异步轮询控制面等待处于 Restarting/BackOff 的沙箱恢复到 running。"""
    effective_timeout = CUBE_RESTART_WAIT_TIMEOUT if timeout is None else timeout
    effective_poll = CUBE_RESTART_POLL_INTERVAL if poll_interval is None else poll_interval
    deadline = time.monotonic() + effective_timeout
    while True:
        try:
            info = await asyncio.to_thread(get_info)
        except Exception as e:
            logger.warning(
                "[CubeSandbox] Failed polling restart status for %s: %s",
                sandbox_id,
                e,
            )
            raise CubeSandboxRestartError(
                sandbox_id,
                f"Failed polling restart status for sandbox {sandbox_id}: {e}",
                state="unknown",
                restart_state="",
                error_reason=str(e),
            ) from e
        recovered = _check_cube_restart_poll(
            sandbox_id,
            info,
            deadline=deadline,
            timeout=effective_timeout,
        )
        if recovered is not None:
            return recovered
        await asyncio.sleep(effective_poll)


def _is_already_paused_error(error: Exception) -> bool:
    """CubeMaster relays this verdict only as response text (issue #1324)."""
    message = str(error)
    return "already has pause snapshot" in message or "error code 130400" in message


# 不可用状态
UNAVAILABLE_STATES = {"destroyed", "destroying", "error", "build_failed", "unknown"}

# ── Binding / cache constants ──────────────────────────────────────

# MongoDB 集合名
BINDING_COLLECTION = "user_sandbox_bindings"

# 每用户锁的最大数量（LRU 淘汰）
_MAX_LOCKS = 10_000

# 内存缓存的最大条目数（LRU 淘汰，防止内存泄漏）
_MAX_CACHE_ENTRIES = 5_000

# 已经创建过的远端 session work_dir。只做进程内短路；进程重启后仍会重新 mkdir -p。
_MAX_READY_WORK_DIRS = 20_000


# ── Platform adapters ──────────────────────────────────────────────


class E2BSandboxAdapter:
    """E2B 沙箱生命周期适配器

    支持：
    - Auto-Pause + Auto-Resume：超时自动暂停，下次操作自动恢复
    - Metadata：创建沙箱时传入 user_id 用于可观测性
    - Pause/Resume：stop() 时暂停而非 kill，保留数据
    """

    def __init__(
        self,
        api_key: str,
        template: str,
        timeout: int,
        auto_pause: bool = True,
        auto_resume: bool = True,
    ):
        self._api_key = api_key
        self._template = template
        self._timeout = timeout
        self._auto_pause = auto_pause
        self._auto_resume = auto_resume

    def _sync_from_settings(self) -> None:
        """Sync config values from global settings (after DB update)."""
        from src.kernel.config.base import settings

        self._template = settings.E2B_TEMPLATE
        self._api_key = settings.E2B_API_KEY
        self._timeout = settings.E2B_TIMEOUT
        self._auto_pause = getattr(settings, "E2B_AUTO_PAUSE", True)
        self._auto_resume = getattr(settings, "E2B_AUTO_RESUME", True)

    def _get_e2b_class(self):
        from e2b import Sandbox as E2BSandbox

        return E2BSandbox

    def _get_e2b_opts(self) -> dict:
        opts: dict = {}
        api_url = os.environ.get("E2B_API_URL")
        if api_url:
            opts["api_url"] = api_url

        domain = os.environ.get("E2B_DOMAIN") or "e2b.app"
        opts["domain"] = domain
        opts["request_timeout"] = float(os.environ.get("E2B_REQUEST_TIMEOUT", "120"))
        return opts

    def create_sandbox(
        self,
        user_id: str | None = None,
        envs: dict[str, str] | None = None,
        *,
        storage: dict | None = None,
    ) -> tuple[object, str]:
        """创建沙箱，支持 lifecycle 配置和 metadata"""
        self._sync_from_settings()
        e2b_class = self._get_e2b_class()

        kwargs: dict = {
            "template": self._template,
            "timeout": self._timeout,
            "api_key": self._api_key or None,
            **self._get_e2b_opts(),
        }

        # Auto-Pause + Auto-Resume lifecycle
        if self._auto_pause:
            kwargs["lifecycle"] = {
                "on_timeout": "pause",
                "auto_resume": self._auto_resume,
            }

        # Metadata 用于可观测性
        if user_id:
            kwargs["metadata"] = {"user_id": user_id}

        # 用户环境变量注入
        if envs:
            kwargs["envs"] = envs

        logger.info(
            "[E2B] Creating sandbox template=%s api_url=%s domain=%s timeout=%ss request_timeout=%ss",
            self._template,
            kwargs.get("api_url"),
            kwargs.get("domain"),
            self._timeout,
            kwargs.get("request_timeout"),
        )
        if storage:
            kwargs["volume_mounts"] = {storage["mount_path"]: storage["name"]}
        sandbox = e2b_class.create(**kwargs)
        return sandbox, storage["mount_path"] if storage else "/home/user"

    def get_sandbox(self, sandbox_id: str) -> object | None:
        """连接到沙箱（自动恢复暂停状态）"""
        from e2b import NotFoundException

        try:
            e2b_class = self._get_e2b_class()
            return e2b_class.connect(
                sandbox_id=sandbox_id,
                timeout=self._timeout,
                api_key=self._api_key or None,
                **self._get_e2b_opts(),
            )
        except NotFoundException:
            return None

    def get_sandbox_id(self, sandbox) -> str:
        return sandbox.sandbox_id

    def get_work_dir(self, sandbox) -> str:
        return "/home/user"

    def pause_sandbox(self, sandbox) -> None:
        """暂停沙箱（保留文件系统和内存状态）"""
        try:
            sandbox.pause()
        except Exception as e:
            logger.warning(f"[E2B] Failed to pause sandbox: {e}")

    def stop_sandbox(self, sandbox) -> None:
        """Pause without destroying the workspace if the provider is unavailable."""
        sandbox.pause()

    def kill_sandbox(self, sandbox) -> None:
        """永久销毁沙箱（数据丢失）"""
        sandbox.kill()

    def sandbox_is_running(self, sandbox) -> bool:
        try:
            return sandbox.is_running()
        except Exception:
            return False

    def extend_timeout(self, sandbox, timeout: int) -> None:
        sandbox.set_timeout(timeout)

    def get_sandbox_info(self, sandbox) -> dict:
        """获取沙箱状态信息"""
        try:
            info = sandbox.get_info()
            return {
                "sandbox_id": info.sandbox_id,
                "state": info.state.name.lower()
                if hasattr(info.state, "name")
                else str(info.state),
            }
        except Exception:
            return {"sandbox_id": self.get_sandbox_id(sandbox), "state": "unknown"}


class CubeSandboxAdapter:
    """Native CubeSandbox lifecycle adapter."""

    ASLEEP_STATES = CUBE_ASLEEP_STATES

    def __init__(
        self,
        api_url: str,
        template: str,
        proxy_node_ip: str,
        proxy_port_http: int,
        sandbox_domain: str,
        timeout: int,
        request_timeout: float,
        auto_pause: bool = True,
        auto_resume: bool = True,
        restart_policy: str = "OnFailure",
    ):
        self._api_url = api_url
        self._template = template
        self._proxy_node_ip = proxy_node_ip
        self._proxy_port_http = proxy_port_http
        self._sandbox_domain = sandbox_domain
        self._timeout = timeout
        self._request_timeout = request_timeout
        self._auto_pause = auto_pause
        self._auto_resume = auto_resume
        self._restart_policy = restart_policy

    def _sync_from_settings(self) -> None:
        from src.kernel.config.base import settings

        self._api_url = settings.CUBE_API_URL
        self._template = settings.CUBE_TEMPLATE
        self._proxy_node_ip = settings.CUBE_PROXY_NODE_IP
        self._proxy_port_http = settings.CUBE_PROXY_PORT_HTTP
        self._sandbox_domain = settings.CUBE_SANDBOX_DOMAIN
        self._timeout = settings.CUBE_TIMEOUT
        self._request_timeout = settings.CUBE_REQUEST_TIMEOUT
        self._auto_pause = getattr(settings, "CUBE_AUTO_PAUSE", True)
        self._auto_resume = getattr(settings, "CUBE_AUTO_RESUME", True)
        self._restart_policy = getattr(settings, "CUBE_RESTART_POLICY", "OnFailure")

    def _get_config(self, *, request_timeout: float | None = None):
        from cubesandbox import Config

        return Config(
            api_url=self._api_url,
            template_id=self._template,
            proxy_node_ip=self._proxy_node_ip or None,
            proxy_port=self._proxy_port_http,
            sandbox_domain=self._sandbox_domain,
            timeout=self._timeout,
            request_timeout=self._request_timeout if request_timeout is None else request_timeout,
        )

    def _get_cube_class(self):
        from cubesandbox import Sandbox as CubeSandbox

        return CubeSandbox

    def create_sandbox(
        self,
        user_id: str | None = None,
        envs: dict[str, str] | None = None,
        *,
        storage: dict | None = None,
    ) -> tuple[object, str]:
        self._sync_from_settings()
        cube_class = self._get_cube_class()
        lifecycle = None
        if self._auto_pause:
            lifecycle = {
                "on_timeout": "pause",
                "auto_resume": self._auto_resume,
            }
        metadata = {"user_id": user_id} if user_id else None
        restart_policy = normalize_cube_restart_policy(self._restart_policy)
        create_kwargs: dict[str, Any] = {
            "template": self._template,
            "timeout": self._timeout,
            "env_vars": envs,
            "metadata": metadata,
            "lifecycle": lifecycle,
            "config": self._get_config(),
            "volume_mounts": {storage["mount_path"]: storage["volume_id"]} if storage else None,
        }
        if restart_policy is not None:
            create_kwargs["restartPolicy"] = restart_policy
        logger.info(
            "[CubeSandbox] Creating sandbox template=%s api_url=%s timeout=%ss "
            "request_timeout=%ss restart_policy=%s",
            self._template,
            self._api_url,
            self._timeout,
            self._request_timeout,
            restart_policy or "Never",
        )
        sandbox = cube_class.create(**create_kwargs)
        return sandbox, storage["mount_path"] if storage else "/home/user"

    def _wait_for_restart(
        self,
        sandbox_id: str,
        *,
        timeout: float | None = None,
        poll_interval: float | None = None,
    ) -> dict[str, Any]:
        """轮询控制面等待处于 Restarting/BackOff 的沙箱恢复到 running，失败抛异常。"""
        handle = self.handle_for(sandbox_id)
        return wait_for_cube_restart(
            sandbox_id,
            handle.get_info,
            timeout=timeout,
            poll_interval=poll_interval,
        )

    def get_sandbox(self, sandbox_id: str) -> object | None:
        from cubesandbox import ApiError, SandboxNotFoundError

        try:
            self._sync_from_settings()
            cube_class = self._get_cube_class()
            sandbox = cube_class.connect(sandbox_id, config=self._get_config())
        except SandboxNotFoundError:
            return None
        except ApiError as api_error:
            # OOM/崩溃后处于 Restarting/BackOff 期间 connect 可能短暂报 409/503；
            # 检查控制面确认在自动重启中则等待恢复后重连。
            try:
                info = self.handle_for(sandbox_id).get_info()
            except SandboxNotFoundError:
                return None
            except Exception:
                raise
            if not is_cube_restarting(info):
                raise
            logger.info(
                "[CubeSandbox] Sandbox %s is restarting (%s); waiting for recovery before reconnect",
                sandbox_id,
                cube_restart_state(info),
            )
            try:
                self._wait_for_restart(sandbox_id)
            except CubeSandboxRestartError:
                raise api_error from None
            try:
                return cube_class.connect(sandbox_id, config=self._get_config())
            except SandboxNotFoundError:
                return None

        data = getattr(sandbox, "_data", None)
        if isinstance(data, dict) and is_cube_restarting(data):
            logger.info(
                "[CubeSandbox] Connected sandbox %s while restarting (%s); waiting for running",
                sandbox_id,
                cube_restart_state(data),
            )
            self._wait_for_restart(sandbox_id)
        return sandbox

    def list_user_sandboxes(self, user_id: str) -> list[dict]:
        self._sync_from_settings()
        cube_class = self._get_cube_class()
        config = self._get_config(
            request_timeout=min(self._request_timeout, _CUBE_DISCOVERY_REQUEST_TIMEOUT)
        )
        sandboxes = cube_class.list(config=config)
        result = []
        for item in sandboxes:
            metadata = item.get("metadata") or {}
            if metadata.get("user_id") != user_id:
                continue
            state = str(item.get("state", "")).lower()
            if state not in READY_STATES and not is_cube_restarting(item):
                continue
            if self._template and item.get("templateID") != self._template:
                continue
            result.append(item)
        return sorted(result, key=lambda item: item.get("startedAt") or "", reverse=True)

    def get_sandbox_id(self, sandbox) -> str:
        return sandbox.sandbox_id

    def handle_for(self, sandbox_id: str):
        """A control-plane handle on a sandbox by id.

        Unlike ``get_sandbox`` this never connects: ``connect`` resumes a paused
        sandbox, which must not happen just to pause it again.
        """
        self._sync_from_settings()
        return self._get_cube_class()({"sandboxID": sandbox_id}, config=self._get_config())

    def get_status(self, sandbox_id: str) -> str | None:
        """Control-plane state by id without waking the sandbox. None if it is gone."""
        from cubesandbox import SandboxNotFoundError

        try:
            info = self.handle_for(sandbox_id).get_info()
        except SandboxNotFoundError:
            return None
        return str(info.get("state", "unknown")).lower()

    def get_work_dir(self, sandbox) -> str:
        return "/home/user"

    def pause_sandbox(self, sandbox) -> None:
        try:
            sandbox.pause()
        except Exception as e:
            logger.warning(f"[CubeSandbox] Failed to pause sandbox: {e}")

    def stop_sandbox(self, sandbox) -> None:
        """Pause without destroying the workspace if the provider is unavailable.

        Idempotent: ``on_timeout: pause`` and earlier idle pauses may already
        have landed, and CubeMaster then rejects a second pause with 130400
        "already has pause snapshot" although the sandbox is asleep (issue #1324).
        """
        from cubesandbox import ApiError

        if self._pause_already_landed(sandbox):
            return
        try:
            sandbox.pause()
        except ApiError as e:
            if not _is_already_paused_error(e):
                raise

    def _pause_already_landed(self, sandbox) -> bool:
        """Whether the control plane reports the sandbox asleep; unknown counts as awake."""
        try:
            state = str(sandbox.get_info().get("state", "")).lower()
        except Exception:
            return False
        return state in self.ASLEEP_STATES

    def kill_sandbox(self, sandbox) -> None:
        sandbox.kill()

    def sandbox_is_running(self, sandbox) -> bool:
        try:
            info = sandbox.get_info()
            if is_cube_restarting(info):
                return False
            return str(info.get("state", "")).lower() in READY_STATES
        except Exception:
            return False

    def extend_timeout(self, sandbox, timeout: int) -> None:
        try:
            sandbox.set_timeout(timeout)
        except Exception as e:
            logger.warning("[CubeSandbox] set_timeout(%s) failed: %s", timeout, e)

    def get_sandbox_info(self, sandbox) -> dict:
        try:
            info = sandbox.get_info()
            return {
                "sandbox_id": info.get("sandboxID", self.get_sandbox_id(sandbox)),
                "state": str(info.get("state", "unknown")).lower(),
            }
        except Exception:
            return {"sandbox_id": self.get_sandbox_id(sandbox), "state": "unknown"}


class BoxdSandboxAdapter:
    """boxd machine lifecycle adapter.

    One machine per user, addressed by id. Machines keep their disk and
    processes: ``stop_sandbox`` hibernates, and the next command wakes the
    machine. Machines are always created ``isolated`` because they run
    model-driven code: they never join the org's private network.
    """

    # Statuses in which a machine can take commands (standby and hibernation wake on exec).
    USABLE_STATES = frozenset(
        {"pending", "starting", "running", "suspended", "hibernated", "migrating"}
    )
    # Statuses in which the machine is already asleep or stopped (nothing to hibernate).
    ASLEEP_STATES = frozenset({"hibernated", "stopped"})
    # Statuses that need an explicit start first.
    STOPPED_STATES = frozenset({"stopped"})

    def __init__(
        self,
        api_key: str,
        org: str = "",
        region: str = "",
        snapshot: str = "",
        name_prefix: str = "lambchat",
    ):
        self._api_key = api_key
        self._org = org
        self._region = region
        self._snapshot = snapshot
        self._name_prefix = name_prefix
        self._client: Any = None
        self._client_key: tuple[str, str] | None = None

    def _sync_from_settings(self) -> None:
        from src.kernel.config.base import settings

        self._api_key = settings.BOXD_API_KEY
        self._org = settings.BOXD_ORG
        self._region = settings.BOXD_REGION
        self._snapshot = settings.BOXD_SNAPSHOT
        self._name_prefix = settings.BOXD_NAME_PREFIX

    def _get_client(self):
        """A boxd client for the current key and region (rebuilt when they change)."""
        if not self._api_key:
            raise RuntimeError(
                "BOXD_API_KEY is required when SANDBOX_PLATFORM=boxd. "
                "Create one with `boxd auth keys create lambchat`."
            )
        key = (self._api_key, self._region)
        if self._client is None or self._client_key != key:
            from boxd import Boxd

            previous = self._client
            self._client = Boxd(api_key=self._api_key, region=self._region or None)
            self._client_key = key
            if previous is not None:
                try:
                    previous.close()
                except Exception as e:
                    logger.debug("[boxd] Closing the previous client failed: %s", e)
        return self._client

    def _open_async_client(self):
        from boxd import AsyncBoxd

        return AsyncBoxd(api_key=self._api_key, region=self._region or None)

    def _machine(self, machine_id: str):
        from src.infra.backend.boxd import BoxdMachine

        return BoxdMachine(
            client=self._get_client(),
            machine_id=machine_id,
            open_async=self._open_async_client,
        )

    def machine_for(self, machine_id: str):
        """A handle on a machine by id, without any API call."""
        self._sync_from_settings()
        return self._machine(machine_id)

    def get_status(self, machine_id: str) -> str | None:
        """The machine's status without waking or starting it. None if it is gone."""
        from boxd.errors import NotFoundError

        self._sync_from_settings()
        client: Any = self._get_client()
        try:
            return str(client.machines.get(machine_id).status).lower()
        except NotFoundError:
            return None

    def _machine_name(self) -> str:
        import uuid

        prefix = (self._name_prefix or "lambchat").strip("-") or "lambchat"
        return f"{prefix}-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def _user_label(user_id: str) -> str:
        import hashlib

        return hashlib.sha256(user_id.encode()).hexdigest()[:16]

    def create_sandbox(
        self,
        user_id: str | None = None,
        envs: dict[str, str] | None = None,
        *,
        storage: dict | None = None,
    ) -> tuple[object, str]:
        """Create a machine and wait until it takes commands.

        User environment variables are not stored on the machine; the backend
        sends them with every command instead.
        """
        from src.infra.backend.boxd import BOXD_WORK_DIR

        del envs
        if storage:
            raise RuntimeError("boxd machines keep their own disk; persistent volumes are not used")
        self._sync_from_settings()
        client: Any = self._get_client()
        labels = {"app": "lambchat"}
        if user_id:
            labels["lambchat-user"] = self._user_label(user_id)
        kwargs: dict[str, Any] = {
            "isolated": True,
            "labels": labels,
        }
        if self._org:
            kwargs["org"] = self._org
        if self._region:
            kwargs["region"] = self._region
        if self._snapshot:
            kwargs["from_snapshot"] = self._snapshot
        name = self._machine_name()
        logger.info(
            "[boxd] Creating machine name=%s org=%s region=%s snapshot=%s",
            name,
            self._org or "(key default)",
            self._region or "(default)",
            self._snapshot or "(none)",
        )
        machine = client.machines.create(name, **kwargs)
        client.machines.wait_until_ready(machine.id)
        return self._machine(machine.id), BOXD_WORK_DIR

    def get_sandbox(self, machine_id: str) -> object | None:
        """Reach an existing machine by id; start it if it was stopped. None if it is gone."""
        from boxd.errors import NotFoundError

        self._sync_from_settings()
        client: Any = self._get_client()
        try:
            machine = client.machines.get(machine_id)
        except NotFoundError:
            return None
        status = str(machine.status).lower()
        if status in self.STOPPED_STATES:
            logger.info("[boxd] Starting stopped machine %s", machine_id)
            client.machines.start(machine_id)
            client.machines.wait_until_ready(machine_id)
        elif status not in self.USABLE_STATES:
            logger.warning("[boxd] Machine %s is %s and cannot be used", machine_id, status)
            return None
        return self._machine(machine_id)

    def get_sandbox_id(self, sandbox) -> str:
        return sandbox.machine_id

    def get_work_dir(self, sandbox) -> str:
        from src.infra.backend.boxd import BOXD_WORK_DIR

        return BOXD_WORK_DIR

    def pause_sandbox(self, sandbox) -> None:
        try:
            self.stop_sandbox(sandbox)
        except Exception as e:
            logger.warning("[boxd] Failed to hibernate machine: %s", e)

    def stop_sandbox(self, sandbox) -> None:
        """Hibernate: memory and disk are kept; the next command wakes the machine."""
        sandbox.client.machines.hibernate(sandbox.machine_id)

    def kill_sandbox(self, sandbox) -> None:
        """Delete the machine and its disk."""
        sandbox.client.machines.delete(sandbox.machine_id)

    def sandbox_is_running(self, sandbox) -> bool:
        """True when the machine can take commands (standby and hibernation wake on exec)."""
        try:
            status = str(sandbox.client.machines.get(sandbox.machine_id).status).lower()
        except Exception:
            return False
        return status in self.USABLE_STATES

    def get_sandbox_info(self, sandbox) -> dict:
        try:
            machine = sandbox.client.machines.get(sandbox.machine_id)
            return {"sandbox_id": machine.id, "state": str(machine.status).lower()}
        except Exception:
            return {"sandbox_id": self.get_sandbox_id(sandbox), "state": "unknown"}
