"""File-backed grouping for background compaction of large stored event streams."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from tempfile import SpooledTemporaryFile
from typing import Any, TypeVar

from bson import BSON
from bson.codec_options import CodecOptions

from src.infra.async_utils import run_long_blocking_io
from src.infra.session.history_compaction import (
    _MERGEABLE_EVENT_TYPES,
    _block_group_key,
    _compatible_adjacent_stream_events,
    _event_source_ids,
    compact_history_events,
)

_Event = dict[str, Any]
# Leave headroom for BSON document metadata and merged source IDs.
_MAX_GROUP_BYTES = 8 * 1024 * 1024


_T = TypeVar("_T")


async def run_spool_io(function: Callable[..., _T], *args: Any) -> _T:
    """Finish a worker's file access before cancellation closes the temporary file."""
    task = asyncio.create_task(run_long_blocking_io(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _read_document(file: SpooledTemporaryFile[bytes], codec: CodecOptions) -> _Event:
    header = file.read(4)
    size = struct.unpack("<i", header)[0]
    return BSON(header + file.read(size - 4)).decode(codec_options=codec)


class MergeSpool(AbstractContextManager):
    """Keep offsets in memory, and release decoded payloads after each Mongo batch."""

    def __init__(self, codec: CodecOptions | None = None):
        self._file = SpooledTemporaryFile(max_size=512 * 1024)
        self._codec = codec or CodecOptions()
        self._groups: list[list[int]] = []
        self._sizes: list[int] = []
        self._has_text: list[bool] = []
        self._keyed: dict[tuple, int] = {}
        self._last_head: _Event = {}
        self.input_count = 0

    def __exit__(self, *args):
        self._file.close()

    @property
    def output_count(self) -> int:
        return len(self._groups)

    def add_batch(self, events: Iterable[_Event]) -> None:
        for event in events:
            raw = BSON.encode(event, codec_options=self._codec)
            offset = self._file.tell()
            self._file.write(raw)
            self.input_count += 1
            key = _block_group_key(event)
            mergeable = event.get("event_type") in _MERGEABLE_EVENT_TYPES
            data = event.get("data")
            content = data.get("content") if isinstance(data, dict) else None
            target = self._keyed.get(key) if key is not None else None
            if (
                key is None
                and mergeable
                and _compatible_adjacent_stream_events(self._last_head, event)
            ):
                target = len(self._groups) - 1

            if target is not None and self._has_text[target] and isinstance(content, str):
                growth = len(content.encode()) + sum(
                    len(s.encode()) + 16 for s in _event_source_ids(event)
                )
                if self._sizes[target] + growth < _MAX_GROUP_BYTES:
                    self._sizes[target] += growth
                    self._groups[target].append(offset)
                    continue
                # Start a new segment before a single merged event exceeds the BSON budget.
                target = None

            if key is not None and target is None:
                self._keyed[key] = len(self._groups)
            self._groups.append([offset])
            self._sizes.append(len(raw))
            self._has_text.append(isinstance(content, str))
            self._last_head = event if mergeable else {}

    def _read(self, offset: int) -> _Event:
        self._file.seek(offset)
        return _read_document(self._file, self._codec)

    def compacted(self) -> Iterator[_Event]:
        for offsets in self._groups:
            if len(offsets) == 1:
                yield self._read(offsets[0])
            else:
                yield from compact_history_events(
                    (self._read(offset) for offset in offsets), mark_merges=True
                )


class StagedMerge(AbstractContextManager):
    """Replay prepared byte-sized chunks after the parent's revision is claimed."""

    def __init__(self, codec: CodecOptions):
        self._codec = codec
        self._file = SpooledTemporaryFile(max_size=512 * 1024)
        self.count = 0

    def __exit__(self, *args):
        self._file.close()

    def append(self, doc: _Event) -> None:
        self._file.write(BSON.encode(doc, codec_options=self._codec))
        self.count += 1

    def documents(self, staging_id: str, operation_id: str) -> Iterator[_Event]:
        self._file.seek(0)
        for _ in range(self.count):
            doc = _read_document(self._file, self._codec)
            doc.update(trace_id=staging_id, replacement_operation_id=operation_id)
            yield doc
