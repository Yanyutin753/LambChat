from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.api.routes import share as share_route
from src.kernel.errors import AppError
from src.kernel.schemas.share import (
    ShareCreate,
    ShareScope,
    ShareType,
    ShareUpdate,
    ShareVisibility,
)
from src.kernel.types import Permission


class _FakeShareStorage:
    async def get_by_share_id(self, share_id: str):
        assert share_id == "share-1"
        return SimpleNamespace(
            share_id="share-1",
            session_id="session-1",
            owner_id="owner-1",
            share_scope=ShareScope.SESSION,
            project_id=None,
            session_ids=None,
            share_type=ShareType.FULL,
            visibility=ShareVisibility.PUBLIC,
            run_ids=None,
        )


class _FakeLargePartialShareStorage:
    async def get_by_share_id(self, share_id: str):
        assert share_id == "share-large"
        return SimpleNamespace(
            share_id="share-large",
            session_id="session-1",
            owner_id="owner-1",
            share_scope=ShareScope.SESSION,
            project_id=None,
            session_ids=None,
            share_type=ShareType.PARTIAL,
            visibility=ShareVisibility.PUBLIC,
            run_ids=[
                f"run-{index}" for index in range(share_route.SHARE_PARTIAL_RUN_IDS_LIMIT + 5)
            ],
        )


class _FakeSessionManager:
    async def get_session(self, session_id: str):
        assert session_id in {"session-1", "owned-session"}
        now = datetime(2026, 4, 25, tzinfo=timezone.utc)
        return SimpleNamespace(
            id=session_id,
            user_id="owner-1",
            name="Shared Session",
            agent_id="agent-1",
            metadata={},
            created_at=now,
            updated_at=now,
            task_status=None,
            task_error=None,
            completed_at=None,
        )


class _FakeDualWriter:
    def __init__(self):
        self.calls = []

    async def read_session_events_snapshot(self, session_id: str, **kwargs):
        events = await self.read_session_events(session_id, **kwargs)
        return SimpleNamespace(events=events, events_truncated=False)

    async def read_session_events(self, session_id: str, **kwargs):
        self.calls.append({"session_id": session_id, **kwargs})
        return [
            {"event_type": "user:message", "data": {"content": "one"}},
            {"event_type": "message:chunk", "data": {"content": "two"}},
            {"event_type": "done", "data": {}},
        ]


class _FakeUserStorage:
    async def get_by_id(self, user_id: str):
        assert user_id == "owner-1"
        return SimpleNamespace(username="owner", avatar_url=None)


def _raise_unknown_agent(_agent_id: str):
    raise ValueError("unknown agent")


def test_get_shared_content_event_limit_has_no_upper_bound_in_route_validation() -> None:
    route = next(route for route in share_route.router.routes if route.path == "/public/{share_id}")
    limit_param = next(
        param for param in route.dependant.query_params if param.name == "event_limit"
    )
    constraints = {
        type(item).__name__: getattr(item, "ge", getattr(item, "le", None))
        for item in limit_param.field_info.metadata
    }

    assert constraints["Ge"] == 1
    assert "Le" not in constraints


class _CreateShouldNotBeCalledShareStorage:
    async def create(self, *_args, **_kwargs):
        raise AssertionError("oversized partial share should be rejected before storage")


class _FakeUpdateShareStorage:
    def __init__(self):
        self.updated = None

    async def get_by_id(self, share_id: str):
        assert share_id == "share-db-id"
        return SimpleNamespace(
            id="share-db-id",
            share_id="stable-share",
            session_id="owned-session",
            owner_id="owner-1",
            share_scope=ShareScope.SESSION,
            project_id=None,
            session_ids=None,
            share_type=ShareType.FULL,
            visibility=ShareVisibility.PUBLIC,
            run_ids=None,
            created_at=datetime(2026, 4, 25, tzinfo=timezone.utc),
            allow_files=True,
        )

    async def update(self, share_id: str, **kwargs):
        self.updated = {"share_id": share_id, **kwargs}
        return SimpleNamespace(
            id="share-db-id",
            share_id="stable-share",
            session_id="owned-session",
            owner_id="owner-1",
            share_scope=ShareScope.SESSION,
            project_id=None,
            session_ids=None,
            share_type=ShareType.PARTIAL,
            visibility=ShareVisibility.AUTHENTICATED,
            run_ids=["run-1"],
            created_at=datetime(2026, 4, 25, tzinfo=timezone.utc),
            allow_files=kwargs["allow_files"],
        )


@pytest.mark.asyncio
async def test_create_share_rejects_partial_share_with_too_many_run_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "ShareStorage", _CreateShouldNotBeCalledShareStorage)

    user = SimpleNamespace(
        sub="owner-1",
        permissions=[Permission.SESSION_SHARE.value],
    )
    share_data = ShareCreate(
        session_id="owned-session",
        share_type=ShareType.PARTIAL,
        run_ids=[f"run-{index}" for index in range(share_route.SHARE_PARTIAL_RUN_IDS_LIMIT + 1)],
        visibility=ShareVisibility.PUBLIC,
    )

    with pytest.raises(AppError) as exc_info:
        await share_route.create_share(share_data, user=user)

    assert exc_info.value.error_code.code == "share_run_ids_limit"
    assert exc_info.value.http_status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_files", [None, False, True])
async def test_update_share_edits_existing_share_without_changing_url(
    monkeypatch: pytest.MonkeyPatch,
    allow_files,
) -> None:
    storage = _FakeUpdateShareStorage()
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "ShareStorage", lambda: storage)

    user = SimpleNamespace(
        sub="owner-1",
        permissions=[Permission.SESSION_SHARE.value],
    )
    update_data = ShareUpdate(
        share_type=ShareType.PARTIAL,
        run_ids=["run-1"],
        visibility=ShareVisibility.AUTHENTICATED,
        allow_files=allow_files,
    )

    response = await share_route.update_share("share-db-id", update_data, user=user)

    assert response.share_id == "stable-share"
    assert response.url == "/shared/stable-share"
    assert response.share_type == ShareType.PARTIAL
    assert response.visibility == ShareVisibility.AUTHENTICATED
    assert response.run_ids == ["run-1"]
    assert response.allow_files is (True if allow_files is None else allow_files)
    assert storage.updated == {
        "share_id": "share-db-id",
        "owner_id": "owner-1",
        "share_type": ShareType.PARTIAL,
        "run_ids": ["run-1"],
        "visibility": ShareVisibility.AUTHENTICATED,
        "session_ids": None,
        "allow_files": True if allow_files is None else allow_files,
    }


@pytest.mark.asyncio
async def test_get_shared_content_returns_all_events_when_limit_is_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dual_writer = _FakeDualWriter()
    monkeypatch.setattr(share_route, "ShareStorage", _FakeShareStorage)
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "get_dual_writer", lambda: dual_writer)
    monkeypatch.setattr(share_route, "UserStorage", _FakeUserStorage)
    monkeypatch.setattr(share_route, "get_agent_class", _raise_unknown_agent)

    response = await share_route.get_shared_content("share-1", user=None)

    assert dual_writer.calls == [
        {
            "session_id": "session-1",
            "completed_only": True,
            "trace_limit": share_route.SHARE_DEFAULT_TRACE_LIMIT,
            "before_trace_started_at": None,
            "before_trace_id": None,
        }
    ]
    assert len(response.events) == 3
    assert response.events_limited is False
    assert response.events_limit is None


@pytest.mark.asyncio
async def test_get_shared_content_caps_legacy_partial_share_run_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dual_writer = _FakeDualWriter()
    monkeypatch.setattr(share_route, "ShareStorage", _FakeLargePartialShareStorage)
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "get_dual_writer", lambda: dual_writer)
    monkeypatch.setattr(share_route, "UserStorage", _FakeUserStorage)
    monkeypatch.setattr(share_route, "get_agent_class", _raise_unknown_agent)

    response = await share_route.get_shared_content(
        "share-large",
        event_limit=10,
        user=None,
    )

    capped_run_ids = [f"run-{index}" for index in range(share_route.SHARE_PARTIAL_RUN_IDS_LIMIT)]
    assert dual_writer.calls[0]["run_ids"] == capped_run_ids
    assert response.run_ids == capped_run_ids


@pytest.mark.asyncio
async def test_get_shared_content_caps_full_share_events_with_probe_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dual_writer = _FakeDualWriter()
    monkeypatch.setattr(share_route, "ShareStorage", _FakeShareStorage)
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "get_dual_writer", lambda: dual_writer)
    monkeypatch.setattr(share_route, "UserStorage", _FakeUserStorage)
    monkeypatch.setattr(share_route, "get_agent_class", _raise_unknown_agent)

    response = await share_route.get_shared_content(
        "share-1",
        event_limit=2,
        user=None,
    )

    assert dual_writer.calls == [
        {
            "session_id": "session-1",
            "completed_only": True,
            "max_events": 3,
            "trace_limit": share_route.SHARE_DEFAULT_TRACE_LIMIT,
            "before_trace_started_at": None,
            "before_trace_id": None,
        }
    ]
    # 整轮预算：run 内事件完整返回，路由不二次切片
    assert len(response.events) == 3
    assert response.events_limited is True
    assert response.events_limit == 2


class _ManyEventsDualWriter:
    def __init__(self, count: int):
        self.calls = []
        self._count = count

    async def read_session_events_snapshot(self, session_id: str, **kwargs):
        events = await self.read_session_events(session_id, **kwargs)
        return SimpleNamespace(events=events, events_truncated=False)

    async def read_session_events(self, session_id: str, **kwargs):
        self.calls.append({"session_id": session_id, **kwargs})
        return [
            {"event_type": "message:chunk", "data": {"content": f"e{i}"}, "seq": i}
            for i in range(1, self._count + 1)
        ]


@pytest.mark.asyncio
async def test_get_shared_content_returns_full_events_when_event_limit_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = _ManyEventsDualWriter(count=7)
    monkeypatch.setattr(share_route, "ShareStorage", _FakeShareStorage)
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "get_dual_writer", lambda: writer)
    monkeypatch.setattr(share_route, "UserStorage", _FakeUserStorage)
    monkeypatch.setattr(share_route, "get_agent_class", _raise_unknown_agent)

    response = await share_route.get_shared_content("share-1", user=None)

    # 不带 event_limit 的公开分享：全量返回（每个 run 完整显示），无预算
    assert "max_events" not in writer.calls[0]
    assert len(response.events) == 7
    assert response.events_limited is False
    assert response.events_limit is None


@pytest.fixture(autouse=True)
def empty_agent_catalog(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        share_route,
        "get_agent_config_storage",
        lambda: SimpleNamespace(get_catalog_config=AsyncMock(return_value=[])),
    )


@pytest.mark.asyncio
async def test_public_history_page_preserves_partial_scope_and_returns_cursor(monkeypatch):
    from unittest.mock import AsyncMock

    writer = _FakeDualWriter()
    started = datetime(2026, 4, 25, tzinfo=timezone.utc)
    writer.read_session_events_snapshot = AsyncMock(
        return_value=SimpleNamespace(
            events=[],
            events_truncated=False,
            has_more_traces=True,
            oldest_trace_started_at=started,
            oldest_trace_id="trace-older",
        )
    )
    monkeypatch.setattr(share_route, "ShareStorage", _FakeLargePartialShareStorage)
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "get_dual_writer", lambda: writer)
    monkeypatch.setattr(share_route, "UserStorage", _FakeUserStorage)
    response = await share_route.get_shared_content(
        "share-large",
        user=None,
        trace_limit=20,
        before_trace_started_at=started.isoformat(),
        before_trace_id="trace-newer",
    )
    kwargs = writer.read_session_events_snapshot.await_args.kwargs
    assert kwargs["run_ids"] == [f"run-{i}" for i in range(share_route.SHARE_PARTIAL_RUN_IDS_LIMIT)]
    assert kwargs["trace_limit"] == 20
    assert kwargs["before_trace_started_at"] == started
    assert kwargs["before_trace_id"] == "trace-newer"
    assert response.has_more_traces
    assert response.trace_window["oldest_trace_id"] == "trace-older"


@pytest.mark.asyncio
async def test_public_share_bounds_default_trace_limit_to_prevent_unbounded_oom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    writer = _FakeDualWriter()
    started = datetime(2026, 12, 8, tzinfo=timezone.utc)
    writer.read_session_events_snapshot = AsyncMock(
        return_value=SimpleNamespace(
            events=[{"event_type": "user:message", "data": {"content": "hi"}}],
            events_truncated=False,
            has_more_traces=True,
            oldest_trace_started_at=started,
            oldest_trace_id="trace-50th",
        )
    )
    monkeypatch.setattr(share_route, "ShareStorage", _FakeShareStorage)
    monkeypatch.setattr(share_route, "SessionManager", _FakeSessionManager)
    monkeypatch.setattr(share_route, "get_dual_writer", lambda: writer)
    monkeypatch.setattr(share_route, "UserStorage", _FakeUserStorage)
    monkeypatch.setattr(share_route, "get_agent_class", _raise_unknown_agent)

    response = await share_route.get_shared_content("share-1", user=None)

    kwargs = writer.read_session_events_snapshot.await_args.kwargs
    assert kwargs["trace_limit"] == share_route.SHARE_DEFAULT_TRACE_LIMIT
    assert response.has_more_traces is True
    assert response.trace_window == {
        "oldest_trace_started_at": started.isoformat(),
        "oldest_trace_id": "trace-50th",
    }


def test_public_share_trace_limit_route_validation_upper_bound() -> None:
    for path in ("/public/{share_id}", "/public/{share_id}/sessions/{session_id}"):
        route = next(r for r in share_route.router.routes if r.path == path)
        param = next(p for p in route.dependant.query_params if p.name == "trace_limit")
        constraints = {
            type(item).__name__: getattr(item, "ge", getattr(item, "le", None))
            for item in param.field_info.metadata
        }
        assert constraints["Ge"] == 1
        assert constraints["Le"] == share_route.SHARE_MAX_TRACE_LIMIT
