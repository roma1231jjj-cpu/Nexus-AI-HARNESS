from __future__ import annotations
import ctypes
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
root = Path(tempfile.mkdtemp(prefix="nexus-smoke-"))


def free_port() -> int:
    # Жёсткий порт 8897 падал, если после прошлого crashes-прогона там висел
    # демон: берём свободный у ядра.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


port = free_port()
# Секрет в env MCP-сервера не должен уйти в /api/state (маскирование
# рекурсивно), а недоступный MCP-сервер не должен держать старт демона.
(root / "data").mkdir(parents=True, exist_ok=True)
(root / "data" / "config.local.json").write_text(json.dumps({
    "mcp": {"servers": {
        "leaksvc": {"command": ["no-such-mcp-cmd"], "enabled": False,
                    "env": {"GITHUB_TOKEN": "ghp-smoke-leak-token"}},
        "hANGsvc": {"command": [sys.executable, "-c", "import time; time.sleep(120)"],
                    "enabled": True},
    }},
}, ensure_ascii=False), encoding="utf-8")
started_at = time.time()
port_ready_at = 0.0
env = dict(os.environ, NEXUS_ROOT=str(root), PYTHONIOENCODING="utf-8")

# terminate() без taskkill: на Linux — своя группа (гасим всех детей разом),
# на Windows — Job Object с kill-on-close: ядро убьёт дерево процессов демона
# (включая MCP-детей) даже если сам демон уже умер и finally в нём не сработал.
kwargs: dict = {}
job = None
if os.name == "nt":
    job = ctypes.windll.kernel32.CreateJobObjectW(None, None)
else:
    kwargs["start_new_session"] = True
proc = subprocess.Popen([sys.executable, "-u", "run.py", str(port)], cwd=REPO, env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs)
if job is not None:
    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_void_p),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32)]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [("_", ctypes.c_ulonglong * 6)]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("JobMemoryPeak", ctypes.c_size_t)]

    limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ctypes.windll.kernel32.SetInformationJobObject(
        job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    ctypes.windll.kernel32.AssignProcessToJobObject(
        job, ctypes.windll.kernel32.OpenProcess(0x1F0FFF, False, proc.pid))


def wait_port() -> None:
    global port_ready_at
    deadline = time.time() + 20
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit("daemon exited: " + (proc.stderr.read() if proc.stderr else ""))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                port_ready_at = time.time()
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
            return resp.status, dict(resp.headers), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8")


try:
    wait_port()
    # 0. недоступный MCP-сервер не держит старт: порт открыт быстро
    startup = port_ready_at - started_at
    assert startup < 10, f"демон стартовал {startup:.1f} с — MCP блокирует запуски"

    # 1. аноним: страница без meta-токена, API закрыт
    status, headers, page = get("/")
    assert status == 200, status
    assert not re.search(r'name="nexus-token"', page), "анониму ушёл meta-токен"
    assert "set-cookie" not in {k.lower() for k in headers}, headers
    status, _, _ = get("/api/state")
    assert status == 401, status

    token = (root / "data" / "token").read_text(encoding="utf-8").strip()
    status, _, _ = get(f"/api/state?token={token}")
    assert status == 401, "токен не должен приниматься из query"
    status, _, _ = get("/api/sessions/nope/events?token=" + token)
    assert status == 401, "SSE не должен принимать токен из query"

    # 2. вход по токену: cookie HttpOnly, страница теперь с meta-токеном
    # не-ASCII токен должен давать 401, а не 500 (compare_digest на str падает)
    status, _, _ = post("/api/login", {"token": "wrong-token"})
    assert status == 401, status
    status, _, _ = post("/api/login", {"token": "неверный"})
    assert status == 401, status
    status, _, _ = post("/api/login", {"token": "日本語"})
    assert status == 401, status
    # заголовок с не-ASCII (в сокет уходят UTF-8 байты): 401, WSGI не роняет
    mojibake = "日本語".encode("utf-8").decode("latin-1")
    status, _, _ = get("/api/state", {"X-Nexus-Token": mojibake})
    assert status == 401, status
    status, _, _ = get("/api/state",
                       {"X-Nexus-Token": "неверный".encode("utf-8").decode("latin-1")})
    assert status == 401, status
    status, headers, body = post("/api/login", {"token": token})
    assert status == 200 and "nx_token=" in (headers.get("Set-Cookie") or ""), (status, headers)
    cookie = headers["Set-Cookie"].split(";")[0]
    auth = {"Cookie": cookie}

    status, _, body = get("/api/state", auth)
    assert status == 200 and json.loads(body)["version"], (status, body[:100])
    state = json.loads(body)
    # /api/state больше не тащит training (69% ответа): он только в /api/training
    assert "training" not in state, list(state)
    # 2b. секрет из env MCP-сервера не должен уйти в state ни в каком виде
    assert "ghp-smoke-leak-token" not in body, body[:500]
    status, _, page = get("/", auth)
    match = re.search(r'name="nexus-token" content="([^"]+)"', page)
    assert status == 200 and match, (status, "нет meta-токена для авторизованного")
    assert match.group(1) == token, "meta-токен не совпадает с токеном демона"

    # заголовок X-Nexus-Token по-прежнему работает (curl/CLI)
    status, _, body = get("/api/state", {"X-Nexus-Token": token})
    assert status == 200 and json.loads(body)["version"], (status, body[:100])

    status, _, _ = post("/api/config", {"workspace": str(root / "ws")})
    assert status == 401, status
    status, _, _ = post("/api/config", {"workspace": str(root / "ws")},
                        {"X-Nexus-Token": token, "Origin": "http://evil.example"})
    assert status == 403, status
    status, _, _ = get("/api/sessions/nope/events", auth)
    assert status == 404, status

    # 2c. поиск: длинная строка обрезается, а не отражается целиком
    big_q = "x" * 50000
    status, _, body = get("/api/sessions?q=" + urllib.parse.quote(big_q), auth)
    assert status == 200, status
    assert len(json.loads(body)["query"]) <= 200, len(json.loads(body)["query"])

    # 3. секреты не уходят ни в state, ни в конфиг на диске
    providers = dict(state["config"].get("providers") or {})
    # base_url на закрытом порту: /api/state после сохранения дёргает провайдеров
    providers["leak"] = {"kind": "openai", "base_url": "http://127.0.0.1:9/v1",
                         "model": "m", "api_key": "sk-secret-123"}
    status, _, body = post("/api/config", {"providers": providers}, auth)
    assert status == 200, status
    state = json.loads(body)
    leaked = (state["config"].get("providers") or {}).get("leak") or {}
    assert "api_key" not in leaked, leaked
    saved = json.loads((root / "data" / "config.local.json").read_text(encoding="utf-8"))
    saved_leak = (saved.get("providers") or {}).get("leak") or {}
    assert "api_key" not in saved_leak, saved_leak
    assert saved_leak.get("model") == "m", saved_leak

    print("SMOKE OK", {"token_len": len(token), "version": state["version"]})
finally:
    # Гарантированный finally: гасим демона и всех его детей без taskkill
    # (на Linux taskkill отсутствует и FileNotFoundError раньше ронял
    # чистку процессов — на порту оставался живой run.py).
    try:
        if job is not None:
            # Закрытие handle Job Object убивает всё дерево демона.
            ctypes.windll.kernel32.CloseHandle(job)
    except OSError:
        pass
    for stop in (proc.terminate, proc.kill):
        try:
            stop()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            continue
    if os.name != "nt":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    if proc.stdout:
        proc.stdout.close()
    if proc.stderr:
        err = proc.stderr.read() if proc.stderr else ""
        try:
            proc.stderr.close()
        except OSError:
            pass
        if err.strip():
            print("DAEMON STDERR:", err[-2000:], file=sys.stderr)
    # Порт и data должны остаться чистыми: тест не оставляет мусора.
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            raise SystemExit(f"порт {port} ещё жив после остановки демона")
    except OSError:
        pass
    shutil.rmtree(root, ignore_errors=True)
