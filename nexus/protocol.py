"""Протокол сессии в духе opencode: session → message → parts.

Part — атомарная единица содержимого: текст, рассуждение, вызов инструмента,
результат инструмента, шаг плана, запрос подтверждения.
"""

from __future__ import annotations

import base64
import functools
import json
import mimetypes
import time
import uuid
from pathlib import Path
from typing import Any

from .config import SHOTS


def nid(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:20]
    return f"{prefix}{raw}" if prefix else raw


def now() -> float:
    return time.time()


def text_part(text: str, *, synthetic: bool = False) -> dict[str, Any]:
    return {"id": nid("prt_"), "type": "text", "text": text, "synthetic": synthetic, "time": now()}


def reasoning_part(text: str) -> dict[str, Any]:
    return {"id": nid("prt_"), "type": "reasoning", "text": text, "time": now()}


def tool_call_part(call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"id": call_id, "type": "tool_call", "tool": name, "input": args, "time": now()}


def tool_result_part(call_id: str, name: str, output: str, *, ok: bool = True,
                     meta: dict[str, Any] | None = None, code: str = "",
                     vars: dict[str, Any] | None = None) -> dict[str, Any]:
    part = {
        "id": nid("prt_"),
        "type": "tool_result",
        "call_id": call_id,
        "tool": name,
        "output": output,
        "ok": ok,
        "meta": meta or {},
        "time": now(),
    }
    if code:
        part["code"] = code
        part["vars"] = vars or {}
    return part


def approval_part(call_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"id": nid("prt_"), "type": "approval", "call_id": call_id, "tool": name,
            "input": args, "time": now()}


def error_part(text: str, *, code: str = "", vars: dict[str, Any] | None = None) -> dict[str, Any]:
    part = {"id": nid("prt_"), "type": "error", "text": text, "time": now()}
    if code:
        part["code"] = code
        part["vars"] = vars or {}
    return part


def message(role: str, parts: list[dict[str, Any]] | None = None,
            meta: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": nid("msg_"),
        "role": role,
        "parts": parts or [],
        "meta": meta or {},
        "time": now(),
    }


def new_session(title: str = "Новая сессия", *, auto_title: bool = True) -> dict[str, Any]:
    return {
        "id": nid("ses_"),
        "title": title,
        "auto_title": auto_title,
        "created": now(),
        "updated": now(),
        "mode": "plan",
        "provider": "",
        "model": "",
        "personas": [],
        "messages": [],
        "todos": [],
    }


@functools.lru_cache(maxsize=8)
def _image_block_cached(path: str, mtime_ns: int, size: int) -> dict[str, Any] | None:
    try:
        target = Path(path)
        mime = mimetypes.guess_type(target.name)[0] or "image/png"
        data = base64.b64encode(target.read_bytes()).decode("ascii")
    except OSError:
        return None
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}


def image_block(path: str) -> dict[str, Any] | None:
    """Картинка для vision-модели. Больше 8 МБ не тащим в контекст.

    Кодирование кэшируется по (путь, mtime, размер): to_chat вызывается на
    каждом шаге, и без кэша один и тот же скриншот кодировался заново.
    """
    try:
        target = Path(path)
        stat = target.stat()
        if not target.is_file() or stat.st_size > 8 * 1024 * 1024:
            return None
    except (OSError, ValueError):
        return None
    return _image_block_cached(str(target.resolve()), stat.st_mtime_ns, stat.st_size)


MAX_HISTORY_MESSAGES = 120
MAX_HISTORY_CHARS = 80_000
# Русский текст: ~2–3 символа на токен. Берём 3 — завышенный бюджет
# лучше тихой обрезки начала промпта моделью.
CHARS_PER_TOKEN = 3.0


def history_max_chars(num_ctx: int, system_chars: int) -> int:
    """Бюджет символов истории под окно num_ctx.

    Четверть окна резервируется под ответ модели, остаток делится между
    системным промптом и историей. Худший случай — русские токены по ~3 символа.
    """
    try:
        num_ctx = int(num_ctx)
    except (TypeError, ValueError, OverflowError):
        num_ctx = 16384
    num_ctx = max(1024, min(131072, num_ctx))
    reply_tokens = max(1024, num_ctx // 4)
    available = num_ctx - reply_tokens
    budget = int(available * CHARS_PER_TOKEN) - max(0, int(system_chars))
    return max(2000, budget)


def _history_suffix(messages: list[dict[str, Any]], max_messages: int = MAX_HISTORY_MESSAGES,
                    max_chars: int = MAX_HISTORY_CHARS) -> list[dict[str, Any]]:
    """Оставить последние ходы, начиная с границы пользователя.

    Контекст модели не должен расти бесконечно: длинная сессия с десятками
    tool-результатов упирается в лимит провайдера. Режем по сообщению
    пользователя, чтобы не разорвать пару assistant(tool_call)/tool(result).
    """
    if not isinstance(messages, list):
        return []
    if not messages:
        return messages
    sizes = []
    for m in messages:
        try:
            sizes.append(len(json.dumps(m, ensure_ascii=False)))
        except (TypeError, ValueError, RecursionError):
            sizes.append(0)
    suffix = [0] * (len(messages) + 1)
    for i in range(len(messages) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + sizes[i]
    if len(messages) <= max_messages and suffix[0] <= max_chars:
        return messages
    user_indices = [i for i, m in enumerate(messages)
                    if isinstance(m, dict) and m.get("role") == "user"]
    if not user_indices:
        return messages[-max_messages:]
    for start in user_indices:
        count = len(messages) - start
        if count <= max_messages and suffix[start] <= max_chars:
            return messages[start:]
    # Текущий ход сам больше лимита: лучше отправить его, чем пустую историю.
    return messages[user_indices[-1]:]


def to_chat(messages: list[dict[str, Any]], *, max_messages: int = MAX_HISTORY_MESSAGES,
            max_chars: int = MAX_HISTORY_CHARS) -> list[dict[str, Any]]:
    """Свести parts в плоский формат chat-API (OpenAI/Ollama-совместимый)."""
    out: list[dict[str, Any]] = []
    image_paths: list[str] = []
    for msg in _history_suffix(messages, max_messages, max_chars):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        parts = msg.get("parts")
        parts = parts if isinstance(parts, list) else []
        parts = [part for part in parts if isinstance(part, dict)]
        texts = [str(p["text"]) for p in parts if p.get("type") == "text" and p.get("text")]
        calls = [p for p in parts if p.get("type") == "tool_call"]
        results = [p for p in parts if p.get("type") == "tool_result"]

        if role == "user":
            if texts:
                out.append({"role": "user", "content": "\n\n".join(texts)})
            continue

        if role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": "\n\n".join(texts)}
            if calls:
                entry["tool_calls"] = [
                    {
                        "id": str(c.get("id") or nid("call_")),
                        "type": "function",
                        "function": {"name": str(c.get("tool") or "tool"),
                                     "arguments": _json(c.get("input") or {})},
                    }
                    for c in calls
                ]
            if entry["content"] or calls:
                out.append(entry)
            continue

        if role == "tool":
            for res in results:
                out.append({
                    "role": "tool",
                    "tool_call_id": str(res.get("call_id") or ""),
                    "name": str(res.get("tool") or ""),
                    "content": str(res.get("output") or ""),
                })
                meta = res.get("meta")
                image_path = str(meta.get("image") or "") if isinstance(meta, dict) else ""
                if image_path:
                    image_paths.append(image_path)
    # Берём именно последние два снимка: раньше лимит считался с начала
    # истории, и модель видела самые старые экраны вместо текущего.
    recent: list[str] = []
    shots = SHOTS.resolve()
    for path in reversed(image_paths):
        # meta.image приходит из истории сессии. Без проверки каталога
        # подменённая сессия заставила бы отправить провайдеру любой файл.
        try:
            if not Path(path).resolve().is_relative_to(shots):
                continue
        except (OSError, ValueError):
            continue
        if path not in recent:
            recent.append(path)
        if len(recent) == 2:
            break
    for image_path in reversed(recent):
        block = image_block(image_path)
        if block:
            # tool-сообщения не умеют картинки: добавляем отдельное
            # пользовательское сообщение, иначе модель слепая.
            out.append({"role": "user", "content": [
                {"type": "text", "text": "Снимок, который вернул инструмент:"},
                block,
            ]})
    return out


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        # Битая история не должна обрывать весь ход на сериализации аргументов.
        try:
            return json.dumps({"raw": str(value)}, ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            return "{}"
