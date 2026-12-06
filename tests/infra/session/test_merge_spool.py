import hashlib

from bson import BSON, json_util

from src.infra.session.history_compaction import compact_history_events
from src.infra.session.trace_event_chunks import _replacement_digest


def test_digest_streams_events_with_the_existing_recovery_identity():
    events = [{"data": {"unicode": "羊", "bin": b"\xff"}, "seq": 1}, {"seq": 2}]
    options = dict(mark_storage_chunked=True, remove_legacy_events=False, parent_updates={"x": 1})
    expected = hashlib.sha256(
        json_util.dumps({"events": events, **options}, sort_keys=True).encode()
    )
    assert _replacement_digest(iter(events), **options) == expected.hexdigest()


def test_spooled_groups_match_shared_compaction_across_batches():
    from src.infra.session.merge_spool import MergeSpool

    a = {"event_type": "thinking", "data": {"thinking_id": "a", "content": "before"}}
    usage = {"event_type": "token:usage", "data": {"cost_receipts": [{"value": b"large"}]}}
    b = {"event_type": "tool:args:chunk", "data": {"tool_call_id": "b", "content": "arg"}}
    events = [a, b, usage, dict(a, data={**a["data"], "content": "after"}), b]
    with MergeSpool() as spool:
        for event in events:
            spool.add_batch([event])
        assert list(spool.compacted()) == compact_history_events(events, mark_merges=True)
        assert spool.input_count == 5 and spool.output_count == 3
        assert BSON.encode(list(spool.compacted())[2]) == BSON.encode(usage)


def test_one_large_group_preserves_order_and_all_source_ids(monkeypatch):
    from src.infra.session import merge_spool

    monkeypatch.setattr(merge_spool, "_MAX_GROUP_BYTES", 440)
    events = [
        {
            "event_type": "thinking",
            "data": {"thinking_id": "a", "_source_id": str(i), "content": str(i) * 70},
        }
        for i in range(9)
    ]
    with merge_spool.MergeSpool() as spool:
        spool.add_batch(events)
        out = list(spool.compacted())
    assert 1 < len(out) < len(events)
    assert "".join(e["data"]["content"] for e in out) == "".join(
        e["data"]["content"] for e in events
    )
    assert [s for e in out for s in e["data"].get("_source_ids", [e["data"]["_source_id"]])] == [
        str(i) for i in range(9)
    ]


async def test_cancellation_waits_for_spool_io_before_closing_file():
    import asyncio
    import threading
    from tempfile import TemporaryFile

    from src.infra.session.merge_spool import run_spool_io

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    wrote = threading.Event()
    with TemporaryFile() as f:

        def write():
            loop.call_soon_threadsafe(entered.set)
            if release.wait(timeout=5):
                f.write(b"ok")
                wrote.set()

        task = asyncio.create_task(run_spool_io(write))
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        import pytest

        with pytest.raises(asyncio.CancelledError):
            await task
    assert wrote.is_set()
