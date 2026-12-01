"""Хуки Nexus: внешние команды на события агента.

Аналог pi.on() из pi-coding-agent. Хук — {name, command, timeout} в data/hooks.json
по имени события. Команда получает JSON на stdin, переменные NEXUS_EVENT и
NEXUS_WORKSPACE. Код возврата 2 на pre_tool блокирует вызов, stderr уходит модели
как причина отказа.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

EVENTS = (
    "session_start",
    "before_agent_start",
    "pre_tool",
    "post_tool",
    "on_error",
    "turn_end",
    "agent_end",
    "session_end",
)


class Hooks:
    def __init__(self, path: Path, workspace: Path) -> None:
        self.path = path.resolve()
        self.workspace = workspace.resolve()
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.root = self.path.parent.parent
        self.log_path = self.path.parent / "logs" / "hooks.log"
        self.load_error = ""
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()
        self.load()

    # ---------------------------------------------------------------- загрузка
    def load(self) -> None:
        raw: dict[str, Any] = {}
        self.load_error = ""
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError, RecursionError) as exc:
                self.load_error = f"hooks.json не прочитан: {exc}"
                self._log(self.load_error)
                raw = {}
        else:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(
                    json.dumps({event: [] for event in EVENTS}, ensure_ascii=False, indent=2),
                    encoding="utf-8")
            except OSError as exc:
                self.load_error = f"hooks.json не создан: {exc}"
                self._log(self.load_error)
        if not isinstance(raw, dict):
            self.load_error = "hooks.json: ожидался объект событий"
            self._log(self.load_error)
            raw = {}
        self.events = {
            event: [item for item in items
                    if isinstance(item, dict) and isinstance(item.get("command"), str)
                    and item["command"].strip()]
            for event, items in raw.items()
            if event in EVENTS and isinstance(items, list)
        }

    def active(self, event: str) -> bool:
        return bool(self.events.get(event))

    def summary(self) -> dict[str, int]:
        return {event: len(items) for event, items in self.events.items() if items}

    # ---------------------------------------------------------------- вызов
    def _log(self, line: str) -> None:
        with self._log_lock:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                if self.log_path.exists() and self.log_path.stat().st_size > 1_000_000:
                    os.replace(self.log_path, self.log_path.with_suffix(".log.1"))
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"[{time.strftime('%F %T')}] {line}\n")
            except OSError:
                pass

    def run(self, event: str, payload: dict[str, Any], blockable: bool = False) -> tuple[bool, str]:
        hooks = self.events.get(event) or []
        if not hooks:
            return True, ""
        try:
            body = json.dumps({"event": event, **payload}, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError) as exc:
            self._log(f"{event}: payload не сериализован ({exc})")
            if blockable:
                return False, f"хук {event} не получил аргументы — действие заблокировано"
            return True, ""
        env = dict(os.environ)
        env.update({"NEXUS_EVENT": event, "NEXUS_WORKSPACE": str(self.workspace),
                    "PYTHONIOENCODING": "utf-8"})
        for hook in hooks:
            name = hook.get("name") or hook["command"][:40]
            try:
                timeout = float(hook.get("timeout", 20))
                if not 0.1 <= timeout <= 300:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                timeout = 20.0
            raw_shell = hook.get("shell", True)
            if isinstance(raw_shell, str):
                shell = raw_shell.strip().lower() not in ("", "0", "false", "no", "off")
            else:
                shell = bool(raw_shell)
            launcher = f'"{sys.executable}"'
            if not getattr(sys, "frozen", False):
                # В исходниках sys.executable — это python.exe, а не app_main.py.
                launcher += f' "{self.root / "app_main.py"}"'
            command = (hook["command"].replace("{root}", str(self.root))
                       .replace("{python}", launcher))
            if shell:
                argv: str | list[str] = command
            else:
                # shell=False: Windows-пути с пробелами и обратными слэшами
                # нельзя резать обычным .split().
                try:
                    argv = [part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"'
                            else part for part in shlex.split(command, posix=False)]
                except ValueError as exc:
                    self._log(f"{event}/{name}: кривая команда ({exc})")
                    if blockable:
                        return False, f"хук {name}: кривая команда"
                    continue
            try:
                code, out, err, timed_out = self._spawn(
                    argv, body, env, timeout, shell,
                    str(self.workspace) if self.workspace.exists() else None)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self._log(f"{event}/{name}: не запустился ({exc})")
                if blockable:
                    return False, f"хук {name} не запустился ({exc}) — действие заблокировано"
                continue
            if timed_out:
                self._log(f"{event}/{name}: таймаут {timeout:g} с")
                if blockable:
                    return False, f"хук {name} не ответил за {timeout:g} с — действие заблокировано"
                continue
            if out:
                self._log(f"{event}/{name}: {out[:400]}")
            if code == 2:
                if blockable:
                    return False, err or out or f"хук {name} запретил действие"
                self._log(f"{event}/{name}: блокировка проигнорирована (событие не блокирующее)")
            elif code != 0:
                self._log(f"{event}/{name}: код {code} {err[:200]}")
        return True, ""

    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            else:
                os.killpg(proc.pid, 9)
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _spawn(self, argv: Any, body: str, env: dict[str, str], timeout: float,
               shell: bool, cwd: str | None) -> tuple[int, str, str, bool]:
        """Запуск хука с ограничением памяти: вывод идёт в temp-файлы, не в RAM."""
        with tempfile.TemporaryFile() as out_fh, tempfile.TemporaryFile() as err_fh:
            popen_args: dict[str, Any] = {
                "shell": shell, "stdin": subprocess.PIPE, "stdout": out_fh,
                "stderr": err_fh, "env": env, "cwd": cwd,
            }
            if os.name == "nt":
                popen_args["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            else:
                popen_args["start_new_session"] = True
            proc = subprocess.Popen(argv, **popen_args)
            timed_out = False
            try:
                proc.communicate(input=body.encode("utf-8"), timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                self._kill_tree(proc)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            out_fh.seek(0)
            err_fh.seek(0)
            out = out_fh.read(65536).decode("utf-8", "replace").strip()
            err = err_fh.read(65536).decode("utf-8", "replace").strip()
            return proc.returncode if proc.returncode is not None else -1, out, err, timed_out

    def fire(self, event: str, **fields: Any) -> None:
        if not self.active(event):
            return
        try:
            with self._lock:
                self.run(event, fields)
        except Exception as exc:  # noqa: BLE001
            # Хук — вспомогательный процесс: его сбой не должен валить ход.
            self._log(f"{event}: сбой хука {type(exc).__name__}: {exc}")

    def pre_tool(self, tool_name: str, args: dict[str, Any], session_id: str) -> tuple[bool, str]:
        if not self.active("pre_tool"):
            return True, ""
        with self._lock:
            return self.run("pre_tool", {"tool": tool_name, "args": args, "session": session_id},
                            blockable=True)

    def post_tool(self, tool_name: str, args: dict[str, Any], output: str, ok: bool,
                  session_id: str, ms: int) -> None:
        if not self.active("post_tool"):
            return
        with self._lock:
            self.run("post_tool", {"tool": tool_name, "args": args, "output": output[:4000],
                                   "ok": ok, "session": session_id, "ms": ms})

    def on_error(self, session_id: str, text: str) -> None:
        if not self.active("on_error"):
            return
        try:
            with self._lock:
                self.run("on_error", {"session": session_id, "error": text[:4000]})
        except Exception as exc:  # noqa: BLE001
            self._log(f"on_error: сбой хука {type(exc).__name__}: {exc}")
