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
        self.infos: dict[str, dict] = {}
        self.connects: list[str] = []
        self.creates: list[dict] = []
        self.pauses: list[str] = []
        self.pause_error: Exception | None = None
        self.connect_error: Exception | None = None
        self.info_sequence: dict[str, list[dict]] = {}

    def _next_info(self, sandbox_id: str) -> dict:
        seq = self.info_sequence.get(sandbox_id)
        if seq:
            info = seq.pop(0) if len(seq) > 1 else seq[0]
            self.states[sandbox_id] = info.get("state", self.states.get(sandbox_id, "unknown"))
            return info
        if sandbox_id in self.infos:
            return dict(self.infos[sandbox_id])
        if sandbox_id not in self.states:
            raise SandboxNotFoundError("sandbox not found", 404)
        return {"sandboxID": sandbox_id, "state": self.states[sandbox_id]}

    def handle(self, data: dict, config) -> object:
        platform = self

        class _Handle:
            sandbox_id = data["sandboxID"]
            _data = dict(data)

            def get_info(self) -> dict:
                return platform._next_info(self.sandbox_id)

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
            def create(cls, **kwargs):
                platform.creates.append(dict(kwargs))
                platform.states["sbx-new"] = "running"
                return cls({"sandboxID": "sbx-new", "state": "running"}, kwargs.get("config"))

            @classmethod
            def connect(cls, sandbox_id, timeout=None, *, config=None):
                platform.connects.append(sandbox_id)
                if platform.connect_error is not None:
                    err = platform.connect_error
                    platform.connect_error = None
                    raise err
                info = platform._next_info(sandbox_id)
                if info.get("state") == "paused":
                    platform.states[sandbox_id] = "running"
                    info = {**info, "state": "running"}
                return cls(info, config)

            @classmethod
            def list(cls, *, config=None):
                del config
                result = []
                for sid in list(platform.states) + [
                    k for k in platform.infos if k not in platform.states
                ]:
                    result.append(platform._next_info(sid))
                return result

        return _FakeCube


def _adapter(monkeypatch: pytest.MonkeyPatch, platform: _Platform, **kwargs) -> CubeSandboxAdapter:
    adapter = CubeSandboxAdapter(
        api_url="http://cube.invalid",
        template="tpl",
        proxy_node_ip="",
        proxy_port_http=0,
        sandbox_domain="",
        timeout=60,
        request_timeout=5,
        **kwargs,
    )
    monkeypatch.setattr(adapter, "_get_cube_class", platform.cube_class)
    monkeypatch.setattr(adapter, "_get_config", lambda **_kwargs: None)
    monkeypatch.setattr(adapter, "_sync_from_settings", lambda: None)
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


def test_create_sandbox_passes_on_failure_restart_policy_by_default(monkeypatch):
    platform = _Platform({})
    adapter = _adapter(monkeypatch, platform)

    adapter.create_sandbox(user_id="u-1")

    assert len(platform.creates) == 1
    assert platform.creates[0]["restartPolicy"] == "OnFailure"


@pytest.mark.parametrize(
    ("raw_policy", "expected"),
    [
        ("OnFailure", "OnFailure"),
        ("on_failure", "OnFailure"),
        ("on-failure", "OnFailure"),
        ("always", "Always"),
        ("Never", None),
        ("", None),
        ("invalid-policy", None),
    ],
)
def test_create_sandbox_normalizes_restart_policy(monkeypatch, raw_policy, expected):
    platform = _Platform({})
    adapter = _adapter(monkeypatch, platform, restart_policy=raw_policy)

    adapter.create_sandbox(user_id="u-1")

    if expected is None:
        assert "restartPolicy" not in platform.creates[0]
    else:
        assert platform.creates[0]["restartPolicy"] == expected


def test_get_sandbox_waits_for_oom_restart_on_409_and_reconnects(monkeypatch):
    platform = _Platform({"sbx-oom": "unknown"})
    platform.connect_error = ApiError("sandbox sbx-oom is not connectable in state 'stopped'", 409)
    platform.info_sequence["sbx-oom"] = [
        {
            "sandboxID": "sbx-oom",
            "state": "unknown",
            "errorReason": "OOMKilled",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "Restarting",
                "restartCount": 1,
                "lastExitReason": "OOMKilled",
            },
        },
        {
            "sandboxID": "sbx-oom",
            "state": "running",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "Running",
                "restartCount": 1,
                "lastExitReason": "OOMKilled",
            },
        },
        {
            "sandboxID": "sbx-oom",
            "state": "running",
        },
    ]
    adapter = _adapter(monkeypatch, platform)
    monkeypatch.setattr("src.infra.sandbox._adapters.time.sleep", lambda _s: None)

    sandbox = adapter.get_sandbox("sbx-oom")

    assert sandbox is not None
    assert sandbox.sandbox_id == "sbx-oom"
    assert platform.connects == ["sbx-oom", "sbx-oom"]


def test_get_sandbox_waits_when_connect_returns_restarting_unknown_state(monkeypatch):
    platform = _Platform({"sbx-oom": "unknown"})
    platform.info_sequence["sbx-oom"] = [
        {
            "sandboxID": "sbx-oom",
            "state": "unknown",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "BackOff",
                "restartCount": 1,
                "lastExitReason": "OOMKilled",
            },
        },
        {
            "sandboxID": "sbx-oom",
            "state": "unknown",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "Restarting",
                "restartCount": 1,
                "lastExitReason": "OOMKilled",
            },
        },
        {
            "sandboxID": "sbx-oom",
            "state": "running",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "Running",
                "restartCount": 1,
                "lastExitReason": "OOMKilled",
            },
        },
    ]
    adapter = _adapter(monkeypatch, platform)
    monkeypatch.setattr("src.infra.sandbox._adapters.time.sleep", lambda _s: None)

    sandbox = adapter.get_sandbox("sbx-oom")

    assert sandbox is not None
    assert sandbox.sandbox_id == "sbx-oom"


def test_get_sandbox_post_connect_raises_on_restart_timeout_and_logs(monkeypatch, caplog):
    import logging

    from src.infra.sandbox._adapters import CubeSandboxRestartError

    platform = _Platform({"sbx-stuck": "unknown"})
    platform.infos["sbx-stuck"] = {
        "sandboxID": "sbx-stuck",
        "state": "unknown",
        "errorReason": "OOMKilled",
        "restartStatus": {
            "restartPolicy": "OnFailure",
            "restartState": "Restarting",
            "restartCount": 2,
            "lastExitReason": "OOMKilled",
        },
    }
    adapter = _adapter(monkeypatch, platform)
    monkeypatch.setattr("src.infra.sandbox._adapters.CUBE_RESTART_WAIT_TIMEOUT", 0.0)
    monkeypatch.setattr("src.infra.sandbox._adapters.time.sleep", lambda _s: None)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(CubeSandboxRestartError) as exc_info:
            adapter.get_sandbox("sbx-stuck")

    err = exc_info.value
    assert err.state == "unknown"
    assert err.restart_state == "restarting"
    assert err.error_reason == "OOMKilled"
    assert "OOMKilled" in str(err)
    assert any("Timed out" in r.message for r in caplog.records)


def test_get_sandbox_post_connect_raises_on_restart_gave_up_and_logs(monkeypatch, caplog):
    import logging

    from src.infra.sandbox._adapters import CubeSandboxRestartError

    platform = _Platform({"sbx-dead": "unknown"})
    platform.info_sequence["sbx-dead"] = [
        {
            "sandboxID": "sbx-dead",
            "state": "unknown",
            "errorReason": "OOMKilled",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "Restarting",
                "restartCount": 4,
                "lastExitReason": "OOMKilled",
            },
        },
        {
            "sandboxID": "sbx-dead",
            "state": "unknown",
            "errorReason": "OOMKilled",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "GaveUp",
                "restartCount": 5,
                "lastExitReason": "OOMKilled",
            },
        },
    ]
    adapter = _adapter(monkeypatch, platform)
    monkeypatch.setattr("src.infra.sandbox._adapters.time.sleep", lambda _s: None)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(CubeSandboxRestartError) as exc_info:
            adapter.get_sandbox("sbx-dead")

    err = exc_info.value
    assert err.state == "unknown"
    assert err.restart_state == "gaveup"
    assert err.error_reason == "OOMKilled"
    assert any("stopped restarting" in r.message for r in caplog.records)


def test_get_sandbox_reraises_409_when_restart_gave_up(monkeypatch):
    platform = _Platform({"sbx-dead": "unknown"})
    platform.connect_error = ApiError("sandbox sbx-dead is not connectable in state 'stopped'", 409)
    platform.infos["sbx-dead"] = {
        "sandboxID": "sbx-dead",
        "state": "unknown",
        "errorReason": "OOMKilled",
        "restartStatus": {
            "restartPolicy": "OnFailure",
            "restartState": "GaveUp",
            "restartCount": 5,
            "lastExitReason": "OOMKilled",
        },
    }
    adapter = _adapter(monkeypatch, platform)
    monkeypatch.setattr("src.infra.sandbox._adapters.time.sleep", lambda _s: None)

    with pytest.raises(ApiError):
        adapter.get_sandbox("sbx-dead")


def test_list_user_sandboxes_includes_restarting_sandbox(monkeypatch):
    platform = _Platform({})
    platform.infos["sbx-oom"] = {
        "sandboxID": "sbx-oom",
        "templateID": "tpl",
        "state": "unknown",
        "metadata": {"user_id": "u-1"},
        "startedAt": "2026-12-16T08:00:00Z",
        "restartStatus": {
            "restartPolicy": "OnFailure",
            "restartState": "Restarting",
            "lastExitReason": "OOMKilled",
        },
    }
    adapter = _adapter(monkeypatch, platform)

    found = adapter.list_user_sandboxes("u-1")

    assert [item["sandboxID"] for item in found] == ["sbx-oom"]


def test_sandbox_is_running_returns_false_while_restarting_even_if_state_is_running(monkeypatch):
    platform = _Platform({"sbx-oom": "running"})
    platform.infos["sbx-oom"] = {
        "sandboxID": "sbx-oom",
        "state": "running",
        "restartStatus": {
            "restartPolicy": "OnFailure",
            "restartState": "BackOff",
            "restartCount": 0,
            "lastExitReason": "LivenessProbeFailed",
        },
    }
    adapter = _adapter(monkeypatch, platform)

    assert adapter.sandbox_is_running(adapter.handle_for("sbx-oom")) is False


def test_get_sandbox_waits_when_state_is_running_but_restart_state_is_backoff(monkeypatch):
    platform = _Platform({"sbx-oom": "running"})
    platform.info_sequence["sbx-oom"] = [
        {
            "sandboxID": "sbx-oom",
            "state": "running",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "BackOff",
                "restartCount": 0,
                "lastExitReason": "LivenessProbeFailed",
            },
        },
        {
            "sandboxID": "sbx-oom",
            "state": "running",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "Restarting",
                "restartCount": 0,
                "lastExitReason": "LivenessProbeFailed",
            },
        },
        {
            "sandboxID": "sbx-oom",
            "state": "running",
            "restartStatus": {
                "restartPolicy": "OnFailure",
                "restartState": "Running",
                "restartCount": 1,
                "lastExitReason": "LivenessProbeFailed",
            },
        },
    ]
    adapter = _adapter(monkeypatch, platform)
    sleep_calls: list[float] = []
    monkeypatch.setattr("src.infra.sandbox._adapters.time.sleep", sleep_calls.append)

    sandbox = adapter.get_sandbox("sbx-oom")

    assert sandbox is not None
    assert len(sleep_calls) >= 1
