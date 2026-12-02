"""CubeSandbox 生命周期适配器：stop 幂等、按 id 查状态不唤醒沙箱（issue #1324）。"""

from __future__ import annotations

import pytest
from cubesandbox import ApiError, SandboxNotFoundError

from src.infra.sandbox._adapters import CubeSandboxAdapter

ALREADY_PAUSED = (
    "CubeMaster returned error code 130400: begin pause snapshot: "
    "sandbox sbx-1 already has pause snapshot snap-966da"
)


class _Platform:
    """A stand-in for cubesandbox.Sandbox backed by one control-plane state table."""

    def __init__(self, states: dict[str, str]) -> None:
        self.states = states
        self.connects: list[str] = []
        self.pauses: list[str] = []
        self.pause_error: Exception | None = None

    def handle(self, data: dict, config) -> object:
        platform = self

        class _Handle:
            sandbox_id = data["sandboxID"]

            def get_info(self) -> dict:
                if self.sandbox_id not in platform.states:
                    raise SandboxNotFoundError("sandbox not found", 404)
                return {"sandboxID": self.sandbox_id, "state": platform.states[self.sandbox_id]}

            def pause(self) -> None:
                platform.pauses.append(self.sandbox_id)
                if platform.pause_error is not None:
                    raise platform.pause_error
                platform.states[self.sandbox_id] = "paused"

        return _Handle()

    def cube_class(self):
        platform = self

        class _FakeCube:
            def __init__(self, data, config):
                self._handle = platform.handle(data, config)

            def __getattr__(self, name):
                return getattr(self._handle, name)

            @classmethod
            def connect(cls, sandbox_id, timeout=None, *, config=None):
                platform.connects.append(sandbox_id)
                platform.states[sandbox_id] = "running"
                return cls({"sandboxID": sandbox_id}, config)

        return _FakeCube


def _adapter(monkeypatch: pytest.MonkeyPatch, platform: _Platform) -> CubeSandboxAdapter:
    adapter = CubeSandboxAdapter(
        api_url="http://cube.invalid",
        template="tpl",
        proxy_node_ip="",
        proxy_port_http=0,
        sandbox_domain="",
        timeout=60,
        request_timeout=5,
    )
    monkeypatch.setattr(adapter, "_get_cube_class", platform.cube_class)
    monkeypatch.setattr(adapter, "_get_config", lambda **_kwargs: None)
    return adapter


def test_stop_treats_an_existing_pause_snapshot_as_already_paused(monkeypatch):
    platform = _Platform({"sbx-1": "running"})
    platform.pause_error = ApiError(ALREADY_PAUSED, 409)
    adapter = _adapter(monkeypatch, platform)

    adapter.stop_sandbox(adapter.handle_for("sbx-1"))


@pytest.mark.parametrize(
    "error",
    [
        SandboxNotFoundError("sandbox not found", 404),
        ApiError("overlapping lifecycle transition prevents the pause", 409),
        ApiError("CubeMaster returned error code 130500: node lost", 500),
    ],
)
def test_stop_reraises_pause_errors_other_than_an_existing_snapshot(monkeypatch, error):
    platform = _Platform({"sbx-1": "running"})
    platform.pause_error = error
    adapter = _adapter(monkeypatch, platform)

    with pytest.raises(type(error)):
        adapter.stop_sandbox(adapter.handle_for("sbx-1"))


@pytest.mark.parametrize("state", ["paused", "pausing"])
def test_stop_skips_the_pause_call_when_the_sandbox_is_already_asleep(monkeypatch, state):
    platform = _Platform({"sbx-1": state})
    adapter = _adapter(monkeypatch, platform)

    adapter.stop_sandbox(adapter.handle_for("sbx-1"))

    assert platform.pauses == []


def test_get_status_reads_the_control_plane_without_waking_the_sandbox(monkeypatch):
    platform = _Platform({"sbx-1": "paused"})
    adapter = _adapter(monkeypatch, platform)

    assert adapter.get_status("sbx-1") == "paused"
    assert platform.connects == []


def test_get_status_returns_none_for_a_missing_sandbox(monkeypatch):
    adapter = _adapter(monkeypatch, _Platform({}))

    assert adapter.get_status("gone") is None
