"""Generic channel configuration API router.

Provides endpoints for managing per-user channel configurations.
Supports multiple channel types and multiple instances per channel type.
"""

import inspect
from typing import Any

from fastapi import APIRouter, Depends

from src.api.deps import get_current_user_required, require_permissions
from src.infra.agent.config_storage import get_agent_config_storage
from src.infra.async_utils.blocking import run_blocking_io
from src.infra.channel.channel_storage import ChannelStorage
from src.infra.channel.pubsub import publish_channel_config_changed
from src.infra.channel.registry import get_registry
from src.infra.channel.runtime import SECRET_MASK
from src.infra.logging import get_logger
from src.infra.role.storage import RoleStorage
from src.kernel.errors import AppError, ErrorCode
from src.kernel.exceptions import AuthorizationError, NotFoundError
from src.kernel.schemas.channel import (
    ChannelConfigCreate,
    ChannelConfigResponse,
    ChannelConfigStatus,
    ChannelConfigUpdate,
    ChannelListResponse,
    ChannelType,
    ChannelTypeListResponse,
)
from src.kernel.schemas.user import TokenPayload
from src.kernel.types import Permission

logger = get_logger(__name__)

router = APIRouter()
CHANNEL_LIST_MAX_ITEMS = 200


async def get_channel_storage() -> ChannelStorage:
    """Dependency to get ChannelStorage"""
    return ChannelStorage()


def _is_untouched_secret(value: Any) -> bool:
    """Whether a submitted sensitive field means "keep the stored credential".

    The form echoes the display mask for a secret the user did not retype. Saving
    the mask in its place replaced a working token with ``***`` and left the
    channel polling with a credential that can never succeed (issue #1343).
    """
    return not value or value == SECRET_MASK


async def _validate_agent_id(agent_id: str | None, user: TokenPayload) -> None:
    """Validate that the user has permission to use the specified agent."""
    if not agent_id:
        return

    agent_storage = get_agent_config_storage()

    # Check agent is globally enabled
    if not await agent_storage.is_agent_enabled(agent_id):
        raise AppError(ErrorCode.CHANNEL_AGENT_UNAVAILABLE, args={"agent_id": agent_id})

    # Check agent is allowed for user's roles
    if user.roles:
        role_storage = RoleStorage()
        allowed = set()
        for role in await role_storage.get_by_names(user.roles):
            if role.allowed_agents:
                allowed.update(role.allowed_agents)
        if allowed and agent_id not in allowed:
            raise AppError(ErrorCode.CHANNEL_AGENT_NOT_ALLOWED, args={"agent_id": agent_id})


async def _validate_project_id(project_id: str | None, user: TokenPayload) -> None:
    """Validate that the project exists and belongs to the current user."""
    if not project_id:
        return

    from src.infra.folder.storage import get_project_storage

    project_storage = get_project_storage()
    project = await project_storage.get_by_id(project_id, user.sub)
    if not project:
        raise AppError(ErrorCode.PROJECT_NOT_FOUND, args={"project_id": project_id})


async def _validate_persona_preset_id(persona_preset_id: str | None, user: TokenPayload) -> None:
    """Validate that the selected persona preset is visible to the current user."""
    if not persona_preset_id:
        return

    from src.infra.persona_preset.manager import PersonaPresetManager

    try:
        await PersonaPresetManager().get_preset(
            persona_preset_id,
            user_id=user.sub,
            is_admin=Permission.PERSONA_PRESET_ADMIN in (user.permissions or []),
        )
    except NotFoundError:
        raise AppError(ErrorCode.PERSONA_PRESET_NOT_FOUND)
    except AuthorizationError:
        raise AppError(ErrorCode.PERSONA_PRESET_NOT_ALLOWED)


async def _is_manager_connected(manager, user_id: str, instance_id: str) -> bool:
    distributed_checker = getattr(manager, "is_connected_distributed", None)
    if callable(distributed_checker):
        result = distributed_checker(user_id, instance_id)
        if inspect.isawaitable(result):
            return bool(await result)
        return bool(result)
    return bool(manager.is_connected(user_id, instance_id))


@router.get(
    "/types",
    response_model=ChannelTypeListResponse,
    dependencies=[Depends(require_permissions(Permission.CHANNEL_READ))],
)
async def get_channel_types():
    """Get all available channel types with metadata"""
    registry = get_registry()
    metadata_list = registry.get_channel_metadata()
    return ChannelTypeListResponse(types=metadata_list)


@router.post(
    "/feishu/registrations",
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def start_feishu_registration():
    """Start a one-click Feishu app registration session."""
    try:
        from src.infra.channel.feishu.registration import start_registration

        session = await run_blocking_io(start_registration, timeout=5.0)
        return session.to_dict(include_secret=False)
    except ImportError as e:
        raise AppError(ErrorCode.CHANNEL_LARK_UNAVAILABLE, message=str(e))


@router.get(
    "/feishu/registrations/{session_id}",
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def get_feishu_registration(session_id: str):
    """Poll a one-click Feishu app registration session."""
    from src.infra.channel.feishu.registration import get_registration

    session = await run_blocking_io(get_registration, session_id, timeout=5.0)
    if not session:
        raise AppError(ErrorCode.REGISTRATION_SESSION_NOT_FOUND)
    return session.to_dict(include_secret=session.status == "success")


@router.post(
    "/weixin/registrations",
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def start_weixin_registration():
    """发起微信 iLink 扫码登录，返回二维码。"""
    from src.infra.channel.weixin import provider as weixin_provider

    client = await weixin_provider.get_client()
    try:
        session = await weixin_provider.begin_qr_registration(client)
    except Exception as e:
        raise AppError(ErrorCode.CHANNEL_ERROR, message=str(e)) from e
    return session


@router.get(
    "/weixin/registrations/{qr_code}",
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def get_weixin_registration(qr_code: str):
    """轮询微信扫码状态；成功返回 bot_token（前端自动回填）。"""
    from src.infra.channel.weixin import provider as weixin_provider

    client = await weixin_provider.get_client()
    try:
        result = await weixin_provider.poll_qr_registration(client, qr_code)
    except Exception as e:
        raise AppError(ErrorCode.CHANNEL_ERROR, message=str(e)) from e
    return result


@router.delete(
    "/feishu/registrations/{session_id}",
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def cancel_feishu_registration(session_id: str):
    """Cancel a one-click Feishu app registration session."""
    from src.infra.channel.feishu.registration import cancel_registration

    if not await run_blocking_io(cancel_registration, session_id, timeout=5.0):
        raise AppError(ErrorCode.REGISTRATION_SESSION_NOT_FOUND)
    return {"cancelled": True}


@router.get(
    "/",
    response_model=ChannelListResponse,
    dependencies=[Depends(require_permissions(Permission.CHANNEL_READ))],
)
async def list_user_channels(
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """List all configured channel instances for current user"""
    registry = get_registry()
    total_configs = await storage.count_user_configs(user.sub)
    if total_configs > CHANNEL_LIST_MAX_ITEMS:
        raise AppError(ErrorCode.CHANNEL_LIST_LIMIT, args={"max": CHANNEL_LIST_MAX_ITEMS})
    configs = await storage.list_user_configs(user.sub)

    responses = []
    for config in configs:
        try:
            channel_type = ChannelType(config.get("channel_type"))
            metadata = registry.get_channel_class(channel_type)
            if metadata:
                meta = metadata.get_metadata()
                responses.append(
                    storage.build_response_from_config(config, channel_type, user.sub, meta)
                )
        except ValueError:
            # Unknown channel type, skip
            continue

    return ChannelListResponse(channels=responses)


@router.get(
    "/{channel_type}",
    response_model=ChannelListResponse,
    dependencies=[Depends(require_permissions(Permission.CHANNEL_READ))],
)
async def list_channel_instances(
    channel_type: ChannelType,
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """List all instances of a specific channel type"""
    registry = get_registry()
    channel_class = registry.get_channel_class(channel_type)
    if not channel_class:
        raise AppError(ErrorCode.UNKNOWN_CHANNEL_TYPE, args={"type": channel_type})

    total_configs = await storage.count_user_configs_by_type(user.sub, channel_type)
    if total_configs > CHANNEL_LIST_MAX_ITEMS:
        raise AppError(ErrorCode.CHANNEL_LIST_LIMIT, args={"max": CHANNEL_LIST_MAX_ITEMS})

    configs = await storage.list_user_configs_by_type(user.sub, channel_type)

    metadata = channel_class.get_metadata()
    responses = []
    for config in configs:
        responses.append(
            storage.build_response_from_config(config, channel_type, user.sub, metadata)
        )

    return ChannelListResponse(channels=responses)


@router.get(
    "/{channel_type}/{instance_id}",
    response_model=ChannelConfigResponse,
    dependencies=[Depends(require_permissions(Permission.CHANNEL_READ))],
)
async def get_channel_instance(
    channel_type: ChannelType,
    instance_id: str,
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """Get a specific channel instance"""
    registry = get_registry()
    channel_class = registry.get_channel_class(channel_type)
    if not channel_class:
        raise AppError(ErrorCode.UNKNOWN_CHANNEL_TYPE, args={"type": channel_type})

    config = await storage.get_config(user.sub, channel_type, instance_id)
    if not config:
        raise AppError(ErrorCode.CHANNEL_INSTANCE_NOT_FOUND)

    metadata = channel_class.get_metadata()
    return storage.build_response_from_config(config, channel_type, user.sub, metadata)


@router.post(
    "/{channel_type}",
    response_model=ChannelConfigResponse,
    status_code=201,
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def create_channel_instance(
    channel_type: ChannelType,
    data: ChannelConfigCreate,
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """Create a new channel instance"""
    if data.channel_type != channel_type:
        raise AppError(
            ErrorCode.CHANNEL_TYPE_MISMATCH,
            args={"expected": channel_type, "actual": data.channel_type},
        )

    if not data.name or not data.name.strip():
        raise AppError(ErrorCode.INSTANCE_NAME_REQUIRED)

    # Check channel limit from user roles
    max_channels = None  # Default: no limit
    if user.roles:
        role_storage = RoleStorage()
        for role in await role_storage.get_by_names(user.roles):
            if role.limits and role.limits.max_channels is not None:
                # Get the minimum limit among all roles (most restrictive)
                if max_channels is None or role.limits.max_channels < max_channels:
                    max_channels = role.limits.max_channels

    if max_channels is not None and max_channels >= 0:
        existing_channel_count = await storage.count_user_configs(user.sub)
        if existing_channel_count >= max_channels:
            raise AppError(ErrorCode.CHANNEL_LIMIT_REACHED, args={"max": max_channels})

    registry = get_registry()
    channel_class = registry.get_channel_class(channel_type)
    if not channel_class:
        raise AppError(ErrorCode.UNKNOWN_CHANNEL_TYPE, args={"type": channel_type})

    metadata = channel_class.get_metadata()
    from src.api.routes.chat_configuration import validate_chat_configuration

    # A mask is only meaningful as "unchanged"; a new instance has nothing to keep.
    if any(
        field.get("sensitive") and data.config.get(field["name"]) == SECRET_MASK
        for field in metadata.get("config_fields", [])
    ):
        raise AppError(ErrorCode.CHANNEL_ERROR, message="Masked placeholder is not a valid secret")

    validate_chat_configuration(registry, channel_type, data.config)

    from src.api.routes.channel_runtime_configuration import validate_runtime_configuration

    runtime_config = await validate_runtime_configuration(data.runtime_config, user.sub)

    # Validate agent_id against user permissions
    if not runtime_config.get("assistant_id"):
        await _validate_agent_id(data.agent_id, user)
        await _validate_project_id(data.project_id, user)
        await _validate_persona_preset_id(data.persona_preset_id, user)

    try:
        config = await storage.create_config(
            user_id=user.sub,
            channel_type=channel_type,
            config=data.config,
            name=data.name.strip(),
            agent_id=data.agent_id,
            model_id=data.model_id,
            project_id=data.project_id,
            team_id=data.team_id,
            persona_preset_id=data.persona_preset_id,
            runtime_config=runtime_config,
        )

        # Reload the channel client if manager exists
        manager_class = registry.get_manager_class(channel_type)
        if manager_class:
            try:
                manager = manager_class.get_instance()
                await manager.reload_user(user.sub, config.get("instance_id"))
            except Exception as e:
                logger.warning(f"Failed to reload {channel_type} client: {e}")

        await publish_channel_config_changed(
            user_id=user.sub,
            channel_type=channel_type.value,
            channel_instance_id=config.get("instance_id"),
            action="created",
        )

        return await storage.get_response(
            user.sub, channel_type, config.get("instance_id"), metadata
        )
    except ValueError as e:
        raise AppError(ErrorCode.CHANNEL_ERROR, message=str(e))


@router.put(
    "/{channel_type}/{instance_id}",
    response_model=ChannelConfigResponse,
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def update_channel_instance(
    channel_type: ChannelType,
    instance_id: str,
    data: ChannelConfigUpdate,
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """Update a specific channel instance"""
    registry = get_registry()
    channel_class = registry.get_channel_class(channel_type)
    if not channel_class:
        raise AppError(ErrorCode.UNKNOWN_CHANNEL_TYPE, args={"type": channel_type})

    metadata = channel_class.get_metadata()

    # Get existing config to merge with updates
    existing = await storage.get_config(user.sub, channel_type, instance_id)
    if not existing:
        raise AppError(ErrorCode.CHANNEL_INSTANCE_NOT_FOUND)

    # Merge configs: an empty or masked sensitive field keeps the stored value
    merged_config = {**existing, **data.config}
    for field in metadata.get("config_fields", []):
        if field.get("sensitive") and _is_untouched_secret(data.config.get(field["name"])):
            merged_config[field["name"]] = existing.get(field["name"])

    from src.api.routes.chat_configuration import validate_chat_configuration

    validate_chat_configuration(registry, channel_type, merged_config)

    from src.api.routes.channel_runtime_configuration import validate_runtime_configuration

    runtime_config = (
        await validate_runtime_configuration(
            data.runtime_config, user.sub, existing.get("runtime_config")
        )
        if "runtime_config" in data.model_fields_set
        else ...
    )

    effective_runtime = (
        existing.get("runtime_config") or {} if runtime_config is ... else runtime_config
    )
    if not effective_runtime.get("assistant_id"):
        # Unbinding revives stored choices, so validate those even if omitted by the UI.
        unbinding = bool((existing.get("runtime_config") or {}).get("assistant_id"))
        for field, validate in (
            ("agent_id", _validate_agent_id),
            ("project_id", _validate_project_id),
            ("persona_preset_id", _validate_persona_preset_id),
        ):
            if unbinding or field in data.model_fields_set:
                await validate(
                    getattr(data, field) if field in data.model_fields_set else existing.get(field),
                    user,
                )

    # Validate agent_id if explicitly provided in the request
    agent_id_value: str | None = ...  # type: ignore[assignment]
    if "agent_id" in data.model_fields_set:
        agent_id_value = data.agent_id
    else:
        agent_id_value = ...  # type: ignore[assignment]

    # Handle model_id with same ellipsis pattern
    model_id_value: str | None = ...  # type: ignore[assignment]
    if "model_id" in data.model_fields_set:
        model_id_value = data.model_id
    else:
        model_id_value = ...  # type: ignore[assignment]

    # Handle project_id with same ellipsis pattern
    project_id_value: str | None = ...  # type: ignore[assignment]
    if "project_id" in data.model_fields_set:
        project_id_value = data.project_id
    else:
        project_id_value = ...  # type: ignore[assignment]

    # Handle team_id with same ellipsis pattern
    team_id_value: str | None = ...  # type: ignore[assignment]
    if "team_id" in data.model_fields_set:
        team_id_value = data.team_id
    else:
        team_id_value = ...  # type: ignore[assignment]

    # Handle persona_preset_id with same ellipsis pattern
    persona_preset_id_value: str | None = ...  # type: ignore[assignment]
    if "persona_preset_id" in data.model_fields_set:
        persona_preset_id_value = data.persona_preset_id
    else:
        persona_preset_id_value = ...  # type: ignore[assignment]

    config = await storage.update_config(
        user_id=user.sub,
        channel_type=channel_type,
        config=merged_config,
        instance_id=instance_id,
        enabled=data.enabled,
        agent_id=agent_id_value,
        model_id=model_id_value,
        project_id=project_id_value,
        team_id=team_id_value,
        persona_preset_id=persona_preset_id_value,
        runtime_config=runtime_config,
    )

    if not config:
        raise AppError(ErrorCode.CHANNEL_INSTANCE_NOT_FOUND)

    # Reload the channel client
    manager_class = registry.get_manager_class(channel_type)
    if manager_class:
        try:
            manager = manager_class.get_instance()
            await manager.reload_user(user.sub, instance_id)
        except Exception as e:
            logger.warning(f"Failed to reload {channel_type} client: {e}")

    await publish_channel_config_changed(
        user_id=user.sub,
        channel_type=channel_type.value,
        channel_instance_id=instance_id,
        action="updated",
    )

    return await storage.get_response(user.sub, channel_type, instance_id, metadata)


@router.delete(
    "/{channel_type}/{instance_id}",
    dependencies=[Depends(require_permissions(Permission.CHANNEL_DELETE))],
)
async def delete_channel_instance(
    channel_type: ChannelType,
    instance_id: str,
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """Delete a specific channel instance"""
    registry = get_registry()
    channel_class = registry.get_channel_class(channel_type)
    if not channel_class:
        raise AppError(ErrorCode.UNKNOWN_CHANNEL_TYPE, args={"type": channel_type})

    # Check if instance exists
    existing = await storage.get_config(user.sub, channel_type, instance_id)
    if not existing:
        raise AppError(ErrorCode.CHANNEL_INSTANCE_NOT_FOUND)

    # Delete config first, then stop the running channel
    # (must delete before reload, otherwise reload sees the config and restarts it)
    deleted = await storage.delete_config(user.sub, channel_type, instance_id)
    if not deleted:
        raise AppError(ErrorCode.CHANNEL_INSTANCE_NOT_FOUND)

    # Stop the channel client after config is removed
    manager_class = registry.get_manager_class(channel_type)
    if manager_class:
        try:
            manager = manager_class.get_instance()
            await manager.reload_user(user.sub, instance_id)
        except Exception as e:
            logger.error(
                f"Failed to stop {channel_type} client for user {user.sub}, instance {instance_id}. "
                f"The channel may still be running. Error: {e}"
            )

    await publish_channel_config_changed(
        user_id=user.sub,
        channel_type=channel_type.value,
        channel_instance_id=instance_id,
        action="deleted",
    )

    return {"message": "Channel instance deleted successfully"}


@router.get(
    "/{channel_type}/{instance_id}/status",
    response_model=ChannelConfigStatus,
    dependencies=[Depends(require_permissions(Permission.CHANNEL_READ))],
)
async def get_channel_instance_status(
    channel_type: ChannelType,
    instance_id: str,
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """Get connection status for a specific channel instance"""
    registry = get_registry()
    channel_class = registry.get_channel_class(channel_type)
    if not channel_class:
        raise AppError(ErrorCode.UNKNOWN_CHANNEL_TYPE, args={"type": channel_type})

    # Check if instance exists
    config = await storage.get_config(user.sub, channel_type, instance_id)
    if not config:
        raise AppError(ErrorCode.CHANNEL_INSTANCE_NOT_FOUND)

    status = await storage.get_status(user.sub, channel_type, instance_id)

    # Update connection status from channel manager
    manager_class = registry.get_manager_class(channel_type)
    if manager_class:
        try:
            manager = manager_class.get_instance()
            connected = await _is_manager_connected(manager, user.sub, instance_id)
            status.connected = connected
        except Exception as e:
            logger.warning(
                "Failed to refresh %s channel status for user %s, instance %s: %s",
                channel_type.value,
                user.sub,
                instance_id,
                e,
            )

    return status


@router.post(
    "/{channel_type}/{instance_id}/test",
    dependencies=[Depends(require_permissions(Permission.CHANNEL_WRITE))],
)
async def test_channel_instance_connection(
    channel_type: ChannelType,
    instance_id: str,
    user: TokenPayload = Depends(get_current_user_required),
    storage: ChannelStorage = Depends(get_channel_storage),
):
    """Test connection for a specific channel instance"""
    registry = get_registry()
    channel_class = registry.get_channel_class(channel_type)
    if not channel_class:
        raise AppError(ErrorCode.UNKNOWN_CHANNEL_TYPE, args={"type": channel_type})

    config = await storage.get_config(user.sub, channel_type, instance_id)
    if not config:
        raise AppError(ErrorCode.CHANNEL_INSTANCE_NOT_FOUND)

    if not config.get("enabled", True):
        raise AppError(ErrorCode.CHANNEL_INSTANCE_DISABLED)

    # Check if connected; if not, attempt to start the channel
    manager_class = registry.get_manager_class(channel_type)
    if manager_class:
        try:
            manager = manager_class.get_instance()
            connected = await _is_manager_connected(manager, user.sub, instance_id)

            if not connected:
                await manager.reload_user(user.sub, instance_id)
                connected = await _is_manager_connected(manager, user.sub, instance_id)

            if connected:
                return {
                    "success": True,
                    "message": f"{channel_type} channel is connected",
                }
            else:
                return {
                    "success": False,
                    "message": f"{channel_type} channel is not connected. Check logs for errors.",
                }
        except AppError:
            raise
        except Exception as e:
            raise AppError(ErrorCode.CHANNEL_ERROR, message=str(e)) from e

    raise AppError(ErrorCode.CHANNEL_ERROR, message="Channel manager not available")
