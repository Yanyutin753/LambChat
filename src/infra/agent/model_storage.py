"""
Model 配置存储层

提供 Model 配置的数据库操作：
- 模型的 CRUD
- 存储在 MongoDB
"""

from collections.abc import Iterable
from typing import Any, Optional

from pydantic import ValidationError
from pymongo import UpdateOne

from src.infra.async_utils import run_long_blocking_io
from src.infra.logging import get_logger
from src.infra.mcp.encryption import DecryptionError, decrypt_value, encrypt_value
from src.infra.utils.datetime import utc_now, utc_now_iso
from src.kernel.config import settings
from src.kernel.schemas.model import ModelConfig

# MongoDB 集合名称
_COLL_MODELS = "model_configs"
_PLAINTEXT_KEY_MIGRATION_BATCH_SIZE = 100
MODEL_BULK_WRITE_BATCH_SIZE = 100
MODEL_RESTRICTED_LIST_LIMIT = 100
MODEL_LIST_LIMIT = 500
logger = get_logger(__name__)


async def _bulk_write_in_batches(collection: Any, operations: list[Any]) -> None:
    for start in range(0, len(operations), MODEL_BULK_WRITE_BATCH_SIZE):
        batch = operations[start : start + MODEL_BULK_WRITE_BATCH_SIZE]
        if batch:
            await collection.bulk_write(batch)


class ModelStorage:
    """
    Model 配置存储类

    使用 MongoDB 存储配置数据：
    - 模型配置 (collection: model_configs)
    """

    def __init__(self):
        self._collection: Optional[Any] = None

    def _get_collection(self):
        """延迟加载 MongoDB 集合"""
        if self._collection is None:
            from src.infra.storage.mongodb import get_mongo_client

            client = get_mongo_client()
            db = client[settings.MONGODB_DB]
            self._collection = db[_COLL_MODELS]
        return self._collection

    async def record_channel_failure(self, config_id: str, status: int) -> None:
        await self._get_collection().update_one(
            {"id": config_id}, {"$inc": {f"channel_failures.{status}": 1}}
        )

    async def ensure_indexes(self):
        """创建必要的 MongoDB 索引"""
        await self._get_collection().create_index("id", unique=True)
        # value 不再唯一：同一模型可来自不同渠道（如直连 OpenAI、Azure、代理服务等）
        # 迁移：删除旧的唯一索引（如存在），然后创建非唯一索引
        existing = await self._get_collection().index_information()
        if "value_1" in existing and existing["value_1"].get("unique"):
            await self._get_collection().drop_index("value_1")
        if "value_1" not in existing or existing["value_1"].get("unique"):
            await self._get_collection().create_index("value")
        await self._get_collection().create_index(
            [("value", 1), ("provider", 1), ("api_base", 1)],
            unique=True,
            name="value_provider_api_base_unique",
        )
        await self._get_collection().create_index("enabled")
        await self._get_collection().create_index("order")

    # ── 加密辅助 ──────────────────────────────────────────────────

    @staticmethod
    async def _encrypt_api_key(key: str | None) -> dict | None:
        """加密 API Key（包装为 dict 后加密）"""
        if key is None:
            return None
        return await run_long_blocking_io(encrypt_value, {"v": key})

    @staticmethod
    async def _decrypt_api_key(encrypted: Any) -> str | None:
        """解密 API Key"""
        if encrypted is None:
            return None
        try:
            result = await run_long_blocking_io(decrypt_value, encrypted)
        except DecryptionError as exc:
            # A key encrypted with a previous/unknown application secret must not
            # make the entire model list endpoint fail.  Keep the model metadata
            # visible so the user can re-save its API key with the current secret.
            logger.warning(
                "无法解密模型 API Key，可能使用了不同的加密密钥；请重新保存该模型配置。原因: %s",
                exc,
            )
            return None
        if isinstance(result, dict):
            return result.get("v")
        # 向后兼容：如果值是明文字符串，直接返回
        return str(result) if result else None

    @staticmethod
    def _is_encrypted(value: Any) -> bool:
        """检查值是否已加密"""
        return isinstance(value, dict) and "__encrypted__" in value

    async def _decrypt_doc(self, doc: dict) -> dict:
        """解密文档中的 api_key（纯读取，无副作用）。"""
        if doc.get("api_key") is not None:
            doc["api_key"] = await self._decrypt_api_key(doc["api_key"])
        return doc

    # ── 批量迁移 ──────────────────────────────────────────────────

    async def migrate_plaintext_keys(self) -> int:
        """一次性批量加密所有明文 API Key。

        Returns:
            加密的文档数量
        """
        # 查找所有 api_key 不为空且未加密的文档
        cursor = self._get_collection().find({"api_key": {"$ne": None}})
        operations = []
        modified_count = 0
        async for doc in cursor:
            key = doc.get("api_key")
            if key and not self._is_encrypted(key):
                operations.append(
                    UpdateOne(
                        {"id": doc["id"]},
                        {
                            "$set": {
                                "api_key": await self._encrypt_api_key(str(key)),
                                "updated_at": utc_now_iso(),
                            }
                        },
                    )
                )
                if len(operations) >= _PLAINTEXT_KEY_MIGRATION_BATCH_SIZE:
                    result = await self._get_collection().bulk_write(operations)
                    modified_count += result.modified_count
                    operations.clear()

        if operations:
            result = await self._get_collection().bulk_write(operations)
            modified_count += result.modified_count

        if modified_count == 0:
            return 0

        from src.infra.logging import get_logger

        get_logger(__name__).info(
            f"[ModelStorage] Migrated {modified_count} plaintext API keys to encrypted"
        )
        return modified_count

    # ============================================
    # CRUD Operations
    # ============================================

    async def list_models(self, include_disabled: bool = False) -> list[ModelConfig]:
        """获取所有模型配置

        Args:
            include_disabled: 是否包含已禁用的模型

        Returns:
            模型配置列表，按 order 排序
        """
        query = {} if include_disabled else {"enabled": True}
        cursor = self._get_collection().find(query).sort("order", 1).limit(MODEL_LIST_LIMIT)
        models = []
        async for doc in cursor:
            doc.pop("_id", None)
            doc = await self._decrypt_doc(doc)
            try:
                models.append(ModelConfig(**doc))
            except ValidationError:
                # 单条脏配置（如 pricing 写成分档字典）不应炸掉整个模型列表
                logger.warning(
                    "Skipping invalid model doc id=%s value=%s in list_models",
                    doc.get("id"),
                    doc.get("value"),
                )
        return models

    async def list_enabled_by_ids_or_values(
        self,
        model_ids_or_values: list[str],
    ) -> list[ModelConfig]:
        """List enabled models matching a bounded set of model IDs or values."""
        if not model_ids_or_values:
            return []

        bounded_values = []
        seen_values = set()
        for value in model_ids_or_values:
            if value in seen_values:
                continue
            seen_values.add(value)
            bounded_values.append(value)
            if len(bounded_values) >= MODEL_RESTRICTED_LIST_LIMIT:
                break

        cursor = (
            self._get_collection()
            .find(
                {
                    "enabled": True,
                    "$or": [
                        {"id": {"$in": bounded_values}},
                        {"value": {"$in": bounded_values}},
                    ],
                }
            )
            .sort("order", 1)
            .limit(MODEL_RESTRICTED_LIST_LIMIT)
        )
        models = []
        async for doc in cursor:
            doc.pop("_id", None)
            doc = await self._decrypt_doc(doc)
            try:
                models.append(ModelConfig(**doc))
            except ValidationError:
                # 与 list_models 同口径：跳过脏配置，保住其余模型的可见性
                logger.warning(
                    "Skipping invalid model doc id=%s value=%s in list_enabled_by_ids_or_values",
                    doc.get("id"),
                    doc.get("value"),
                )
        return models

    async def get_many_by_ids_and_values(
        self,
        model_ids_or_values: list[str],
    ) -> tuple[dict[str, ModelConfig], dict[str, ModelConfig]]:
        """Batch-resolve models by id or value with a single MongoDB query.

        用于默认模型回退路径（对 allowed 列表的逐个 get/get_by_value 是 N+1）。

        Returns:
            (by_id, by_value)
            - by_id: id → 模型（含禁用），与 ``get()`` 语义一致
            - by_value: value → 该 value 下 order 最小的启用模型，
              与 ``get_by_value()`` 语义一致
        """
        unique: list[str] = []
        seen: set[str] = set()
        for value in model_ids_or_values:
            if value in seen:
                continue
            seen.add(value)
            unique.append(value)
        if not unique:
            return {}, {}

        by_id: dict[str, ModelConfig] = {}
        by_value: dict[str, ModelConfig] = {}
        # 分批 $in 覆盖全部 id（与逐个遍历的旧语义一致），批大小仅约束单次查询体积
        for start in range(0, len(unique), MODEL_RESTRICTED_LIST_LIMIT):
            batch = unique[start : start + MODEL_RESTRICTED_LIST_LIMIT]
            cursor = (
                self._get_collection()
                .find(
                    {
                        "$or": [
                            {"id": {"$in": batch}},
                            {"value": {"$in": batch}, "enabled": True},
                        ]
                    }
                )
                .sort("order", 1)
            )
            async for doc in cursor:
                doc.pop("_id", None)
                model = ModelConfig(**await self._decrypt_doc(doc))
                if model.id is not None:
                    by_id.setdefault(model.id, model)
                value = model.value
                if model.enabled and value is not None and value in seen:
                    by_value.setdefault(value, model)
        return by_id, by_value

    async def get(self, model_id: str) -> Optional[ModelConfig]:
        """根据 ID 获取模型配置

        Args:
            model_id: 模型 ID

        Returns:
            模型配置，不存在返回 None
        """
        doc = await self._get_collection().find_one({"id": model_id})
        if not doc:
            return None
        doc.pop("_id", None)
        doc = await self._decrypt_doc(doc)
        return ModelConfig(**doc)

    async def get_by_value(self, value: str) -> Optional[ModelConfig]:
        """根据 value (model identifier) 获取模型配置

        优先返回 enabled 的模型。当同一 value 存在多条记录时
        （不同渠道/提供商），选择第一个启用的。

        Args:
            value: 模型标识符

        Returns:
            模型配置，不存在返回 None
        """
        # 优先查找 enabled 的
        doc = await self._get_collection().find_one(
            {"value": value, "enabled": True},
            sort=[("order", 1)],
        )
        if not doc:
            return None
        doc.pop("_id", None)
        doc = await self._decrypt_doc(doc)
        return ModelConfig(**doc)

    async def create(self, model: ModelConfig) -> ModelConfig:
        """创建模型配置

        Args:
            model: 模型配置

        Returns:
            创建的模型配置
        """
        model_dict = await self._prepare_create_doc(model)
        await self._get_collection().insert_one(model_dict)
        return ModelConfig(**await self._decrypt_doc(model_dict))

    async def _prepare_create_doc(self, model: ModelConfig) -> dict[str, Any]:
        now = utc_now()
        model_dict = model.model_dump(exclude={"channel_failures"})

        # 如果没有提供 id，生成一个
        if not model_dict.get("id"):
            import uuid

            model_dict["id"] = str(uuid.uuid4())

        model_dict["created_at"] = now.isoformat()
        model_dict["updated_at"] = now.isoformat()

        # 加密 api_key
        if model_dict.get("api_key"):
            model_dict["api_key"] = await self._encrypt_api_key(model_dict["api_key"])

        return model_dict

    async def create_many(self, models: Iterable[ModelConfig]) -> list[ModelConfig]:
        """Create in ordered batches, preserving the written prefix on preparation failures."""
        pending: list[dict[str, Any]] = []
        created: list[ModelConfig] = []
        collection = self._get_collection()
        try:
            for model in models:
                doc = await self._prepare_create_doc(model)
                pending.append(doc)
                # Return conversion formerly followed insert_one, so a failure
                # here must also commit the current row before propagating.
                created.append(ModelConfig(**await self._decrypt_doc(dict(doc))))
                if len(pending) >= MODEL_BULK_WRITE_BATCH_SIZE:
                    batch, pending = pending, []
                    await collection.insert_many(batch, ordered=True)
        except Exception:
            if pending:
                await collection.insert_many(pending, ordered=True)
            raise
        if pending:
            await collection.insert_many(pending, ordered=True)
        return created

    async def update(self, model_id: str, update: dict[str, Any]) -> Optional[ModelConfig]:
        """更新模型配置

        Args:
            model_id: 模型 ID
            update: 更新字段

        Returns:
            更新后的模型配置，不存在返回 None
        """
        update["updated_at"] = utc_now_iso()

        # 加密 api_key（如果更新中包含）
        if "api_key" in update and update["api_key"] is not None:
            update["api_key"] = await self._encrypt_api_key(update["api_key"])

        result = await self._get_collection().find_one_and_update(
            {"id": model_id},
            {"$set": update},
            return_document=True,
        )
        if not result:
            return None
        result.pop("_id", None)
        result = await self._decrypt_doc(result)
        return ModelConfig(**result)

    async def delete(self, model_id: str) -> bool:
        """删除模型配置

        Args:
            model_id: 模型 ID

        Returns:
            是否删除成功
        """
        result = await self._get_collection().delete_one({"id": model_id})
        return result.deleted_count > 0

    async def exists(self, value: str) -> bool:
        """检查模型 value 是否已存在

        Args:
            value: 模型标识符

        Returns:
            是否存在
        """
        # P2-12: 仅判存在性，count_documents + limit 避免读取整文档（含加密 api_key）
        count = await self._get_collection().count_documents({"value": value}, limit=1)
        return count > 0

    @staticmethod
    def _upsert_identity_filter(model: ModelConfig) -> dict[str, Any]:
        return {
            "value": model.value,
            "provider": model.provider,
            "api_base": model.api_base,
        }

    async def count(self, include_disabled: bool = False) -> dict[str, int]:
        """统计模型数量

        Args:
            include_disabled: 是否包含已禁用的模型

        Returns:
            {"total": int, "enabled": int}
        """
        pipeline = [
            {
                "$facet": {
                    "total": [{"$count": "count"}],
                    "enabled": [{"$match": {"enabled": True}}, {"$count": "count"}],
                }
            }
        ]
        result = await (await self._get_collection().aggregate(pipeline)).to_list(length=1)
        if result:
            facet = result[0]
            total = facet["total"][0]["count"] if facet["total"] else 0
            enabled = facet["enabled"][0]["count"] if facet["enabled"] else 0
        else:
            total = 0
            enabled = 0
        return {"total": total, "enabled": enabled}

    async def toggle(self, model_id: str, enabled: bool) -> Optional[ModelConfig]:
        """启用/禁用模型

        Args:
            model_id: 模型 ID
            enabled: 是否启用

        Returns:
            更新后的模型配置
        """
        return await self.update(model_id, {"enabled": enabled})

    async def reorder(self, model_ids: list[str]) -> list[ModelConfig]:
        """批量更新模型顺序

        Args:
            model_ids: 模型 ID 列表（按新顺序排列）

        Returns:
            更新后的所有模型
        """
        now = utc_now_iso()
        operations = [
            UpdateOne(
                {"id": model_id},
                {"$set": {"order": order, "updated_at": now}},
            )
            for order, model_id in enumerate(model_ids)
        ]
        if operations:
            await _bulk_write_in_batches(self._get_collection(), operations)
        return await self.list_models()

    async def upsert_by_value(self, model: ModelConfig) -> tuple[ModelConfig, bool]:
        """根据 value 插入或更新模型

        Args:
            model: 模型配置

        Returns:
            (模型配置, 是否为新创建)
        """
        identity_filter = self._upsert_identity_filter(model)
        existing_doc = await self._get_collection().find_one(identity_filter)
        existing = None
        if existing_doc:
            existing_doc.pop("_id", None)
            existing_doc = await self._decrypt_doc(existing_doc)
            existing = ModelConfig(**existing_doc)
        if existing:
            update_data = model.model_dump(
                exclude={"id", "value", "provider", "api_base", "created_at", "channel_failures"}
            )
            update_data["updated_at"] = utc_now_iso()

            # 加密 api_key
            if update_data.get("api_key"):
                update_data["api_key"] = await self._encrypt_api_key(update_data["api_key"])

            updated = await self._get_collection().find_one_and_update(
                identity_filter,
                {"$set": update_data},
                return_document=True,
            )
            updated.pop("_id", None)
            updated = await self._decrypt_doc(updated)
            return ModelConfig(**updated), False
        else:
            created = await self.create(model)
            return created, True

    async def bulk_upsert_by_value(
        self, models: list[ModelConfig], *, update_pricing: bool = True
    ) -> list[ModelConfig]:
        """批量根据 value 插入或更新模型（单次 bulk_write）

        Args:
            models: 模型配置列表

        Returns:
            创建/更新后的模型配置列表
        """
        now = utc_now_iso()
        import uuid

        operations = []
        identity_filters = []
        for model in models:
            model_dict = model.model_dump(exclude={"channel_failures"})
            identity_filter = self._upsert_identity_filter(model)
            identity_filters.append(identity_filter)
            # 加密 api_key
            if model_dict.get("api_key"):
                model_dict["api_key"] = await self._encrypt_api_key(model_dict["api_key"])

            # 生成 ID 如果没有
            if not model_dict.get("id"):
                model_dict["id"] = str(uuid.uuid4())

            update_fields = {
                k: v
                for k, v in model_dict.items()
                if k not in ("id", "value", "provider", "api_base", "created_at")
            }
            if not update_pricing:
                update_fields.pop("pricing", None)
            update_fields["updated_at"] = now

            operations.append(
                UpdateOne(
                    identity_filter,
                    {
                        "$set": update_fields,
                        "$setOnInsert": {
                            "id": model_dict["id"],
                            "value": model.value,
                            "provider": model.provider,
                            "api_base": model.api_base,
                            "created_at": now,
                        },
                    },
                    upsert=True,
                )
            )

        if operations:
            await _bulk_write_in_batches(self._get_collection(), operations)

        # 返回更新后的模型列表
        result = []
        for start in range(0, len(identity_filters), MODEL_RESTRICTED_LIST_LIMIT):
            batch_filters = identity_filters[start : start + MODEL_RESTRICTED_LIST_LIMIT]
            if not batch_filters:
                continue
            cursor = self._get_collection().find({"$or": batch_filters})
            async for doc in cursor:
                doc.pop("_id", None)
                doc = await self._decrypt_doc(doc)
                result.append(ModelConfig(**doc))
        return result

    async def delete_all(self) -> int:
        """删除所有模型配置

        Returns:
            删除的数量
        """
        result = await self._get_collection().delete_many({})
        return result.deleted_count


# 全局单例
_model_storage: Optional[ModelStorage] = None


def get_model_storage() -> ModelStorage:
    """获取 Model 配置存储单例"""
    global _model_storage
    if _model_storage is None:
        _model_storage = ModelStorage()
    return _model_storage
