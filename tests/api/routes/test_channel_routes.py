from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.api.routes import channels as channels_route
from src.infra.channel.feishu import registration as feishu_registration
from src.kernel.errors import AppError
from src.kernel.schemas.channel import ChannelConfigCreate, ChannelConfigUpdate, ChannelType


class _FakeChannelClass:
    @staticmethod
    def get_metadata() -> dict:
        return {"config_fields": [], "capabilities": []}


class _FakeRegistry:
    def __init__(self, manager_class=None) -> None:
        self._manager_class = manager_class

    def get_channel_class(self, channel_type: ChannelType):
        return _FakeChannelClass

    def get_manager_class(self, channel_type: ChannelType):
        return self._manager_class


class _FakeStorage:
    def build_response_from_config(self, config, channel_type, user_id, metadata):
        from src.infra.channel.channel_storage import ChannelStorage

        return ChannelStorage().build_response_from_config(config, channel_type, user_id, metadata)

    def __init__(self) -> None:
        self.create_calls = 0
        self.update_calls = 0
        self.last_create_kwargs = {}
        self.last_update_kwargs = {}

    async def create_config(self, **kwargs):
        self.create_calls += 1
        self.last_create_kwargs = kwargs
        return {"instance_id": "instance-1"}

    async def get_config(self, user_id: str, channel_type: ChannelType, instance_id: str):
        return {"app_id": "app-1", "enabled": True}

    async def update_config(self, **kwargs):
        self.update_calls += 1
        self.last_update_kwargs = kwargs
        return {"instance_id": "instance-1"}

    async def get_response(
        self, user_id: str, channel_type: ChannelType, instance_id: str, metadata
    ):
        return SimpleNamespace(instance_id=instance_id)

    async def get_status(self, user_id: str, channel_type: ChannelType, instance_id: str):
        return SimpleNamespace(channel_type=channel_type, enabled=True, connected=False)


class _FakeLimitStorage(_FakeStorage):
    def __init__(self, count: int) -> None:
        super().__init__()
        self.count = count
        self.count_calls: list[str] = []
        self.list_calls = 0

    async def count_user_configs(self, user_id: str) -> int:
        self.count_calls.append(user_id)
        return self.count

    async def list_user_configs(self, user_id: str):
        self.list_calls += 1
        raise AssertionError("channel limit check should count configs without loading them")


class _FakeTypedListStorage(_FakeStorage):
    def __init__(self) -> None:
        super().__init__()
        self.typed_calls: list[tuple[str, ChannelType]] = []
        self.typed_count_calls: list[tuple[str, ChannelType]] = []
        self.list_calls = 0

    async def list_user_configs(self, user_id: str):
        self.list_calls += 1
        raise AssertionError("typed channel list should not load every channel config")

    async def count_user_configs_by_type(self, user_id: str, channel_type: ChannelType) -> int:
        self.typed_count_calls.append((user_id, channel_type))
        return 1

    async def list_user_configs_by_type(self, user_id: str, channel_type: ChannelType):
        self.typed_calls.append((user_id, channel_type))
        return [
            {
                "channel_type": channel_type.value,
                "instance_id": "instance-1",
                "name": "Feishu",
                "enabled": True,
                "app_id": "app-1",
                "app_secret": "secret",
            }
        ]


class _FakeListLimitStorage(_FakeStorage):
    def __init__(self, count: int, typed_count: int | None = None) -> None:
        super().__init__()
        self.count = count
        self.typed_count = count if typed_count is None else typed_count
        self.count_calls: list[str] = []
        self.typed_count_calls: list[tuple[str, ChannelType]] = []
        self.list_calls = 0
        self.typed_list_calls = 0

    async def count_user_configs(self, user_id: str) -> int:
        self.count_calls.append(user_id)
        return self.count

    async def count_user_configs_by_type(self, user_id: str, channel_type: ChannelType) -> int:
        self.typed_count_calls.append((user_id, channel_type))
        return self.typed_count

    async def list_user_configs(self, user_id: str):
        self.list_calls += 1
        raise AssertionError("oversized channel list should be rejected before loading configs")

    async def list_user_configs_by_type(self, user_id: str, channel_type: ChannelType):
        self.typed_list_calls += 1
        raise AssertionError(
            "oversized typed channel list should be rejected before loading configs"
        )


class _FakeRoleStorage:
    async def get_by_names(self, names):
        assert names == ["limited"]
        return [SimpleNamespace(limits=SimpleNamespace(max_channels=1))]


class _FakeSingleAgentStorage:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.checked_ids: list[str] = []

    async def is_agent_enabled(self, agent_id: str) -> bool:
        self.checked_ids.append(agent_id)
        return self.enabled

    async def get_enabled_agent_ids(self):
        raise AssertionError("agent validation should not load all enabled agent ids")


class _FakeManager:
    def __init__(self) -> None:
        self.reload_calls: list[tuple[str, str]] = []
        self.connected = False

    def is_connected(self, user_id: str, instance_id: str) -> bool:
        return self.connected

    async def reload_user(self, user_id: str, instance_id: str) -> bool:
        self.reload_calls.append((user_id, instance_id))
        self.connected = True
        return True


class _FakeDistributedManager(_FakeManager):
    def __init__(self) -> None:
        super().__init__()
        self.distributed_calls: list[tuple[str, str]] = []

    async def is_connected_distributed(self, user_id: str, instance_id: str) -> bool:
        self.distributed_calls.append((user_id, instance_id))
        return True


class _FakeProjectStorage:
    async def get_by_id(self, project_id: str, user_id: str):
        return None


class _FakePersonaManager:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []

    async def get_preset(self, preset_id: str, *, user_id: str, is_admin: bool):
        self.calls.append((preset_id, user_id, is_admin))
        return SimpleNamespace(id=preset_id)


@pytest.mark.asyncio
async def test_validate_persona_preset_id_detects_admin_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _FakePersonaManager()
    monkeypatch.setattr(
        "src.infra.persona_preset.manager.PersonaPresetManager",
        lambda: manager,
    )

    await channels_route._validate_persona_preset_id(
        "persona-1",
        SimpleNamespace(
            sub="admin-1",
            permissions=["persona_preset:admin"],
        ),
    )

    assert manager.calls == [("persona-1", "admin-1", True)]


@pytest.mark.asyncio
async def test_validate_agent_id_checks_single_agent_without_loading_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_storage = _FakeSingleAgentStorage(enabled=True)
    monkeypatch.setattr(channels_route, "get_agent_config_storage", lambda: agent_storage)

    await channels_route._validate_agent_id(
        "agent-1",
        SimpleNamespace(roles=[]),
    )

    assert agent_storage.checked_ids == ["agent-1"]


@pytest.mark.asyncio
async def test_create_channel_rejects_unknown_project_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(
        "src.infra.folder.storage.get_project_storage",
        lambda: _FakeProjectStorage(),
    )
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    with pytest.raises(AppError) as exc_info:
        await channels_route.create_channel_instance(
            ChannelType.FEISHU,
            ChannelConfigCreate(
                channel_type=ChannelType.FEISHU,
                name="Feishu",
                config={},
                project_id="missing-project",
            ),
            user=SimpleNamespace(sub="user-1", roles=[]),
            storage=storage,
        )

    assert exc_info.value.error_code.code == "project_not_found"
    assert exc_info.value.http_status == 404
    assert storage.create_calls == 0


@pytest.mark.asyncio
async def test_update_channel_rejects_unknown_project_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(
        "src.infra.folder.storage.get_project_storage",
        lambda: _FakeProjectStorage(),
    )
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    with pytest.raises(AppError) as exc_info:
        await channels_route.update_channel_instance(
            ChannelType.FEISHU,
            "instance-1",
            ChannelConfigUpdate(config={}, project_id="missing-project"),
            user=SimpleNamespace(sub="user-1", roles=[]),
            storage=storage,
        )

    assert exc_info.value.error_code.code == "project_not_found"
    assert exc_info.value.http_status == 404
    assert storage.update_calls == 0


@pytest.mark.asyncio
async def test_create_channel_persists_persona_preset_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(channels_route, "_validate_persona_preset_id", _async_noop)
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    await channels_route.create_channel_instance(
        ChannelType.FEISHU,
        ChannelConfigCreate(
            channel_type=ChannelType.FEISHU,
            name="Feishu",
            config={},
            persona_preset_id="persona-1",
        ),
        user=SimpleNamespace(sub="user-1", roles=[], permissions=[]),
        storage=storage,
    )

    assert storage.last_create_kwargs["persona_preset_id"] == "persona-1"


@pytest.mark.asyncio
async def test_create_channel_persists_team_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(channels_route, "_validate_agent_id", _async_noop)
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    await channels_route.create_channel_instance(
        ChannelType.FEISHU,
        ChannelConfigCreate(
            channel_type=ChannelType.FEISHU,
            name="Feishu",
            config={},
            agent_id="team",
            team_id="team-1",
        ),
        user=SimpleNamespace(sub="user-1", roles=[], permissions=[]),
        storage=storage,
    )

    assert storage.last_create_kwargs["team_id"] == "team-1"


@pytest.mark.asyncio
async def test_create_channel_limit_counts_configs_without_loading_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeLimitStorage(count=1)
    monkeypatch.setattr(channels_route, "RoleStorage", lambda: _FakeRoleStorage())
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    with pytest.raises(AppError) as exc_info:
        await channels_route.create_channel_instance(
            ChannelType.FEISHU,
            ChannelConfigCreate(
                channel_type=ChannelType.FEISHU,
                name="Feishu",
                config={},
            ),
            user=SimpleNamespace(sub="user-1", roles=["limited"]),
            storage=storage,
        )

    assert exc_info.value.error_code.code == "channel_limit_reached"
    assert exc_info.value.http_status == 400
    assert storage.count_calls == ["user-1"]
    assert storage.list_calls == 0


@pytest.mark.asyncio
async def test_list_channel_instances_filters_in_storage() -> None:
    storage = _FakeTypedListStorage()

    response = await channels_route.list_channel_instances(
        ChannelType.FEISHU,
        user=SimpleNamespace(sub="user-1"),
        storage=storage,
    )

    assert storage.typed_calls == [("user-1", ChannelType.FEISHU)]
    assert storage.list_calls == 0
    assert [channel.id for channel in response.channels] == ["instance-1"]


@pytest.mark.asyncio
async def test_list_user_channels_rejects_oversized_lists_before_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(channels_route, "CHANNEL_LIST_MAX_ITEMS", 2, raising=False)
    storage = _FakeListLimitStorage(count=3)

    with pytest.raises(AppError) as exc_info:
        await channels_route.list_user_channels(
            user=SimpleNamespace(sub="user-1"),
            storage=storage,
        )

    assert exc_info.value.error_code.code == "channel_list_limit"
    assert exc_info.value.http_status == 413
    assert storage.count_calls == ["user-1"]
    assert storage.list_calls == 0


@pytest.mark.asyncio
async def test_list_channel_instances_rejects_oversized_lists_before_loading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(channels_route, "CHANNEL_LIST_MAX_ITEMS", 2, raising=False)
    storage = _FakeListLimitStorage(count=0, typed_count=3)

    with pytest.raises(AppError) as exc_info:
        await channels_route.list_channel_instances(
            ChannelType.FEISHU,
            user=SimpleNamespace(sub="user-1"),
            storage=storage,
        )

    assert exc_info.value.error_code.code == "channel_list_limit"
    assert exc_info.value.http_status == 413
    assert storage.typed_count_calls == [("user-1", ChannelType.FEISHU)]
    assert storage.typed_list_calls == 0


@pytest.mark.asyncio
async def test_update_channel_persists_explicit_persona_preset_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(channels_route, "_validate_persona_preset_id", _async_noop)
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    await channels_route.update_channel_instance(
        ChannelType.FEISHU,
        "instance-1",
        ChannelConfigUpdate(config={}, persona_preset_id="persona-2"),
        user=SimpleNamespace(sub="user-1", roles=[], permissions=[]),
        storage=storage,
    )

    assert storage.last_update_kwargs["persona_preset_id"] == "persona-2"


@pytest.mark.asyncio
async def test_update_channel_persists_explicit_team_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    await channels_route.update_channel_instance(
        ChannelType.FEISHU,
        "instance-1",
        ChannelConfigUpdate(config={}, team_id="team-2"),
        user=SimpleNamespace(sub="user-1", roles=[], permissions=[]),
        storage=storage,
    )

    assert storage.last_update_kwargs["team_id"] == "team-2"


@pytest.mark.asyncio
async def test_status_reports_disconnected_without_reloading_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    manager = _FakeManager()
    manager.connected = False
    manager_class = type(
        "_StatusManagerClass",
        (),
        {"get_instance": classmethod(lambda cls: manager)},
    )
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry(manager_class))

    status = await channels_route.get_channel_instance_status(
        ChannelType.FEISHU,
        "instance-1",
        user=SimpleNamespace(sub="user-1", roles=[]),
        storage=storage,
    )

    assert manager.reload_calls == []
    assert status.connected is False


@pytest.mark.asyncio
async def test_status_uses_distributed_channel_connection_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    manager = _FakeDistributedManager()
    manager_class = type(
        "_DistributedStatusManagerClass",
        (),
        {"get_instance": classmethod(lambda cls: manager)},
    )
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry(manager_class))

    status = await channels_route.get_channel_instance_status(
        ChannelType.FEISHU,
        "instance-1",
        user=SimpleNamespace(sub="user-1", roles=[]),
        storage=storage,
    )

    assert manager.distributed_calls == [("user-1", "instance-1")]
    assert manager.reload_calls == []
    assert status.connected is True


@pytest.mark.asyncio
async def test_status_does_not_reload_disconnected_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    manager = _FakeManager()
    manager.connected = False
    manager_class = type(
        "_StatusManagerClassNoReload",
        (),
        {"get_instance": classmethod(lambda cls: manager)},
    )
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry(manager_class))

    status = await channels_route.get_channel_instance_status(
        ChannelType.FEISHU,
        "instance-1",
        user=SimpleNamespace(sub="user-1", roles=[]),
        storage=storage,
    )

    assert manager.reload_calls == []
    assert status.connected is False


@pytest.mark.asyncio
async def test_start_feishu_registration_returns_without_polling_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = feishu_registration.FeishuRegistrationSession(id="session-1")

    async def _sleep_should_not_be_called(_delay: float) -> None:
        raise AssertionError("start_feishu_registration should return immediately")

    monkeypatch.setattr(feishu_registration, "start_registration", lambda: session)
    monkeypatch.setattr("asyncio.sleep", _sleep_should_not_be_called)

    response = await channels_route.start_feishu_registration()

    assert response["session_id"] == "session-1"
    assert response["status"] == "pending"


async def _async_noop(*args, **kwargs) -> None:
    return None


async def test_bound_assistant_ignores_legacy_configuration_but_unbinding_revalidates(monkeypatch):
    from unittest.mock import AsyncMock

    from src.infra.assistant.store import AssistantStore

    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)
    monkeypatch.setattr(
        AssistantStore, "get", AsyncMock(return_value=SimpleNamespace(status="active"))
    )
    validate = AsyncMock(side_effect=AppError(channels_route.ErrorCode.PROJECT_NOT_FOUND))
    monkeypatch.setattr(channels_route, "_validate_project_id", validate)
    await channels_route.update_channel_instance(
        ChannelType.FEISHU,
        "instance-1",
        ChannelConfigUpdate(
            config={}, project_id="retired", runtime_config={"assistant_id": "helper"}
        ),
        user=SimpleNamespace(sub="user-1", roles=[], permissions=[]),
        storage=storage,
    )
    validate.assert_not_awaited()
    assert storage.last_update_kwargs["project_id"] == "retired"
    monkeypatch.setattr(
        storage,
        "get_config",
        AsyncMock(
            return_value={"project_id": "retired", "runtime_config": {"assistant_id": "helper"}}
        ),
    )
    with pytest.raises(AppError):
        await channels_route.update_channel_instance(
            ChannelType.FEISHU,
            "instance-1",
            ChannelConfigUpdate(config={}, runtime_config={"assistant_id": None}),
            user=SimpleNamespace(sub="user-1", roles=[], permissions=[]),
            storage=storage,
        )
    validate.assert_awaited_once_with(
        "retired", SimpleNamespace(sub="user-1", roles=[], permissions=[])
    )


class _FakeSecretChannelClass:
    @staticmethod
    def get_metadata() -> dict:
        return {
            "config_fields": [{"name": "bot_token", "required": True, "sensitive": True}],
            "capabilities": [],
        }


class _FakeSecretRegistry(_FakeRegistry):
    def get_channel_class(self, channel_type: ChannelType):
        return _FakeSecretChannelClass


class _FakeSecretStorage(_FakeStorage):
    async def get_config(self, user_id: str, channel_type: ChannelType, instance_id: str):
        return {"bot_token": "real-token", "enabled": True}


@pytest.mark.asyncio
async def test_update_channel_keeps_secret_when_the_form_resubmits_the_display_mask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # issue #1343: the form shows "***" for a stored secret; saving the form again
    # must keep the real credential instead of storing the mask in its place.
    storage = _FakeSecretStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeSecretRegistry())
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    await channels_route.update_channel_instance(
        ChannelType.WEIXIN,
        "instance-1",
        ChannelConfigUpdate(config={"bot_token": "***"}),
        user=SimpleNamespace(sub="user-1", roles=[], permissions=[]),
        storage=storage,
    )

    assert storage.last_update_kwargs["config"]["bot_token"] == "real-token"


@pytest.mark.asyncio
async def test_create_channel_rejects_masked_secret_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _FakeStorage()
    monkeypatch.setattr(channels_route, "get_registry", lambda: _FakeSecretRegistry())
    monkeypatch.setattr(channels_route, "publish_channel_config_changed", _async_noop)

    with pytest.raises(AppError) as exc_info:
        await channels_route.create_channel_instance(
            ChannelType.WEIXIN,
            ChannelConfigCreate(
                channel_type=ChannelType.WEIXIN, name="Weixin", config={"bot_token": "***"}
            ),
            user=SimpleNamespace(sub="user-1", roles=[]),
            storage=storage,
        )

    assert exc_info.value.error_code.code == "channel_error"
    assert storage.create_calls == 0
