"""boxd 真实机器集成测试（默认跳过）。

Run against a real boxd machine:

    RUN_SANDBOX_INTEGRATION=1 BOXD_API_KEY=... [BOXD_ORG=...] [BOXD_REGION=fra] \
        uv run pytest tests/infra/backend/test_boxd_integration.py -v

The test creates one isolated machine named ``$BOXD_NAME_PREFIX-<random>``
(default prefix ``lambchat-it``) and deletes it as its last step. A failed
run leaves the machine in place for inspection.
"""

from __future__ import annotations

import hashlib
import os
import secrets

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_SANDBOX_INTEGRATION") != "1" or not os.environ.get("BOXD_API_KEY"),
    reason="set RUN_SANDBOX_INTEGRATION=1 and BOXD_API_KEY to run real boxd integration tests",
)


def _adapter():
    from src.infra.sandbox._adapters import BoxdSandboxAdapter

    adapter = BoxdSandboxAdapter(
        api_key=os.environ["BOXD_API_KEY"],
        org=os.environ.get("BOXD_ORG", ""),
        region=os.environ.get("BOXD_REGION", ""),
        snapshot=os.environ.get("BOXD_SNAPSHOT", ""),
        name_prefix=os.environ.get("BOXD_NAME_PREFIX", "lambchat-it"),
        timeout=600,
    )
    # Use the values above, not the process-wide LambChat settings.
    adapter._sync_from_settings = lambda: None  # type: ignore[method-assign]
    return adapter


async def test_boxd_machine_round_trip() -> None:
    from src.infra.backend.boxd import BoxdBackend

    adapter = _adapter()
    machine, base_dir = adapter.create_sandbox(user_id="integration-user")
    client = machine.client
    assert client.machines.get(machine.machine_id).networking.isolated is True

    work_dir = f"{base_dir}/sessions/integration"
    backend = BoxdBackend(machine, work_dir=work_dir, env_vars={"LAMBCHAT_IT": "env-ok"})

    # Commands: work dir, bash, env, stderr and exit code.
    result = backend.execute('[[ -n "$LAMBCHAT_IT" ]] && pwd && echo $LAMBCHAT_IT && echo oops >&2')
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[:2] == [work_dir, "env-ok"]
    assert "oops" in result.output
    assert backend.execute("exit 7").exit_code == 7
    timed_out = backend.execute("sleep 30", timeout=3)
    assert timed_out.exit_code == -1
    assert "timed out" in timed_out.output

    # deepagents file tools on top of execute.
    assert backend.write("notes/hello.py", "print('hello boxd')\n").error is None
    read = backend.read(f"{work_dir}/notes/hello.py")
    assert read.error is None
    assert "hello boxd" in str(read.file_data["content"])
    edited = backend.edit(f"{work_dir}/notes/hello.py", "hello boxd", "hello lambchat")
    assert edited.error is None
    assert backend.execute("python3 notes/hello.py").output.strip() == "hello lambchat"
    matches = backend.glob("**/*.py", path=work_dir).matches
    assert f"{work_dir}/notes/hello.py" in {match["path"] for match in matches}
    grep = backend.grep("lambchat", work_dir)
    assert grep.error is None and grep.matches

    # Byte-exact 5 MiB round trip, also through the async stream.
    payload = secrets.token_bytes(5 * 1024 * 1024)
    assert [r.error for r in await backend.aupload_files([("blob.bin", payload)])] == [None]
    remote_sha = backend.execute("sha256sum blob.bin").output.split()[0]
    assert remote_sha == hashlib.sha256(payload).hexdigest()
    downloaded = (await backend.adownload_files(["blob.bin"]))[0]
    assert downloaded.content == payload
    streamed = b"".join([chunk async for chunk in backend.astream_file("blob.bin")])
    assert streamed == payload
    missing = backend.download_files(["does-not-exist.txt"])[0]
    assert missing.error == "file_not_found"

    # A background process and files survive hibernation; the next command wakes the machine.
    backend.execute("nohup sleep 3600 >/dev/null 2>&1 &")
    adapter.stop_sandbox(machine)
    assert adapter.get_sandbox_info(machine)["state"] in {"suspended", "hibernated"}
    woke = backend.execute("pgrep -f 'sleep 3600' >/dev/null && cat notes/hello.py")
    assert woke.exit_code == 0, woke.output
    assert "hello lambchat" in woke.output

    # Reconnect by id, then delete the machine this test created.
    assert adapter.get_sandbox(machine.machine_id) is not None
    adapter.kill_sandbox(machine)
    assert adapter.get_sandbox(machine.machine_id) is None
