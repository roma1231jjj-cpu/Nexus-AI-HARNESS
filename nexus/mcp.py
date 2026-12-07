"""MCP-клиент Nexus: внешние серверы инструментов по stdio (JSON-RPC 2.0).

Конфиг: config["mcp"]["servers"] = {"browse": {"command": [...], "env": {...},
"class": "browser", "prefix": "mcp"}}.

Инструменты сервера регистрируются как mcp__<server>__<tool> и живут в общем
реестре tools.TOOLS, поэтому модель видит их наравне со встроенными.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .version import VERSION

LOG_LIMIT = 4000
MAX_MCP_TEXT = 100_000
MAX_MCP_LINE = 8 * 1024 * 1024

# Все запущенные MCP-процессы, включая ещё не прошедшие initialize: иначе
# сервер, упавший до попадания в hub.servers, оставался сиротой после выхода.
_LIVE_PIDS: set[int] = set()
_PID_LOCK = threading.Lock()


def _track_pid(pid: int) -> None:
    with _PID_LOCK:
        _LIVE_PIDS.add(pid)


def _forget_pid(pid: int) -> None:
    with _PID_LOCK:
        _LIVE_PIDS.discard(pid)


# Мягкое ожидание перед SIGKILL: stdio-сервер должен успеть дочитать
# shutdown и дописать лог; дальше — принудительно. Константы берём с
# запасом: на Windows у модуля signal нет SIGKILL.
SOFT_KILL_WAIT = 2.0
SIGKILL_SIG = getattr(signal, "SIGKILL", 9)
SIGTERM_SIG = getattr(signal, "SIGTERM", 15)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _reap(pid: int) -> None:
    """Забирает статус зомби-ребёнка: os.kill(pid, 0) считает зомби живым,
    из-за чего мягкое ожидание всегда выжидало весь SOFT_KILL_WAIT."""
    wnohang = getattr(os, "WNOHANG", None)
    if wnohang is None:
        return
    try:
        os.waitpid(pid, wnohang)
    except (OSError, ValueError):
        pass


def _kill_tree_posix(pid: int) -> None:
    # Некорневой killpg для не-лидера кидает ProcessLookupError и цель теряется
    # молча: групповой сигнал — только если процесс сам лидер, иначе по pid.
    try:
        leader = os.getpgid(pid) == pid
    except (OSError, AttributeError):
        return
    try:
        if leader:
            os.killpg(pid, SIGTERM_SIG)
        else:
            os.kill(pid, SIGTERM_SIG)
    except OSError:
        return
    deadline = time.time() + SOFT_KILL_WAIT
    while time.time() < deadline:
        _reap(pid)
        if not _alive(pid):
            return
        time.sleep(0.05)
    try:
        if leader:
            os.killpg(pid, SIGKILL_SIG)
        else:
            os.kill(pid, SIGKILL_SIG)
    except OSError:
        pass


def _kill_pid_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=10)
    else:
        _kill_tree_posix(pid)


def _hard_kill(pid: int) -> None:
    """Принудительное убийство без мягкого окна: применяется, когда время вышло."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        else:
            leader = False
            try:
                leader = os.getpgid(pid) == pid
            except (OSError, AttributeError):
                pass
            if leader:
                os.killpg(pid, SIGKILL_SIG)
            else:
                os.kill(pid, SIGKILL_SIG)
    except (OSError, subprocess.SubprocessError):
        pass


def _kill_orphan_one(pid: int) -> None:
    try:
        _kill_pid_tree(pid)
    except (OSError, subprocess.SubprocessError):
        pass
    _reap(pid)
    if not _alive(pid):
        return
    _hard_kill(pid)


def kill_orphans() -> None:
    """Гасит все живые процессы MCP-серверов: вызывается при exit демона.

    M2: раньше — 2 с мягкого ожидания на каждый процесс (4 сервера → 8 с на
    закрытии приложения). Теперь сигналы рассылаются параллельно, а ожидание
    одно на всех: ~SOFT_KILL_WAIT при любом числе процессов."""
    with _PID_LOCK:
        pids = list(_LIVE_PIDS)
    if not pids:
        return
    workers = [threading.Thread(target=_kill_orphan_one, args=(pid,), daemon=True)
               for pid in pids]
    for worker in workers:
        worker.start()
    deadline = time.time() + SOFT_KILL_WAIT + 1.0
    for worker in workers:
        worker.join(max(0.0, deadline - time.time()))
    for pid in pids:
        if _alive(pid):
            _hard_kill(pid)
        _reap(pid)
        _forget_pid(pid)


class McpError(RuntimeError):
    pass


class McpServer:
    def __init__(self, name: str, spec: dict[str, Any], log_dir: Path) -> None:
        self.name = name
        self.spec = spec
        # Имя сервера приходит из конфига: без чистки «../x» писал бы лог
        # вне data/logs.
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name))[:80] or "server"
        self.log_path = log_dir / f"mcp-{safe}.log"
        self.proc: subprocess.Popen | None = None
        self.pending: dict[int, queue.Queue] = {}
        self._next_id = 0
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._closed = threading.Event()
        self.info: dict[str, Any] = {}
        self.tools: list[dict[str, Any]] = []
        self.error = ""

    # ------------------------------------------------------------------ процесс
    def _log(self, text: str) -> None:
        try:
            with self._log_lock:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                if self.log_path.exists() and self.log_path.stat().st_size > 1_000_000:
                    os.replace(self.log_path, self.log_path.with_suffix(".log.1"))
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"[{time.strftime('%F %T')}] {text[:LOG_LIMIT]}\n")
        except OSError:
            pass

    def start(self) -> None:
        command = self.spec.get("command")
        if isinstance(command, str):
            command = [command]
        if not command:
            raise McpError("нет command")
        env = dict(os.environ)
        env.update({k: str(v) for k, v in (self.spec.get("env") or {}).items()})
        env.setdefault("PYTHONIOENCODING", "utf-8")
        popen_args: dict[str, Any] = {
            "stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
            "text": True, "encoding": "utf-8", "errors": "replace", "bufsize": 1, "env": env,
            "cwd": self.spec.get("cwd") or None,
        }
        if os.name == "nt":
            popen_args["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            # Своя группа: при остановке гасим и дочерние процессы сервера.
            popen_args["start_new_session"] = True
        self._closed.clear()
        try:
            self.proc = proc = subprocess.Popen(command, **popen_args)
            _track_pid(proc.pid)
            threading.Thread(target=self._read_stdout, daemon=True,
                             name=f"mcp-{self.name}-out").start()
            threading.Thread(target=self._read_stderr, daemon=True,
                             name=f"mcp-{self.name}-err").start()
            result = self.request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "nexus-harness", "version": VERSION},
            }, timeout=30)
            self.info = result if isinstance(result, dict) else {}
            self._notify("notifications/initialized", {})
            listing = self.request("tools/list", {}, timeout=30)
            found = listing.get("tools") if isinstance(listing, dict) else None
            self.tools = [item for item in found if isinstance(item, dict)][:256] if isinstance(
                found, list) else []
        except BaseException:
            self.close()
            raise
        self._log(f"подключён: {self.info.get('serverInfo', {}).get('name', '?')}, "
                  f"инструментов {len(self.tools)}")

    def _fail_pending(self) -> None:
        with self._lock:
            boxes = list(self.pending.values())
        for box in boxes:
            box.put(None)

    def _read_stdout(self) -> None:
        proc = self.proc
        if not proc or not proc.stdout:
            return
        try:
            # readline с ограничением не даёт серверу прислать гигантскую
            # строку и съесть память демона.
            proc.stdout.readline(0)
        except (OSError, ValueError):
            return
        try:
            while True:
                line = proc.stdout.readline(MAX_MCP_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_MCP_LINE:
                    self._log(f"слишком длинная строка от сервера (> {MAX_MCP_LINE} байт)")
                    # Дочитываем хвост, иначе следующий readline начнёт с середины.
                    while line and not line.endswith("\n"):
                        line = proc.stdout.readline(65536)
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    self._log(f"мусор в потоке: {line[:200]}")
                    continue
                if not isinstance(data, dict):
                    continue
                request_id = data.get("id")
                try:
                    with self._lock:
                        box = self.pending.get(request_id)
                except TypeError:
                    self._log(f"некорректный id: {str(request_id)[:120]}")
                    continue
                if box is not None:
                    box.put(data)
                elif request_id is None:
                    # Уведомления сервера не относятся к конкретному запросу.
                    if data.get("method"):
                        self._log(f"уведомление: {str(data.get('method'))[:120]}")
                else:
                    self._log(f"посторонний id: {request_id}")
        except (OSError, ValueError):
            pass
        self._closed.set()
        self._fail_pending()

    def _read_stderr(self) -> None:
        proc = self.proc
        if not proc or not proc.stderr:
            return
        try:
            while True:
                line = proc.stderr.readline(1_048_577)
                if not line:
                    break
                if len(line) > 1_048_576:
                    self._log("слишком длинная строка stderr от сервера")
                    while line and not line.endswith("\n"):
                        line = proc.stderr.readline(65536)
                    continue
                if line.strip():
                    self._log(line.strip())
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------------ обмен
    def _send(self, payload: dict[str, Any]) -> None:
        # Блокирующая запись в stdin не должна держать _lock: иначе поток
        # чтения ответов не сможет разобрать ответ и обе стороны зависнут.
        try:
            data = json.dumps(payload, ensure_ascii=False) + "\n"
        except (TypeError, ValueError, RecursionError) as exc:
            raise McpError(f"{self.name}: запрос не сериализован") from exc
        with self._write_lock:
            with self._lock:
                proc = self.proc
            if not proc or not proc.stdin:
                raise McpError("сервер не запущен")
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (OSError, ValueError) as exc:
                raise McpError(f"{self.name}: канал закрыт") from exc

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params: dict[str, Any], timeout: float = 60,
                stop: threading.Event | None = None) -> Any:
        box: queue.Queue = queue.Queue()
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            self.pending[request_id] = box
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            deadline = time.time() + timeout
            while time.time() < deadline:
                if stop is not None and stop.is_set():
                    raise McpError(f"{self.name}: остановлено пользователем")
                wait = max(0.05, min(0.5, deadline - time.time()))
                try:
                    data = box.get(timeout=wait)
                except queue.Empty:
                    if self._closed.is_set():
                        raise McpError(f"{self.name}: процесс закрыл поток") from None
                    continue
                if data is None:
                    raise McpError(f"{self.name}: процесс закрыл поток")
                if "error" in data:
                    err = data["error"]
                    message = err.get("message") if isinstance(err, dict) else err
                    raise McpError(f"{self.name}: {message or err}")
                return data.get("result")
            raise McpError(f"{self.name}: таймаут {method}")
        finally:
            self.pending.pop(request_id, None)

    def call(self, tool: str, arguments: dict[str, Any], timeout: float = 120,
             stop: threading.Event | None = None) -> str:
        result = self.request("tools/call", {"name": tool, "arguments": arguments},
                              timeout=timeout, stop=stop)
        if isinstance(result, dict) and result.get("isError"):
            self._log(f"{tool} вернул isError")
            # isError должен стать ok=false, иначе UI/модель считают
            # неудачный вызов успешным.
            raise McpError(_limit_text(_flatten(result)) or f"{tool}: isError")
        return _limit_text(_flatten(result))

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None:
            _forget_pid(proc.pid)
        if not proc:
            return
        self._closed.set()
        self._fail_pending()
        try:
            if proc.stdin:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            else:
                os.killpg(proc.pid, 15)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.terminate()
            except OSError:
                pass
        if os.name == "nt" and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, 9)
                else:
                    proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except (OSError, ValueError):
                pass
        self._fail_pending()


def _limit_text(text: str) -> str:
    if len(text) <= MAX_MCP_TEXT:
        return text
    return text[:MAX_MCP_TEXT] + "\n… [вывод MCP обрезан]"


def _flatten(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            chunks = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        chunks.append(str(item.get("text", "")))
                    else:
                        chunks.append(json.dumps(item, ensure_ascii=False))
                else:
                    chunks.append(str(item))
            text = "\n".join(chunks)
            if result.get("structuredContent") and not text:
                text = json.dumps(result["structuredContent"], ensure_ascii=False)
            return text
        return json.dumps(result, ensure_ascii=False)
    if isinstance(result, list):
        return "\n".join(_flatten(item) for item in result)
    return str(result)


class McpHub:
    """Держит все серверы из конфига и регистрирует их инструменты в tools.TOOLS."""

    def __init__(self, cfg: dict[str, Any], log_dir: Path) -> None:
        specs = (cfg or {}).get("servers") if isinstance(cfg, dict) else None
        self.specs = specs if isinstance(specs, dict) else {}
        self.log_dir = log_dir
        self.servers: dict[str, McpServer] = {}
        self.registered: list[str] = []
        self.stopped = threading.Event()

    def connect(self, progress: Any = None) -> list[dict[str, Any]]:
        """Подключает серверы по очереди; progress (если задан) получает строку
        статуса сразу после каждого сервера — демон не ждёт всех до конца."""
        status: list[dict[str, Any]] = []
        for name, spec in self.specs.items():
            if self.stopped.is_set():
                break
            if not isinstance(spec, dict) or spec.get("enabled") is False:
                continue
            server = McpServer(name, spec, self.log_dir)
            try:
                server.start()
            except Exception as exc:  # noqa: BLE001
                server.error = str(exc)
                row: dict[str, Any] = {"name": name, "ok": False, "error": str(exc)}
            else:
                if self.stopped.is_set():
                    # Демон закрывается, пока шел initialize: процесс уже
                    # запущен — гасим немедленно, не оставляем сиротой.
                    server.close()
                    break
                self.servers[name] = server
                row = {"name": name, "ok": True, "tools": len(server.tools)}
            status.append(row)
            if progress is not None:
                try:
                    progress(dict(row))
                except Exception:  # noqa: BLE001
                    pass
        return status

    def register(self, tools_module: Any) -> list[str]:
        for name, server in self.servers.items():
            prefix = server.spec.get("prefix") or "mcp"
            risk = server.spec.get("class") or "exec"
            for tool in server.tools:
                tool_name = str(tool.get("name") or "").strip()
                if not tool_name:
                    continue
                # Имена функций провайдера ограничены [A-Za-z0-9_-] и длиной
                # 64; точки/слэши из MCP иначе ломали запрос к модели.
                original = f"{prefix}__{name}__{tool_name}"
                exposed = re.sub(r"[^A-Za-z0-9_-]", "_", original)
                if len(exposed) > 64 or exposed in tools_module.TOOLS:
                    # sanitize мог склеить два разных имени (a.b / a_b).
                    exposed = exposed[:55] + "_" + hashlib.md5(
                        original.encode("utf-8")).hexdigest()[:8]
                schema = tool.get("inputSchema")
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}
                description = str(tool.get("description") or f"{name}: {tool_name}")[:600]

                def runner(ctx: Any, _server: McpServer = server, _tool: str = tool_name,
                           **kwargs: Any) -> str:
                    return _server.call(_tool, kwargs, stop=getattr(ctx, "stop", None))

                tools_module.register(exposed, risk, description, schema, runner)
                self.registered.append(exposed)
        return self.registered

    def close(self) -> None:
        self.stopped.set()
        for server in list(self.servers.values()):
            try:
                server.close()
            except Exception:  # noqa: BLE001
                pass
        self.servers.clear()
        # Сервер мог быть запущен, но ещё не дойти до self.servers (initialize
        # до 30 с) — все такие процессы гасим по трекингу pid'ов.
        kill_orphans()

    def summary(self) -> dict[str, Any]:
        return {
            "servers": [
                {"name": name, "ok": not s.error, "error": s.error, "tools": len(s.tools),
                 "info": s.info.get("serverInfo", {})}
                for name, s in self.servers.items()
            ],
            "registered": self.registered,
        }
