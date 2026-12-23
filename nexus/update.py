"""Автообновление Nexus-AI-HARNESS из git-репозитория.

Проверка тихая: `git fetch` раз в несколько часов, сравнение с upstream.
Применение — `git pull --ff-only`, поэтому локальные правки не затираются:
если ветки разошлись, обновление вежливо отказывается.

    python run.py --update     # обновить и выйти
    python -m nexus.update     # то же самое
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import stat as stat_module
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any

from . import config
from .version import ASSETS, RELEASES_API, VERSION

ROOT = config.ROOT
FROZEN = config.FROZEN
STAMP = ROOT / "data" / ".update-check"
CHECK_EVERY = 6 * 3600
BACKUP_KEEP = 3
BACKUP_FILES = ("config.local.json", "config.json", "hooks.json", "token")
BACKUP_NAME_RE = re.compile(r"^b-\d{8}T\d{6}(?:\.\d+)?(?:-\d+)?Z$")
UPDATE_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "api.github.com",
    "release-assets.githubusercontent.com",
}


def _copy_with_mode(source: Path, target: Path) -> None:
    """M1: копия наследует права оригинала — token с 0600 не превращается в 0644.
    На Windows chmod управляет только флагом «только чтение», большего ОС не даёт."""
    target.write_bytes(source.read_bytes())
    try:
        os.chmod(target, stat_module.S_IMODE(source.stat().st_mode))
    except OSError:
        pass


def data_backup() -> dict[str, Any]:
    """Копия критичных файлов в data/.backup перед применением обновления; данными не обмениваемся, держать 3."""
    return _make_backup(reason="update")


def snapshot_data() -> str:
    """Снимок текущего состояния перед откатом (используется backup_restore). Имя возвращается, пусто при неудаче."""
    result = _make_backup(reason="pre_restore")
    return str(result.get("backup_name") or "") if result.get("ok") else ""


def _make_backup(reason: str) -> dict[str, Any]:
    data = config.DATA
    if not data.is_dir():
        return {"ok": True}
    root = data / ".backup"
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    suffix = f".{int(time.time() * 1e6) % 1000000}Z"  # микросекунды, без дробной части
    target = root / f"b-{stamp}{suffix}"
    # Счётчик на случай collisions в пределах ~1 мс.
    counter = 1
    while target.is_dir() or target.exists():
        target = root / f"b-{stamp}-{counter}Z"
        counter += 1
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "reason": str(exc)}
    copied: list[str] = []
    for name in BACKUP_FILES:
        source = data / name
        try:
            if not source.is_file() or source.is_symlink():
                continue
            _copy_with_mode(source, target.joinpath(name))
            copied.append(name)
        except OSError:
            continue
    try:
        target.joinpath("manifest.json").write_text(
            json.dumps({"created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "reason": reason, "files": copied}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    names: list[str] = []
    try:
        names = [p.name for p in root.iterdir() if p.is_dir() and p.name.startswith("b-")]
    except OSError:
        names = []
    names.sort(reverse=True)
    for name in names[BACKUP_KEEP:]:
        try:
            shutil.rmtree(root / name)
        except OSError:
            continue
    return {"ok": True, "backup": str(target), "backup_name": target.name, "files": copied}


def backup_list() -> dict[str, Any]:
    """Список копий из data/.backup: имя, время создания, файлы из манифеста."""
    root = config.DATA / ".backup"
    items: list[dict[str, Any]] = []
    try:
        dirs = sorted((p for p in root.iterdir()
                       if p.is_dir() and not p.is_symlink()
                       and BACKUP_NAME_RE.fullmatch(p.name)),
                      key=lambda p: p.name, reverse=True)
    except OSError:
        dirs = []
    for d in dirs:
        created = ""
        files: list[str] = []
        try:
            manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            if isinstance(manifest, dict):
                created = str(manifest.get("created") or "")
                if isinstance(manifest.get("files"), list):
                    files = [str(x) for x in manifest["files"]]
        except (OSError, ValueError, RecursionError):
            pass
        items.append({"name": d.name, "created": created, "files": files})
    return {"ok": True, "backups": items}


def backup_restore(name: str = "") -> dict[str, Any]:
    """Откат критичных файлов из копии data/.backup/<name> в data/.

    Восстанавливаются только имена из BACKUP_FILES: чужой файл в копии не
    попадает в data, ссылка не разворачивается. Права копируются с копии
    (token остаётся 0600). Токен/config применяются после перезапуска демона.
    """
    name = str(name or "")
    if not BACKUP_NAME_RE.fullmatch(name):
        return {"ok": False, "reason": "неверное имя копии",
                "code": "ev.backupBadName", "vars": {"name": name[:40]}}
    data = config.DATA
    source = data / ".backup" / name
    if not source.is_dir() or source.is_symlink():
        return {"ok": False, "reason": "нет такой копии",
                "code": "ev.backupNoDir", "vars": {"name": name}}
    restored: list[str] = []
    try:
        entries = list(source.iterdir())
    except OSError as exc:
        return {"ok": False, "reason": str(exc), "code": "ev.backupRestoreFailed",
                "vars": {"e": str(exc)}}
    # Снимок текущего состояния перед откатом: без него ошибочный откат
    # необратим — вернуть «как было до отката» было нечем.
    pre_restore = snapshot_data()
    for file in entries:
        if not file.is_file() or file.is_symlink() or file.name not in BACKUP_FILES:
            continue
        target = data / file.name
        if target.is_symlink():
            continue
        try:
            _copy_with_mode(file, target)
        except OSError as exc:
            return {"ok": False, "reason": f"{file.name}: {exc}",
                    "code": "ev.backupRestoreFailed", "vars": {"e": str(exc)}}
        restored.append(file.name)
    if not restored:
        return {"ok": False, "reason": "в копии нет критичных файлов",
                "code": "ev.backupEmpty", "vars": {"name": name}}
    return {"ok": True, "restored": restored, "name": name, "pre_restore": pre_restore}


def _git(*args: str, timeout: float = 60) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return done.returncode, (done.stdout or "").strip() + (done.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def available() -> bool:
    if FROZEN:
        return True
    return (ROOT / ".git").exists() and _git("rev-parse", "--is-inside-work-tree")[0] == 0


def _version_tuple(text: str) -> tuple[int, ...]:
    value = str(text or "").strip().lstrip("vV").split("-", 1)[0]
    try:
        return tuple(int(part) for part in value.split(".") if part.isdigit())
    except ValueError:
        return (0,)


def _write_stamp(result: dict[str, Any]) -> None:
    try:
        STAMP.parent.mkdir(parents=True, exist_ok=True)
        STAMP.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _release() -> dict[str, Any]:
    request = urllib.request.Request(RELEASES_API, headers={
        "User-Agent": f"Nexus-AI-HARNESS/{VERSION}",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(request, timeout=25) as response:
        raw = response.read(3 * 1024 * 1024 + 1)
    if len(raw) > 3 * 1024 * 1024:
        raise ValueError("ответ GitHub слишком большой")
    return json.loads(raw.decode("utf-8"))


def _stamp_fresh() -> bool:
    try:
        return STAMP.exists() and time.time() - STAMP.stat().st_mtime < CHECK_EVERY
    except OSError:
        return False


def _frozen_status(force: bool = False) -> dict[str, Any]:
    fresh = _stamp_fresh()
    cached: dict[str, Any] = {}
    if STAMP.exists():
        try:
            raw_cached = json.loads(STAMP.read_text(encoding="utf-8"))
            cached = raw_cached if isinstance(raw_cached, dict) else {}
        except (OSError, ValueError, RecursionError):
            cached = {}
    if not force and fresh and cached.get("mode") == "release":
        # Старый кэш мог считать «более новой» любую другую версию, включая
        # откат на предыдущий тег.
        cached["behind"] = int(_version_tuple(str(cached.get("latest") or ""))
                               > _version_tuple(VERSION))
        return cached
    try:
        data = _release()
        if not isinstance(data, dict):
            raise ValueError("GitHub вернул не объект релиза")
        latest = str(data.get("tag_name") or "")
        raw_assets = data.get("assets") if isinstance(data.get("assets"), list) else []
        assets = [{"name": item.get("name"), "url": item.get("browser_download_url"),
                   "size": item.get("size"), "digest": item.get("digest")}
                  for item in raw_assets if isinstance(item, dict)]
        latest_version = latest.lstrip("vV")
        result = {
            "ok": True, "mode": "release", "current": VERSION, "latest": latest_version,
            "behind": int(_version_tuple(latest_version) > _version_tuple(VERSION)),
            "html": data.get("html_url"), "assets": assets,
            "dirty": False, "checked": int(time.time()),
        }
    except (urllib.error.URLError, OSError, ValueError, TypeError,
            json.JSONDecodeError, http.client.HTTPException, RecursionError) as exc:
        result = {"ok": False, "mode": "release", "reason": f"нет связи с GitHub: {exc}",
                  "code": "ev.updateOffline", "vars": {"e": str(exc)},
                  "current": VERSION, "checked": int(time.time())}
    _write_stamp(result)
    return result


def status() -> dict[str, Any]:
    if FROZEN:
        return _frozen_status()
    if not available():
        return {"ok": False, "reason": "это не git-копия", "code": "ev.updateNotGit", "vars": {}}
    code, branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if code != 0:
        return {"ok": False, "reason": branch[:200], "code": "ev.updateGitError",
                "vars": {"e": branch[:200]}}
    _, remote = _git("remote", "get-url", "origin")
    _, local = _git("rev-parse", "--short", "HEAD")
    _, when = _git("log", "-1", "--format=%cI")
    _, subject = _git("log", "-1", "--format=%s")
    _, drifts = _git("status", "--porcelain")
    behind = ahead = 0
    if remote:
        code, counts = _git("rev-list", "--left-right", "--count", f"HEAD...origin/{branch}")
        if code == 0 and counts:
            parts = counts.split()
            if len(parts) == 2:
                try:
                    ahead, behind = int(parts[0]), int(parts[1])
                except ValueError:
                    ahead = behind = 0
    return {
        "ok": True, "branch": branch, "remote": remote, "commit": local,
        "committed": when, "subject": subject, "behind": behind, "ahead": ahead,
        "dirty": bool(drifts.strip()),
        "checked": int(time.time()),
    }


def check(force: bool = False) -> dict[str, Any]:
    if FROZEN:
        return _frozen_status(force=force)
    if not available():
        return {"ok": False, "reason": "это не git-копия", "code": "ev.updateNotGit", "vars": {}}
    fresh = _stamp_fresh()
    if not force and fresh:
        return status()
    fetch_code, fetch_out = _git("fetch", "--quiet", "--prune", timeout=90)
    result = status()
    if fetch_code != 0:
        result["ok"] = False
        result["fetch_error"] = fetch_out[-500:] or "git fetch завершился с ошибкой"
    _write_stamp(result)
    return result


def apply() -> dict[str, Any]:
    if FROZEN:
        return _apply_release()
    if not available():
        return {"ok": False, "reason": "это не git-копия", "code": "ev.updateNotGit", "vars": {}}
    before = status()
    if not before.get("remote"):
        return {"ok": False, "reason": "не задан origin", "code": "ev.updateNoRemote", "vars": {}}
    if before.get("dirty"):
        return {"ok": False, "reason": "есть локальные правки, обновление отложено",
                "code": "ev.updateDirty", "vars": {}, "dirty": True}
    backup = data_backup()
    code, output = _git("pull", "--ff-only", timeout=180)
    after = status()
    return {"ok": code == 0, "output": output[-1500:], "before": before, "after": after,
            "backup": backup}


def main() -> int:
    result = apply()
    print(json.dumps(result, ensure_ascii=False, indent=2)[:2000])
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())


def _apply_release() -> dict[str, Any]:
    """Портабельная сборка: качает новый exe рядом и подменяет его при перезапуске."""
    state = _frozen_status(force=True)
    if not state.get("ok"):
        return {"ok": False, "reason": state.get("reason", "нет данных о релизе"),
                "code": state.get("code") or "ev.updateNoRelease",
                "vars": state.get("vars") or {}}
    if not state.get("behind"):
        return {"ok": True, "output": f"уже последняя версия ({VERSION})",
                "code": "ev.updateLatest", "vars": {"v": VERSION}}
    backup = data_backup()
    exe = Path(sys_executable())
    assets = state.get("assets") if isinstance(state.get("assets"), list) else []
    asset = next((a for a in assets if isinstance(a, dict)
                  and a.get("name") == ASSETS["portable"]), None)
    if not asset:
        return {"ok": False, "reason": "в релизе нет файла Nexus-AI-HARNESS.exe",
                "code": "ev.updateNoAsset", "vars": {}}
    target = exe.with_suffix(".exe.new")
    if target.is_symlink():
        # Иначе запись «нового exe» уйдёт в чужой файл по ссылке.
        return {"ok": False, "reason": "файл обновления .exe.new — символическая ссылка",
                "code": "ev.updateBadAsset", "vars": {}}
    url = str(asset.get("url") or "")
    host = urlsplit(url).hostname.lower() if url else ""
    if urlsplit(url).scheme != "https" or host not in UPDATE_HOSTS:
        # Не даём подменить exe адресом вне GitHub или file://-ссылкой:
        # актуатор релиза задаёт и URL, и digest, но ограничение хостов
        # держит даже подменённый манифест в узком коридоре.
        return {"ok": False, "reason": "в релизе небезопасная ссылка на exe",
                "code": "ev.updateBadAsset", "vars": {"host": host}}
    digest = str(asset.get("digest") or "").lower()
    if not digest.startswith("sha256:"):
        # Релиз без_sha256 не ставим: «что дали, то и поставим» — это не
        # проверка, а надежда.
        return {"ok": False, "reason": "в релизе нет sha256-дайджеста ассета",
                "code": "ev.updateNoDigest", "vars": {}}
    try:
        expect_size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        expect_size = 0
    max_size = 512 * 1024 * 1024
    if expect_size > max_size:
        return {"ok": False, "reason": "файл обновления слишком большой",
                "code": "ev.updateBadAsset", "vars": {}}
    hasher = hashlib.sha256()
    total = 0

    def drop() -> None:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass

    try:
        request = urllib.request.Request(url, headers={
            "User-Agent": f"Nexus-AI-HARNESS/{VERSION}"})
        with urllib.request.urlopen(request, timeout=180) as response, open(target, "wb") as fh:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_size:
                    raise ValueError("файл обновления слишком большой")
                hasher.update(chunk)
                fh.write(chunk)
    except (urllib.error.URLError, OSError, ValueError,
            http.client.HTTPException) as exc:
        drop()
        return {"ok": False, "reason": f"не скачалось: {exc}",
                "code": "ev.updateDownloadFailed", "vars": {"e": str(exc)}}
    if expect_size and total != expect_size:
        drop()
        return {"ok": False, "reason": f"скачано {total} байт вместо {expect_size} — файл оборван",
                "code": "ev.updateDownloadFailed", "vars": {}}
    if digest.startswith("sha256:") and hasher.hexdigest() != digest[7:]:
        drop()
        return {"ok": False, "reason": "SHA-256 скачанного файла не совпал с релизом",
                "code": "ev.updateHashMismatch", "vars": {}}
    return {"ok": True, "output": f"скачана версия {state.get('latest')} — применится при следующем запуске",
            "code": "ev.updateDownloaded", "vars": {"v": state.get("latest")},
            "pending": str(target), "backup": backup}


def sys_executable() -> str:
    import sys

    return sys.executable if FROZEN else str(ROOT / "Nexus-AI-HARNESS.exe")


def apply_pending() -> bool:
    """Подменяет exe, скачанный прошлым обновлением. Возвращает True, если нужен рестарт."""
    if not FROZEN:
        return False
    exe = Path(sys_executable())
    fresh = exe.with_suffix(".exe.new")
    try:
        if not fresh.exists() or fresh.stat().st_size < 1_000_000:
            return False
    except OSError:
        return False
    script = exe.with_suffix(".update.bat")

    def bat(path: Path) -> str:
        # В .bat знак % раскрывается даже внутри кавычек.
        return str(path).replace("%", "%%")

    lines = [
        "@echo off",
        "timeout /t 2 >nul",
        f'move /y "{bat(fresh)}" "{bat(exe)}" >nul',
        "if errorlevel 1 (",
        f'  start "" "{bat(exe)}"',
        '  del "%~f0"',
        "  exit /b 1",
        ")",
        f'start "" "{bat(exe)}"',
        'del "%~f0"',
    ]
    try:
        script.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8", newline="")
        subprocess.Popen(["cmd", "/c", str(script)], creationflags=0x00000008,
                         close_fds=True)
    except OSError:
        # Каталог только для чтения: обновление останется на следующий запуск.
        return False
    return True
