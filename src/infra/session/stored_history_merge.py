"""Compact one terminal trace without retaining its decoded history in memory."""

from collections.abc import Iterator
from typing import Any

from src.infra.session._trace_storage_support import _event_preview
from src.infra.session.merge_spool import MergeSpool, StagedMerge, run_spool_io
from src.infra.session.trace_byte_chunks import BYTE_CHUNK_LAYOUT, iter_byte_chunks
from src.infra.session.trace_event_chunks import (
    ATTACHMENT_CHUNK_WRITE_FIELD,
    TRACE_EVENT_REVISION_FIELD,
    _replacement_digest,
    _replacement_marker_fields,
)
from src.infra.utils.datetime import utc_now


def _prepare(
    spool: MergeSpool, staged: StagedMerge, trace: dict, updates: dict
) -> tuple[str, dict]:
    now = updates["metadata.merged_at"]
    fields = {
        **updates,
        "updated_at": now,
        "event_count": spool.output_count,
        "first_user_message_preview": None,
        "metadata.event_storage": "chunked",
        "metadata.event_chunk_layout": BYTE_CHUNK_LAYOUT,
    }
    context = {
        "trace_id": f"{trace['trace_id']}:replace:{'0' * 32}",
        "replacement_target_trace_id": trace["trace_id"],
        "replacement_operation_id": "0" * 32,
        "attachment_chunk_staging": True,
        "session_id": trace.get("session_id", ""),
        "run_id": trace.get("run_id", ""),
        "trace_started_at": trace.get("started_at"),
        "created_at": now,
        "updated_at": now,
    }

    def normalized() -> Iterator[dict]:
        for seq, event in enumerate(spool.compacted(), 1):
            event["seq"] = seq
            if seq == 1:
                fields["first_event_preview"] = _event_preview(event)
            if seq == spool.output_count:
                fields["last_event_preview"] = _event_preview(event)
            if (
                fields["first_user_message_preview"] is None
                and event.get("event_type") == "user:message"
            ):
                fields["first_user_message_preview"] = _event_preview(event)
            yield event

    def staging_events() -> Iterator[dict]:
        # Deeply nested receipts expand considerably when BSON is decoded.
        for doc in iter_byte_chunks(context, normalized(), target_bytes=1024 * 1024):
            staged.append(doc)
            yield from doc["events"]

    digest = _replacement_digest(
        staging_events(),
        mark_storage_chunked=True,
        remove_legacy_events=True,
        parent_updates=updates,
    )
    fields["chunk_count"] = staged.count
    return digest, fields


async def merge_stored_trace(storage: Any, trace: dict, strategy: str) -> tuple[int, int, int, int]:
    codec = storage.chunks_collection.codec_options
    updates = {
        "metadata.merged": True,
        "metadata.merged_at": utc_now(),
        "metadata.merge_strategy": strategy,
    }
    with MergeSpool(codec) as spool, StagedMerge(codec) as staged:
        async for batch in storage.iter_trace_event_batches(trace["trace_id"], batch_size=2):
            await run_spool_io(spool.add_batch, batch)
        if spool.input_count == spool.output_count:
            query = {
                "trace_id": trace["trace_id"],
                "status": trace["status"],
                ATTACHMENT_CHUNK_WRITE_FIELD: {"$exists": False},
                TRACE_EVENT_REVISION_FIELD: trace.get(
                    TRACE_EVENT_REVISION_FIELD, {"$exists": False}
                ),
            }
            if "_id" in trace:
                query["_id"] = trace["_id"]
            if "updated_at" in trace:
                query["updated_at"] = trace["updated_at"]
            result = await storage.collection.update_one(
                query,
                {
                    "$set": {**updates, "updated_at": updates["metadata.merged_at"]},
                    "$inc": {TRACE_EVENT_REVISION_FIELD: 1},
                },
            )
            return result.modified_count, 0, 1, 0

        digest, fields = await run_spool_io(_prepare, spool, staged, trace, updates)
        claim = await storage._claim_chunk_write(
            trace,
            kind="replace",
            expected_status=trace["status"],
            marker_fields=_replacement_marker_fields(digest, fields, True),
        )
        if claim:
            _, claimed = claim
            if await storage._run_chunk_replacement(
                claimed, claimed[ATTACHMENT_CHUNK_WRITE_FIELD], prepared_chunks=staged
            ):
                return 1, 1, 0, 0
        return 0, 0, 1, 0
