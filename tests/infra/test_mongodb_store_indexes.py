import pytest
from langgraph.store.base import PutOp

from src.infra.storage import mongodb_store as store_module


def test_setup_installs_exact_namespace_index_before_dropping_legacy_index(
    monkeypatch,
) -> None:
    class FakeCollection:
        def __init__(self) -> None:
            self.dropped: list[str] = []
            self.created: list[tuple[object, dict]] = []

        def index_information(self):
            return {
                "_id_": {"key": [("_id", 1)], "unique": True},
                "key_1": {"key": [("key", 1)], "unique": True},
                "store_namespace_idx": {"key": [("namespace", 1)]},
            }

        def update_many(self, query, update):
            pass

        def drop_index(self, name: str) -> None:
            assert self.created
            self.dropped.append(name)

        def create_index(self, keys, **kwargs):
            self.created.append((keys, kwargs))

    collection = FakeCollection()

    class FakeDatabase:
        def __getitem__(self, name):
            return collection

    class FakeSyncClient:
        def __getitem__(self, name):
            return FakeDatabase()

    monkeypatch.setattr(store_module, "get_mongo_sync_client", lambda: FakeSyncClient())
    store_module.MongoDBStore()._create_indexes_sync()

    assert collection.dropped == ["key_1"]
    assert any(
        keys == [("namespace_identity", 1), ("key", 1)] and kwargs["unique"] is True
        for keys, kwargs in collection.created
    )


def test_repeated_put_updates_existing_namespace_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeCollection:
        def __init__(self) -> None:
            self.docs: dict[tuple[tuple[str, ...], str], dict] = {}

        def update_one(self, filter_, update, upsert):
            identity = (tuple(filter_["namespace"]), filter_["key"])
            doc = self.docs.setdefault(
                identity, {"namespace": filter_["namespace"], "key": filter_["key"]}
            )
            doc.update(update["$set"])

    class FakeDatabase:
        def __getitem__(self, name):
            return collection

    class FakeDelegate:
        def __getitem__(self, name):
            return FakeDatabase()

    class FakeClient:
        delegate = FakeDelegate()

    collection = FakeCollection()

    class FakeSyncClient:
        def __getitem__(self, name):
            return FakeDatabase()

    monkeypatch.setattr(store_module, "get_mongo_sync_client", lambda: FakeSyncClient())
    store = store_module.MongoDBStore()
    store.batch(
        [
            PutOp(("assistant", "workflow"), "/file.txt", {"content": "first"}),
            PutOp(("assistant", "workflow"), "/file.txt", {"content": "second"}),
        ]
    )

    assert len(collection.docs) == 1
    assert next(iter(collection.docs.values()))["value"]["content"] == "second"


async def test_real_mongo_preserves_same_filename_in_overlapping_namespaces(monkeypatch):
    import os
    from uuid import uuid4

    from pymongo import AsyncMongoClient, MongoClient

    url = os.environ.get("LAMBCHAT_TEST_MONGO_URL")
    if not url:
        pytest.skip("requires an isolated MongoDB test connection")
    database = "lambchat_test_store_" + uuid4().hex
    sync = MongoClient(url)
    client = AsyncMongoClient(url)
    try:
        monkeypatch.setattr(store_module, "get_mongo_sync_client", lambda: sync)
        store = store_module.MongoDBStore(client=client, db_name=database)
        col = sync[database]["store"]
        col.create_index([("namespace", 1), ("key", 1)], unique=True, name="store_ns_key_idx")
        a, b = ("assistant", "first"), ("assistant", "second")
        store.put(a, "same", {"text": "original"})
        col.update_one({}, {"$unset": {"namespace_identity": ""}})
        await store.asetup()
        await store.aput(b, "same", {"text": "separate"})
        store.setup()
        assert store.get(a, "same").value == {"text": "original"}
        assert (await store.aget(b, "same")).value == {"text": "separate"}
        store.put(b, "same", {"text": "revised"})
        assert col.count_documents({}) == 2
        # A still-running older worker may insert after the initial migration.
        col.insert_one({"namespace": ["older"], "key": "late", "value": {}})
        store.setup()
        assert col.find_one({"key": "late"})["namespace_identity"] == {"parts": ["older"]}
    finally:
        sync.drop_database(database)
        sync.close()
        await client.close()
