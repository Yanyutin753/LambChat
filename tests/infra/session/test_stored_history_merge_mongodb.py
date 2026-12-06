"""Exercise the normal merger and durable replacement using an isolated Mongo database."""

import os
from uuid import uuid4

import pytest
from pymongo import AsyncMongoClient

from src.infra.session.event_merger import EventMerger
from src.infra.session.history_compaction import compact_history_events
from src.infra.session.trace_storage import TraceStorage
from src.infra.utils.datetime import utc_now
from src.kernel.config import settings

pytestmark = pytest.mark.skipif(
    not os.getenv("LAMBCHAT_TEST_MONGODB_URL"), reason="isolated Mongo required"
)


@pytest.mark.parametrize("failure", ["none", "revision", "status", "staging"])
async def test_stored_merger_preserves_mixed_history_and_recovers_without_partial_writes(
    monkeypatch, failure
):
    client = AsyncMongoClient(os.environ["LAMBCHAT_TEST_MONGODB_URL"])
    db = client["merge_test_" + uuid4().hex]
    store = TraceStorage()
    store._collection, store._chunks_collection = db.traces, db.chunks
    merger = EventMerger(store)
    now = utc_now()
    first = {"seq": 1, "event_type": "user:message", "data": {"content": "question"}}
    think = {"seq": 2, "event_type": "thinking", "data": {"thinking_id": "a", "content": "one"}}
    usage = {
        "seq": 3,
        "event_type": "token:usage",
        "data": {"cost_receipts": [{"id": 12, "cost": 9}]},
    }
    second = {**think, "seq": 4, "data": {**think["data"], "content": "two"}}
    events = [first, think, usage, second]
    monkeypatch.setattr(settings, "SESSION_EVENT_CHUNK_STORAGE_ENABLED", True)
    try:
        await db.chunks.create_index([("trace_id", 1), ("chunk_index", 1)], unique=True)
        await db.traces.insert_one(
            {
                "trace_id": "t",
                "session_id": "s",
                "status": "completed",
                "event_revision": 3,
                "event_count": 4,
                "events": [first, think],
                "updated_at": now,
            }
        )
        for idx, batch in enumerate(([usage, think], [second])):
            await db.chunks.insert_one(
                {
                    "trace_id": "t",
                    "chunk_index": idx,
                    "start_seq": 2 if idx == 0 else 4,
                    "events": batch,
                }
            )
        original_claim = store._claim_chunk_write

        async def competing_claim(*args, **kwargs):
            update = (
                {"$set": {"status": "running"}}
                if failure == "status"
                else {"$inc": {"event_revision": 1}}
            )
            await db.traces.update_one({"trace_id": "t"}, update)
            return await original_claim(*args, **kwargs)

        async def fail_staging(*args, **kwargs):
            raise OSError("staging unavailable")

        with monkeypatch.context() as patch:
            if failure in ("revision", "status"):
                patch.setattr(store, "_claim_chunk_write", competing_claim)
            elif failure == "staging":
                patch.setattr(store._chunks_collection, "replace_one", fail_staging)
            await merger._merge_completed_traces()
        if failure != "none":
            assert await store.read_trace_events_compat("t") == events
            if failure == "status":
                await db.traces.update_one({"trace_id": "t"}, {"$set": {"status": "completed"}})
            if failure == "staging":
                await db.traces.update_one(
                    {"trace_id": "t"},
                    {"$set": {"attachment_chunk_write_operation.recovery_after": now}},
                )
                assert await store.recover_incomplete_chunk_replacements() == 1
            await merger._merge_completed_traces()
        expected = [
            {**e, "seq": i}
            for i, e in enumerate(compact_history_events(events, mark_merges=True), 1)
        ]
        assert await store.read_trace_events_compat("t") == expected
        doc = await db.traces.find_one({"trace_id": "t"})
        assert doc["metadata"]["merged"] and doc["event_count"] == 3 and "events" not in doc
        assert doc["first_user_message_preview"]["data"]["content"] == "question"
        assert await db.chunks.count_documents({"attachment_chunk_staging": True}) == 0
    finally:
        await client.drop_database(db.name)
        await client.close()
