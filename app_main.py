"""Точка входа Nexus-AI-HARNESS: и для портабельного exe, и для запуска из исходников.

    Nexus-AI-HARNESS.exe            поднять демон и открыть окно
    Nexus-AI-HARNESS.exe --port 8850
    Nexus-AI-HARNESS.exe --no-browser
    Nexus-AI-HARNESS.exe --update
    Nexus-AI-HARNESS.exe --check-update
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from nexus import config, update
from nexus.cli import PortError, port_from_args
from nexus.version import VERSION


def port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def nexus_health(port: int) -> bool:
    """Отличает наш демон от чужого приложения на том же порту."""
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/health", timeout=1.5) as resp:
            data = json.loads(resp.read(4096).decode("utf-8"))
        return (isinstance(data, dict) and data.get("ok") is True
                and isinstance(data.get("version"), str))
    except (OSError, ValueError, json.JSONDecodeError, http.client.HTTPException,
            RecursionError):
        return False


def seed_bundle_data() -> None:
    """В onefile data/hooks лежит во временной папке; переносим её один раз."""
    bundle = getattr(sys, "_MEIPASS", None)
    if not bundle:
        return
    source = Path(bundle) / "data"
    if not source.is_dir():
        return
    try:
        items = list(source.rglob("*"))
    except OSError:
        return
    for item in items:
        try:
            if not item.is_file():
                continue
            relative = item.relative_to(source)
            target = config.DATA / relative
            if target.is_symlink():
                # Не копируем сквозь ссылку в data: это запись вне каталога.
                continue
            if target.exists() and target.stat().st_size > 0:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
        except OSError:
            continue


def prepare() -> None:
    for folder in (config.DATA, config.SESSIONS, config.WORKSPACE, config.SHOTS,
                   config.DATA / "logs", config.DATA / "training"):
        folder.mkdir(parents=True, exist_ok=True)
    seed_bundle_data()
    if not config.CONFIG_PATH.exists():
        config.save(config.load())


def open_window(url: str) -> None:
    """Открывает интерфейс в отдельном окне, если есть браузер с режимом --app."""
    candidates = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles%\Vivaldi\Application\vivaldi.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Vivaldi\Application\vivaldi.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for exe in candidates:
        if os.path.exists(exe):
            try:
                subprocess.Popen([exe, f"--app={url}", "--window-size=1180,900"],
                                 close_fds=True)
            except OSError:
                continue
            return
    webbrowser.open(url)


def open_when_ready(url: str, port: int) -> None:
    """Не открываем окно, если демон не поднялся (например, порт занят)."""
    # MCP-серверы и хуки могут стартовать десятки секунд: не теряем окно
    # через 5 секунд, если демон ещё не успел открыть порт.
    for _ in range(600):
        if nexus_health(port):
            open_window(url)
            return
        time.sleep(0.1)


def run_hook(script: str) -> int:
    """Запуск внешнего хука внутри exe: python в портабельной сборке нет."""
    import runpy
    path = Path(script)
    if not path.is_file():
        print(f"hook not found: {path}", file=sys.stderr)
        return 2
    sys.argv = [str(path)]
    runpy.run_path(str(path), run_name="__main__")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if "--run-hook" in args:
        index = args.index("--run-hook")
        if index + 1 >= len(args):
            print("--run-hook needs a script path", file=sys.stderr)
            return 2
        return run_hook(args[index + 1])
    if "--version" in args:
        print(f"Nexus-AI-HARNESS {VERSION}")
        return 0
    if "--update" in args:
        result = update.apply()
        print(result.get("output") or result.get("reason") or "готово")
        if result.get("ok") and update.apply_pending():
            print("обновление скачано — применяю при перезапуске")
        return 0 if result.get("ok") else 1
    if "--check-update" in args:
        print(update.check(force=True))
        return 0

    if update.apply_pending():
        print("обновление скачано — перезапускаюсь с новой версии")
        return 0

    prepare()
    try:
        port = port_from_args(args)
    except PortError as exc:
        print(f"Nexus-AI-HARNESS: {exc}", file=sys.stderr)
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, str(exc), "Nexus-AI-HARNESS", 0x10)
        except Exception:  # noqa: BLE001
            pass
        return 2
    url = f"http://127.0.0.1:{port}/"

    if port_busy(port):
        if not nexus_health(port):
            print(f"Nexus-AI-HARNESS: порт {port} занят другим приложением",
                  file=sys.stderr)
            return 2
        print(f"демон уже работает: {url}")
        if "--no-browser" not in args:
            open_window(url)
        return 0

    if "--no-browser" not in args:
        threading.Thread(target=open_when_ready, args=(url, port),
                         daemon=True, name="nexus-open-window").start()

    from nexus.daemon import serve
    print(f"Nexus-AI-HARNESS {VERSION}: {url}")
    try:
        serve(port=port)
    except OSError as exc:
        print(f"Nexus-AI-HARNESS: не удалось занять порт {port}: {exc}",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
