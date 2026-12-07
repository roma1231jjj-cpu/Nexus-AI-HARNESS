"""Хранение сессий: один JSON-файл на сессию, атомарная запись."""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import protocol
from .config import SESSIONS

_lock = threading.RLock()
DEFAULT_TITLE = "Новая сессия"
ID_RE = re.compile(r"^ses_[0-9a-f]{20}$")
MAX_SESSION_BYTES = 32 * 1024 * 1024
MAX_SUMMARY_CACHE = 512
# Не кэшируем текст гигантских сессий — считаем на каждый поиск.
MAX_TEXT_CACHE_ENTRY = 2 * 1024 * 1024


class Store:
    def __init__(self, root: Path = SESSIONS) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._summary: dict[str, tuple[int, int, dict[str, Any]]] = {}
        # Кэш поиска: путь → (mtime_ns, size, текст в нижнем регистре).
        self._text: dict[str, tuple[int, int, str]] = {}

    def _summary_of(self, path: Path, session: dict[str, Any]) -> dict[str, Any]:
        title = session.get("title") or "Без названия"
        messages = session.get("messages")
        session_id = session.get("id")
        return {
            "id": session_id if isinstance(session_id, str) else path.stem,
            "title": str(title)[:200],
            "auto_title": bool(session.get("auto_title", False)),
            "updated": session.get("updated", 0),
            "created": session.get("created", 0),
            "messages": len(messages) if isinstance(messages, list) else 0,
        }

    def _cache(self, key: str, value: tuple[int, int, dict[str, Any]]) -> None:
        # Кэш не должен расти вместе с числом когда-либо увиденных сессий.
        if key not in self._summary and len(self._summary) >= MAX_SUMMARY_CACHE:
            oldest = next(iter(self._summary), None)
            if oldest is not None:
                self._summary.pop(oldest, None)
        self._summary[key] = value

    # ---------------------------------------------------------------- служебное
    def _path(self, session_id: str) -> Path | None:
        # id приходит из URL: без проверки формата "../config" читает и
        # перезаписывает файлы вне каталога сессий.
        if not isinstance(session_id, str) or not ID_RE.fullmatch(session_id):
            return None
        return self.root / f"{session_id}.json"

    def _write(self, session: dict[str, Any], create: bool = False) -> bool:
        path = self._path(str(session.get("id") or ""))
        if path is None:
            return False
        tmp = path.with_suffix(".json.tmp")
        with _lock:
            if not create and not path.exists():
                # сессию удалили, пока шёл ход, — не воскрешаем её
                return False
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(session, ensure_ascii=False))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
            except Exception:
                # Битая сессия не должна оставлять .json.tmp навсегда.
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
        return True

    # ---------------------------------------------------------------- API
    def list(self) -> list[dict[str, Any]]:
        items = []
        try:
            paths = list(self.root.glob("*.json"))
        except OSError:
            paths = []
        for path in paths:
            if not ID_RE.fullmatch(path.stem) or path.is_symlink():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > MAX_SESSION_BYTES:
                continue
            cached = self._summary.get(str(path))
            if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                items.append(dict(cached[2]))
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(data, dict):
                continue
            summary = self._summary_of(path, data)
            self._cache(str(path), (stat.st_mtime_ns, stat.st_size, dict(summary)))
            items.append(summary)

        def stamp(item: dict[str, Any]) -> float:
            try:
                value = float(item.get("updated") or 0)
            except (TypeError, ValueError, OverflowError):
                return 0.0
            return value if math.isfinite(value) else 0.0

        # Повреждённый updated не должен ронять весь список сессий.
        items.sort(key=stamp, reverse=True)
        return items

    def search(self, query: str, limit: int = 40, scan_limit: int = 200) -> list[dict[str, Any]]:
        """Поиск по названиям и содержимому сообщений сессий.

        Свежие сессии идут первыми (list уже отсортирован); содержимое читаем
        только до первого совпадения и не дальше scan_limit файлов.
        """
        needle = " ".join(str(query or "").split()).lower()
        if not needle:
            return self.list()
        results: list[dict[str, Any]] = []
        for item in self.list()[:scan_limit]:
            session_id = str(item.get("id") or "")
            row = dict(item)
            title = " ".join(str(item.get("title") or "").split()).lower()
            if needle in title:
                results.append(row)
            else:
                snippet = self._match_text(session_id, needle)
                if snippet is None:
                    continue
                if snippet:
                    row["snippet"] = snippet
                results.append(row)
            if len(results) >= limit:
                break
        return results

    def _session_text(self, session_id: str) -> str | None:
        """Текст сообщений сессии в нижнем регистре, с кэшем по mtime: поиск
        не должен перечитывать все файлы сессий на каждый запрос."""
        path = self._path(session_id)
        if path is None or path.is_symlink() or not path.exists():
            return None
        try:
            stat = path.stat()
        except OSError:
            return None
        if stat.st_size > MAX_SESSION_BYTES:
            return None
        key = str(path)
        cached = self._text.get(key)
        if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
            return cached[2]
        session = self.get(session_id)
        if not isinstance(session, dict):
            return None
        texts: list[str] = []
        for msg in session.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            for part in msg.get("parts") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    texts.append(str(part.get("text") or ""))
                elif part.get("type") == "tool_result":
                    texts.append(str(part.get("output") or ""))
        hay = "\n".join(texts).lower()
        if key not in self._text and len(self._text) >= MAX_SUMMARY_CACHE:
            oldest = next(iter(self._text), None)
            if oldest is not None:
                self._text.pop(oldest, None)
        if len(hay) <= MAX_TEXT_CACHE_ENTRY:
            self._text[key] = (stat.st_mtime_ns, stat.st_size, hay)
        return hay

    def _match_text(self, session_id: str, needle: str) -> str | None:
        """Фрагмент вокруг первого совпадения или None, если не найдено."""
        hay = self._session_text(session_id)
        if hay is None:
            return None
        pos = hay.find(needle)
        if pos < 0:
            return None
        start = max(0, pos - 60)
        return " ".join(hay[start:pos + 90].split())

    def create(self, title: str = "") -> dict[str, Any]:
        clean = " ".join(str(title or "").split())[:200]
        session = protocol.new_session(clean or DEFAULT_TITLE, auto_title=not clean)
        self._write(session, create=True)
        return session

    def get(self, session_id: str) -> dict[str, Any] | None:
        path = self._path(session_id)
        if path is None or path.is_symlink() or not path.exists():
            return None
        try:
            if path.stat().st_size > MAX_SESSION_BYTES:
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None

    def save(self, session: dict[str, Any]) -> None:
        session["updated"] = protocol.now()
        if self._write(session, create=False):
            path = self._path(str(session.get("id") or ""))
            if path is not None:
                try:
                    stat = path.stat()
                    self._cache(str(path), (
                        stat.st_mtime_ns, stat.st_size, self._summary_of(path, session)))
                except OSError:
                    pass

    def delete(self, session_id: str) -> bool:
        path = self._path(session_id)
        if path is None:
            return False
        with _lock:
            try:
                path.unlink()
            except OSError:
                return False
        self._summary.pop(str(path), None)
        return True

    def prune_empty(self, keep: int = 1, min_age: float = 900.0,
                    protect: set[str] | None = None) -> int:
        """Гасит пустые сессии (без сообщений), кроме keep самых свежих.

        Каждое открытие интерфейса создавало новую пустую «Новая сессия»:
        на скриншотах владельца их копилось пять подряд.

        B1: сессия нужна не только тому, кто её создал. Две вкладки, двойной
        клик и сообщение сразу после создания — чужая пустая сессия не
        удаляется, пока ей меньше min_age секунд; protect — идентификаторы,
        запрещённые к удалению в любом возрасте (свежесозданная и все, где
        прямо сейчас идёт ход воркера).
        """
        keep_set = {str(x) for x in (protect or set()) if isinstance(x, str)}
        now = time.time()
        empty: list[tuple[float, Path]] = []
        for path in self.root.glob("*.json"):
            if not ID_RE.fullmatch(path.stem) or path.is_symlink():
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size > MAX_SESSION_BYTES:
                continue
            cached = self._summary.get(str(path))
            if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                is_empty = cached[2]["messages"] == 0
            else:
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError, RecursionError):
                    continue
                messages = data.get("messages") if isinstance(data, dict) else None
                is_empty = not messages
            if is_empty:
                if path.stem in keep_set:
                    continue
                if min_age > 0 and now - stat.st_mtime < min_age:
                    continue
                empty.append((stat.st_mtime, path))
        empty.sort(reverse=True)
        removed = 0
        for _, path in (empty[keep:] if keep else empty):
            with _lock:
                try:
                    path.unlink()
                except OSError:
                    continue
            self._summary.pop(str(path), None)
            self._text.pop(str(path), None)
            removed += 1
        return removed

    def title_from(self, session: dict[str, Any], text: str) -> None:
        text = str(text or "")
        # Явно заданное имя (auto_title=False), даже равное DEFAULT_TITLE,
        # не перезаписывается первым сообщением.
        if session.get("auto_title") is not False and text.strip():
            clean = " ".join(text.strip().split())[:60]
            session["title"] = clean
            session["auto_title"] = False
