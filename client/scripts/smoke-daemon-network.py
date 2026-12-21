"""Real daemon process + HTTP/SSE file regression; optional packaged executable."""

import base64
import json
import os
import queue
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

connected = threading.Event()
release = threading.Event()
lost_receipt_id = None
calls = queue.Queue()
results = queue.Queue()
WORKSPACE_ID = "local-" + "a" * 32


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b'event: hello\ndata: {"client_id":"packaging-smoke"}\n\n')
        self.wfile.flush()
        connected.set()
        while not release.is_set():
            try:
                call = calls.get(timeout=1)
            except queue.Empty:
                continue
            if call is None:
                return  # Close the live SSE response and force a real daemon reconnect.
            self.wfile.write(b"event: tool_call\ndata: " + json.dumps(call).encode() + b"\n\n")
            self.wfile.flush()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path.startswith("/api/sandbox/results/") and body.get("stage") == "done":
            call_id = urlsplit(self.path).path.rsplit("/", 1)[-1]
            drop = call_id == lost_receipt_id and body.get("status") == "ok"
            results.put((call_id, body))
            if drop:
                # Model the server receiving the result but losing the HTTP
                # acknowledgement when the SSE channel goes away.
                connected.wait(timeout=15)
                self.close_connection = True
                return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


def call_file(op, path, *, timeout=10, expected_status="ok", call_id=None, **payload):
    call_id = call_id or f"file-{uuid.uuid4().hex}"
    calls.put(
        {
            "call_id": call_id,
            "machine_id": "packaging-smoke",
            "op": op,
            "timeout": timeout,
            "payload": {
                "cwd": f"/workspace/.selected/{WORKSPACE_ID}",
                "path": path,
                "versioned": True,
                **payload,
            },
        }
    )
    received_id, body = results.get(timeout=15)
    assert received_id == call_id, (received_id, call_id, body.get("error"))
    assert body.get("status") == expected_status, body
    return body if op == "exec" else body["result"]


def verify_files(selected, root):
    for name in ("README.md", "pyproject.toml", "frontend/package.json", "中文 文件.txt"):
        first = call_file("fs_read", name, limit=1)
        assert not first.get("error"), (name, first)
        assert first["content"] == "current", first
        assert first.get("version"), first
        tail = call_file("fs_read", name, offset=1, limit=1)
        assert tail.get("content") == "second line", tail
        assert tail.get("version") == first["version"], tail
    print("DAEMON_VERSIONED_READ_PASS", flush=True)

    name = "README.md"
    observed = call_file("fs_read", name)
    target = selected / name
    target.write_bytes(b"external change\n")
    rejected = call_file(
        "fs_edit",
        name,
        expected_version=observed["version"],
        old_str_b64=base64.b64encode(b"current").decode(),
        new_str_b64=base64.b64encode(b"replacement").decode(),
    )
    assert "file_conflict" in rejected.get("error", ""), rejected
    assert target.read_bytes() == b"external change\n"
    current = call_file("fs_read", name)
    assert not current.get("error"), current
    edited = call_file(
        "fs_edit",
        name,
        expected_version=current["version"],
        old_str_b64=base64.b64encode(b"external change").decode(),
        new_str_b64=base64.b64encode(b"replacement").decode(),
    )
    assert not edited.get("error"), edited
    final = call_file("fs_read", name)
    assert final.get("content") == "replacement", final
    assert final.get("version") != current["version"], final
    assert target.read_bytes() == b"replacement\n"
    snapshots = root / "workspaces" / ".file-history" / "snapshots"
    assert any(p.read_bytes() == b"external change\n" for p in snapshots.glob("*.blob"))
    print("DAEMON_STALE_WRITE_AND_RECOVERY_PASS", flush=True)


def verify_desktop_reconnect():
    # Disconnect cleanup starts the desktop control thread, which blocks reading
    # daemon stdin. Windows child processes must not share that pending pipe read.
    python = os.environ.get("LAMBCHAT_SMOKE_PYTHON", sys.executable)
    command = f'"{python}" -c "print(2)"'
    global lost_receipt_id
    lost_receipt_id = f"lost-{uuid.uuid4().hex}"
    connected.clear()
    first = call_file("exec", "", command=command, call_id=lost_receipt_id)
    assert first["stdout"].strip() == "2", first
    calls.put(None)
    assert connected.wait(timeout=15), "Daemon did not reconnect"
    # The daemon must report the interrupted call before accepting new work.
    interrupted_id, interrupted = results.get(timeout=15)
    assert interrupted_id == lost_receipt_id, (interrupted_id, lost_receipt_id)
    assert interrupted["status"] == "error", interrupted
    assert interrupted["error"].startswith("connection_interrupted:"), interrupted
    version = call_file("exec", "", command=f'"{python}" --version')
    assert "Python" in version["stdout"], version
    for _ in range(5):
        probe = call_file("exec", "", command=command, timeout=5)
        assert probe["stdout"].strip() == "2", probe
    print("DAEMON_DESKTOP_RECONNECT_PYTHON_PASS", flush=True)


def verify_python_and_large_file(selected):
    # Keep daemon stdin open. Non-interactive children must see EOF immediately.
    target = "generated.png"

    # A valid RGB PNG above the old 2 MiB fallback cap, without requiring Pillow in CI.
    def png_chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload))
        )

    header = struct.pack(">IIBBBBB", 1080, 1440, 8, 2, 0, 0, 0)
    rows = (b"\0" + b"\x10\x80\x50" * 1080) * 1440
    data = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", header)
        + png_chunk(b"IDAT", zlib.compress(rows, level=0))
        + png_chunk(b"IEND", b"")
    )
    python = os.environ.get("LAMBCHAT_SMOKE_PYTHON", sys.executable)
    for offset in range(0, len(data), 1024 * 1024):
        chunk = data[offset : offset + 1024 * 1024]
        result = call_file(
            "fs_upload",
            target,
            offset=offset,
            truncate=offset == 0,
            content_b64=base64.b64encode(chunk).decode(),
        )
        assert result["written"] == len(chunk), result
    assert (selected / target).read_bytes() == data
    script = selected / "probe.py"
    script.write_text(
        "import sys, pathlib\n"
        "assert sys.stdin.read() == ''\n"
        "print(len(pathlib.Path('generated.png').read_bytes()))\n",
        encoding="utf-8",
    )
    for args in ('-c "print(1+1)"', "probe.py", "-S -E probe.py"):
        result = call_file("exec", "", command=f'"{python}" {args}')
        assert result["exit_code"] == 0, result
        assert result["stdout"].strip() == ("2" if args.startswith("-c") else str(len(data)))
    if os.environ.get("LAMBCHAT_SMOKE_PIL") == "1":
        script.write_text(
            "from PIL import Image\n"
            "with Image.open('generated.png') as image:\n"
            "    image.load()\n"
            "    print(image.size)\n",
            encoding="utf-8",
        )
        for _ in range(5):
            probe = call_file("exec", "", command=f'"{python}" probe.py')
            assert probe["stdout"].strip() == "(1080, 1440)", probe
        print("DAEMON_PIL_DECODE_PASS", flush=True)
    stalled = call_file(
        "exec",
        "",
        timeout=2,
        expected_status="error",
        command=f'"{python}" -c "import time; print(123); time.sleep(30)"',
    )
    assert stalled["error"] == "timeout" and "123" in stalled["stdout"], stalled
    assert "process_running" in stalled["stderr"], stalled
    recovered = call_file("exec", "", command=f'"{python}" -c "print(42)"')
    assert recovered["stdout"].strip() == "42", recovered
    print("DAEMON_PYTHON_LARGE_FILE_PASS", flush=True)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory(prefix="lambchat-network-smoke-") as temp:
    root = Path(temp)
    origin = f"http://127.0.0.1:{server.server_port}"
    (root / "sandbox.json").write_text(
        json.dumps(
            {
                "server_url": origin,
                "embedded_python": False,
                "machine_id": "packaging-smoke",
            }
        )
    )
    (root / "pat").write_text(json.dumps({"origin": origin, "token": "packaging-smoke-fake-pat"}))
    selected = root / "selected-中文工作目录"
    selected.mkdir()
    bindings = root / "workspaces" / ".selected"
    bindings.mkdir(parents=True)
    native_path = str(selected.resolve())
    if os.name == "nt" and not native_path.startswith("\\\\"):
        native_path = "\\\\?\\" + native_path
    (bindings / f"{WORKSPACE_ID}.json").write_text(
        json.dumps(native_path, ensure_ascii=False),
        encoding="utf-8",
    )
    for name in ("README.md", "pyproject.toml", "frontend/package.json", "中文 文件.txt"):
        target = selected / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"initial\n")
        target.write_bytes(b"current\r\nsecond line\r\n")
    env = dict(
        os.environ,
        LAMBCHAT_HOME=temp,
        LAMBCHAT_DESKTOP_CONTROL=uuid.uuid4().hex,
        LAMBCHAT_DESKTOP_CONTROL_OWNER_PID=str(os.getpid()),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
    )
    command = (
        [str(Path(sys.argv[1]).resolve())]
        if len(sys.argv) > 1
        else [sys.executable, "-m", "lambchat_sandbox"]
    )
    with (root / "daemon.log").open("w+", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [*command, "run"], env=env, stdin=subprocess.PIPE, stdout=log, stderr=log
        )
        try:
            ok = False
            deadline = time.monotonic() + 10
            while proc.poll() is None and time.monotonic() < deadline:
                if connected.is_set():
                    output = (root / "daemon.log").read_text(encoding="utf-8")
                    if "[sandbox] 已连接" in output and "packaging-smoke" in output:
                        ok = True
                        break
                time.sleep(0.1)
            assert ok, "Daemon did not establish its SSE connection"
            verify_files(selected, root)
            verify_desktop_reconnect()
            verify_python_and_large_file(selected)
        except BaseException:
            log.flush()
            print((root / "daemon.log").read_text(encoding="utf-8"), file=sys.stderr)
            raise
        finally:
            if os.name == "nt" and proc.poll() is None:
                # PyInstaller onefile runs the daemon in a child process.
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    check=True,
                    capture_output=True,
                    timeout=10,
                )
            else:
                proc.terminate()
            try:
                proc.wait(timeout=12)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            release.set()
            server.shutdown()
        if not ok:
            log.seek(0)
            raise AssertionError("Packaged daemon did not connect: " + log.read())
print("PACKAGED_ASYNC_NETWORK_PASS")
