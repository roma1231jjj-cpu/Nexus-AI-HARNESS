from __future__ import annotations
import json, os, re, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request
from pathlib import Path

REPO = Path(r"E:\Nexus-AI-HARNESS")
root = Path(tempfile.mkdtemp(prefix="nexus-smoke-"))
port = 8897
env = dict(os.environ, NEXUS_ROOT=str(root), PYTHONIOENCODING="utf-8")
proc = subprocess.Popen([sys.executable, "-u", "run.py", str(port)], cwd=REPO, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

def wait_port() -> None:
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit("daemon exited: " + (proc.stderr.read() if proc.stderr else ""))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.2)
    raise SystemExit("port timeout")

def get(path: str, headers: dict[str, str] | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8")

def post(path: str, data: dict, headers: dict[str, str] | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=json.dumps(data).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")

try:
    wait_port()
    status, headers, page = get("/")
    match = re.search(r'name="nexus-token" content="([^"]+)"', page)
    assert status == 200 and match, (status, page[:100])
    token = match.group(1)
    assert "set-cookie" not in {k.lower() for k in headers}, headers
    status, _, _ = get("/api/state")
    assert status == 401, status
    status, _, _ = get(f"/api/state?token={token}")
    assert status == 401, status
    status, _, body = get("/api/state", {"X-Nexus-Token": token})
    assert status == 200 and json.loads(body)["version"], (status, body[:100])
    status, _ = post("/api/config", {"workspace": str(root / "ws")})
    assert status == 401, status
    status, _ = post("/api/config", {"workspace": str(root / "ws")},
                     {"X-Nexus-Token": token, "Origin": "http://evil.example"})
    assert status == 403, status
    status, _, _ = get(f"/api/sessions/nope/events?token={token}")
    assert status == 404, status
    print("SMOKE OK", {"token_len": len(token), "version": json.loads(body)["version"]})
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        proc.wait(timeout=5)
    if proc.stdout:
        err = proc.stderr.read() if proc.stderr else ""
        if err.strip():
            print("DAEMON STDERR:", err[-2000:], file=sys.stderr)
