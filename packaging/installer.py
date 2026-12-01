"""Установщик Nexus-AI-HARNESS: распаковывает портабельную сборку и делает ярлыки.

Собирается PyInstaller'ом с архивом внутри. Ставит без прав администратора:
%LOCALAPPDATA%\\Nexus-AI-HARNESS, ярлык на рабочем столе и в меню «Пуск»,
пишет деинсталлятор и запись в «Установка и удаление программ».
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from nexus.version import VERSION

APP_NAME = "Nexus-AI-HARNESS"
TARGET = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / APP_NAME

UNINSTALL_BAT = """@echo off
chcp 65001 >nul
echo Удаляю {name}...
taskkill /f /im Nexus-AI-HARNESS.exe >nul 2>&1
timeout /t 1 >nul
del "%USERPROFILE%\\Desktop\\{name}.lnk" >nul 2>&1
del "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\{name}.lnk" >nul 2>&1
reg delete "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{name}" /f >nul 2>&1
rem данные (сессии, обучение, снимки) не удаляем: переносим рядом и оставляем
set "BACKUP=%LOCALAPPDATA%\\{name}-data-%RANDOM%%RANDOM%"
if exist "%BACKUP%" set "BACKUP=%BACKUP%x"
set "DATA_OK=1"
if exist "{target}\\data" (
  move "{target}\\data" "%BACKUP%" >nul 2>&1
  if exist "{target}\\data" set "DATA_OK=0"
)
if "%DATA_OK%"=="0" (
  echo Не удалось сохранить data: удаление отменено, чтобы не потерять сессии и обучение.
  echo Закройте Nexus-AI-HARNESS и повторите удаление.
  timeout /t 5 >nul
  exit /b 1
)
rmdir /s /q "{target}" >nul 2>&1
echo Готово.
timeout /t 2 >nul
"""


def payload() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    expected = base / f"Nexus-AI-HARNESS-{VERSION}-portable.zip"
    if expected.is_file():
        return expected
    found = sorted(base.glob("Nexus-AI-HARNESS-*-portable.zip"))
    if not found:
        raise SystemExit("в установщике нет архива сборки")
    raise SystemExit(
        f"в установщике нет архива версии {VERSION}: {found[0].name}")


def _ps(value: object) -> str:
    """Экранирование для одинарной строки PowerShell."""
    return str(value).replace("'", "''")


def shortcut(target: Path, link: Path, workdir: Path) -> None:
    script = (
        "$ws = New-Object -ComObject WScript.Shell;"
        f"$s = $ws.CreateShortcut('{_ps(link)}');"
        f"$s.TargetPath = '{_ps(target)}';"
        f"$s.WorkingDirectory = '{_ps(workdir)}';"
        f"$s.Description = '{_ps(APP_NAME)}';"
        "$s.Save()"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", script], check=False)


def _safe_extract(bundle: zipfile.ZipFile, target: Path) -> None:
    """Zip Slip: имя из архива не должно выйти за папку установки."""
    base = target.resolve()
    total = 0
    for info in bundle.infolist():
        total += max(0, int(info.file_size))
        if total > 2 * 1024 * 1024 * 1024:
            raise SystemExit("архив сборки слишком большой")
        name = info.filename.replace("\\", "/")
        dest = (target / name).resolve()
        if not dest.is_relative_to(base):
            raise SystemExit(f"небезопасный путь в архиве: {info.filename}")
        if info.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        with bundle.open(info) as src, open(dest, "wb") as dst:
            shutil.copyfileobj(src, dst)


def main() -> int:
    archive = payload()
    print(f"{APP_NAME}: установка в {TARGET}")
    if TARGET.exists():
        for process in ("Nexus-AI-HARNESS.exe",):
            subprocess.run(["taskkill", "/f", "/im", process], capture_output=True)
    TARGET.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        _safe_extract(bundle, TARGET)

    exe = TARGET / "Nexus-AI-HARNESS.exe"
    if not exe.is_file():
        raise SystemExit("в архиве нет exe")

    # Деинсталлятор оставляет данные в data-<random>. Собираем все такие папки
    # (плюс старый фиксированный путь) от старых к новым, чтобы последние
    # правки победили, и удаляем только после успешного копирования.
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    legacy = local / f"{APP_NAME}-data"
    backups = [p for p in local.glob(f"{APP_NAME}-data-*") if p.is_dir()]

    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    backups.sort(key=_mtime)
    if legacy.is_dir():
        backups.insert(0, legacy)
    for backup in backups:
        try:
            shutil.copytree(backup, TARGET / "data", dirs_exist_ok=True)
            shutil.rmtree(backup)
        except (OSError, shutil.Error) as exc:
            print(f"данные из {backup} не восстановлены: {exc}")

    desktop = Path(os.environ.get("USERPROFILE") or Path.home()) / "Desktop" / f"{APP_NAME}.lnk"
    start = (Path(os.environ.get("APPDATA") or Path.home()) / "Microsoft" / "Windows" /
             "Start Menu" / "Programs" / f"{APP_NAME}.lnk")
    for link in (desktop, start):
        try:
            shortcut(exe, link, TARGET)
        except Exception as exc:  # noqa: BLE001
            print("ярлык не создан:", exc)

    # В .bat знак % раскрывается даже внутри кавычек: имя пользователя с %
    # иначе испортит путь к data при удалении.
    target_bat = str(TARGET).replace("%", "%%")
    (TARGET / "uninstall.bat").write_text(
        UNINSTALL_BAT.format(name=APP_NAME, target=target_bat), encoding="utf-8")

    uninstall_cmd = f'"{TARGET / "uninstall.bat"}"'
    subprocess.run(["reg", "add", rf"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}",
                    "/v", "DisplayName", "/d", APP_NAME, "/f"], capture_output=True)
    subprocess.run(["reg", "add", rf"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}",
                    "/v", "DisplayVersion", "/d", VERSION, "/f"], capture_output=True)
    subprocess.run(["reg", "add", rf"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}",
                    "/v", "UninstallString", "/d", uninstall_cmd, "/f"], capture_output=True)
    subprocess.run(["reg", "add", rf"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}",
                    "/v", "InstallLocation", "/d", str(TARGET), "/f"], capture_output=True)

    print("запускаю приложение")
    subprocess.Popen([str(exe)], cwd=str(TARGET), close_fds=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        ctypes.windll.user32.MessageBoxW(0, str(exc), "Ошибка установки", 0x10)
        raise
