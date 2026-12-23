"""Провайдеры моделей: Ollama, любой OpenAI-совместимый шлюз, mock для офлайна.

Единый интерфейс: stream(...) выдаёт события:
    {"type": "text", "text": "..."}                  — кусок ответа
    {"type": "tool_call", "call": {id, name, args}}  — модель просит инструмент
    {"type": "done"}                                  — конец
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Iterator


class ProviderError(RuntimeError):
    pass


MAX_TOOL_ARGS = 1_000_000
MAX_TOOL_CALLS = 64
MAX_SSE_LINE = 2 * 1024 * 1024


def _response_lines(resp, limit: int = MAX_SSE_LINE):
    """Строки ответа с потолком: провайдер не должен прислать гигантский JSON."""
    while True:
        raw = resp.readline(limit + 1)
        if not raw:
            return
        if len(raw) > limit:
            raise ProviderError("провайдер: слишком длинная строка ответа")
        yield raw


def _post_stream(url: str, payload: dict[str, Any], headers: dict[str, str],
                 timeout: int = 300):
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProviderError(f"не удалось собрать запрос провайдера: {exc}") from exc
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read(800).decode("utf-8", "replace")
        raise ProviderError(f"{exc.code} {exc.reason}: {body}") from exc
    except urllib.error.URLError as exc:
        raise ProviderError(f"нет связи с {url}: {exc.reason}") from exc


# ------------------------------------------------------------------ список моделей
def list_models(cfg: dict[str, Any], provider_id: str | None = None) -> list[str]:
    providers = cfg.get("providers", {})
    if not isinstance(providers, dict):
        return []
    names: list[str] = []
    for pid, conf in providers.items():
        if provider_id and pid != provider_id:
            continue
        try:
            if conf.get("kind") == "ollama":
                names += _ollama_models(conf)
            elif conf.get("kind") == "openai":
                names += _openai_models(conf)
        except Exception:
            continue
    return sorted(set(names))


def _ollama_models(conf: dict[str, Any]) -> list[str]:
    url = conf.get("base_url", "http://127.0.0.1:11434").rstrip("/") + "/api/tags"
    with urllib.request.urlopen(url, timeout=4) as resp:
        data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    models = data.get("models") if isinstance(data, dict) else None
    return [str(m["name"]) for m in (models or [])
            if isinstance(m, dict) and m.get("name")]


def _openai_models(conf: dict[str, Any]) -> list[str]:
    key = os.environ.get(conf.get("api_key_env", ""), "")
    if conf.get("api_key_env") and not key:
        return []
    url = conf.get("base_url", "").rstrip("/") + "/models"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {key}")
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    rows = data.get("data") if isinstance(data, dict) else None
    return [str(m["id"]) for m in (rows or [])
            if isinstance(m, dict) and m.get("id")]


# ------------------------------------------------------------------ стриминг
def stream(cfg: dict[str, Any], messages: list[dict[str, Any]],
           tools: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    if not isinstance(cfg, dict):
        raise ProviderError("конфиг провайдера должен быть объектом")
    pid = cfg.get("provider") or "ollama"
    if not isinstance(pid, str):
        raise ProviderError("id провайдера должен быть строкой")
    providers = cfg.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    if pid not in providers:
        raise ProviderError(f"провайдер не найден: {pid}")
    conf = providers.get(pid)
    if not isinstance(conf, dict):
        raise ProviderError(f"провайдер {pid}: конфиг должен быть объектом")
    kind = conf.get("kind", "ollama")
    for key in ("kind", "base_url", "api_key_env", "model"):
        if key in conf and not isinstance(conf[key], str):
            raise ProviderError(f"провайдер {pid}: поле {key} должно быть строкой")
    if "model" in cfg and not isinstance(cfg["model"], str):
        raise ProviderError("модель должна быть строкой")
    model = cfg.get("model") or conf.get("model") or ""

    if not model:
        raise ProviderError("модель не выбрана")
    try:
        num_ctx = int(cfg.get("num_ctx") or 16384)
    except (TypeError, ValueError, OverflowError):
        num_ctx = 16384
    num_ctx = max(1024, min(131072, num_ctx))
    if kind == "ollama":
        yield from _stream_ollama(conf, model, messages, tools, num_ctx)
    elif kind == "openai":
        yield from _stream_openai(conf, model, messages, tools)
    elif kind == "mock":
        yield from _stream_mock(messages)
    else:
        raise ProviderError(f"неизвестный тип провайдера: {kind}")


def _stream_ollama(conf: dict[str, Any], model: str, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]], num_ctx: int = 16384) -> Iterator[dict[str, Any]]:
    url = conf.get("base_url", "http://127.0.0.1:11434").rstrip("/") + "/api/chat"
    # Не выбрасываем tool_calls/role=tool: иначе модель не видит результаты
    # инструментов и многошаговый цикл превращается в галлюцинации.
    ollama_messages: list[dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content") or ""
        images: list[str] = []
        if isinstance(content, list):
            texts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text":
                    texts.append(str(block.get("text") or ""))
                elif block.get("type") == "image_url":
                    image = block.get("image_url")
                    if isinstance(image, dict):
                        image_url = str(image.get("url") or "")
                        if image_url.startswith("data:") and "," in image_url:
                            images.append(image_url.split(",", 1)[1])
            content = chr(10).join(texts)
        entry: dict[str, Any] = {"role": m.get("role", "user"), "content": content}
        if images:
            entry["images"] = images
        calls = m.get("tool_calls")
        if isinstance(calls, list) and calls:
            converted = []
            for call in calls:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function")
                if not isinstance(fn, dict):
                    continue
                fn = dict(fn)
                args = fn.get("arguments")
                if isinstance(args, str):
                    try:
                        fn["arguments"] = json.loads(args)
                    except (json.JSONDecodeError, RecursionError):
                        fn["arguments"] = {"raw": args}
                item = {"function": fn}
                if call.get("id"):
                    item["id"] = call["id"]
                converted.append(item)
            entry["tool_calls"] = converted
        if m.get("name"):
            entry["tool_name"] = m["name"]
        if m.get("tool_call_id"):
            # Ollama принимает tool_name; tool_call_id сохраняем для шлюзов,
            # которые без него не сопоставляют ответ с вызовом.
            entry["tool_call_id"] = m["tool_call_id"]
        ollama_messages.append(entry)
    payload = {
        "model": model,
        "messages": ollama_messages,
        "stream": True,
        "think": False,
        "options": {"temperature": 0.4, "num_ctx": num_ctx},
    }
    if tools:
        payload["tools"] = tools
    calls: list[dict[str, Any]] = []
    # Таймаут сокета ограничивает и ожидание первого токена: 600 с
    # позволяли зависшему провайдеру держать оборот почти вечность.
    with _post_stream(url, payload, {}, timeout=180) as resp:
        for raw in _response_lines(resp):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except (json.JSONDecodeError, RecursionError):
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                raise ProviderError(f"Ollama: {chunk['error']}")
            msg = chunk.get("message")
            if not isinstance(msg, dict):
                msg = {}
            content = msg.get("content")
            if isinstance(content, str) and content:
                yield {"type": "text", "text": content}
            for call in msg.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                if not isinstance(fn, dict):
                    continue
                name = fn.get("name")
                if not isinstance(name, str) or not name:
                    continue
                args = fn.get("arguments")
                if isinstance(args, str) and len(args) > MAX_TOOL_ARGS:
                    raise ProviderError("Ollama: слишком большие аргументы вызова инструмента")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except (json.JSONDecodeError, RecursionError):
                        args = {"raw": args}
                if len(calls) >= MAX_TOOL_CALLS:
                    raise ProviderError("Ollama: слишком много вызовов инструментов")
                item = {
                    "id": str(call.get("id") or f"call_{time.time_ns()}_{len(calls)}"),
                    "name": name,
                    "args": args if isinstance(args, dict) else {"raw": args},
                }
                calls.append(item)
                yield {"type": "tool_call", "call": item}
            if chunk.get("done"):
                break
    yield {"type": "done"}


_THINK_OPEN = "<think"
_THINK_CLOSE = "</think"


def _strip_reasoning(pending: str, in_think: bool, chunk: str) -> tuple[str, str, bool]:
    # Состояние живёт в вызове стрима, а не в модуле: две параллельные сессии
    # больше не перетирают буфер друг друга.
    pending += chunk
    out = []
    while pending:
        if in_think:
            end = pending.find(_THINK_CLOSE)
            if end < 0:
                return "".join(out), pending[-len(_THINK_CLOSE):], True
            after = pending.find(">", end + len(_THINK_CLOSE))
            if after < 0:
                return "".join(out), pending[end:], True
            pending = pending[after + 1:]
            in_think = False
            continue
        start = pending.find(_THINK_OPEN)
        if start < 0:
            keep = 0
            for size in range(min(len(_THINK_OPEN) - 1, len(pending)), 0, -1):
                if _THINK_OPEN.startswith(pending[-size:]):
                    keep = size
                    break
            cut = len(pending) - keep
            out.append(pending[:cut])
            pending = pending[cut:]
            break
        out.append(pending[:start])
        after = pending.find(">", start + len(_THINK_OPEN))
        if after < 0:
            pending = pending[start:]
            return "".join(out), pending, False
        pending = pending[after + 1:]
        in_think = True
    return "".join(out), pending, in_think


def _stream_openai(conf: dict[str, Any], model: str, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    key = os.environ.get(conf.get("api_key_env", ""), "")
    if conf.get("api_key_env") and not key:
        raise ProviderError(f"не задан {conf['api_key_env']}")
    url = conf.get("base_url", "").rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
    max_tokens = conf.get("max_tokens")
    if isinstance(max_tokens, int) and max_tokens > 0:
        payload["max_tokens"] = max_tokens
    template = conf.get("chat_template_kwargs")
    if isinstance(template, dict) and template:
        payload["chat_template_kwargs"] = template
    pending = ""
    in_think = False
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    partial: dict[int, dict[str, Any]] = {}
    with _post_stream(url, payload, {"Authorization": f"Bearer {key}"},
                      timeout=180) as resp:
        for raw in _response_lines(resp):
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except (json.JSONDecodeError, RecursionError):
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                err = chunk["error"]
                message = err.get("message") if isinstance(err, dict) else err
                raise ProviderError(f"провайдер: {message or err}")
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                content = delta.get("content")
                if isinstance(content, str) and content:
                    text, pending, in_think = _strip_reasoning(pending, in_think, content)
                    if text:
                        yield {"type": "text", "text": text}
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index", 0)
                    if not isinstance(idx, (int, str)):
                        idx = 0
                    if idx not in partial:
                        if len(partial) >= MAX_TOOL_CALLS:
                            continue  # llama.cpp дублирует вызовы — игнорируем лишние
                        partial[idx] = {"id": "", "name": "", "args": ""}
                    slot = partial[idx]
                    if tc.get("id"):
                        slot["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if not isinstance(fn, dict):
                        continue
                    if isinstance(fn.get("name"), str) and fn["name"]:
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        if isinstance(fn["arguments"], str):
                            piece = fn["arguments"]
                        else:
                            try:
                                piece = json.dumps(fn["arguments"], ensure_ascii=False)
                            except (TypeError, ValueError, RecursionError):
                                continue
                        if len(slot["args"]) + len(piece) > MAX_TOOL_ARGS:
                            raise ProviderError(
                                "провайдер: слишком большие аргументы вызова инструмента")
                        total_args = sum(len(s["args"]) for s in partial.values())
                        if total_args + len(piece) > 2 * MAX_TOOL_ARGS:
                            raise ProviderError(
                                "провайдер: слишком большой объём аргументов инструментов")
                        slot["args"] += piece
    # Финальный flush хвоста: если поток оборвался на префиксе <think, <t, «...<th» —
    # символы не теряются молча (аудит 1.2.5 P1-5).
    if pending and not in_think:
        yield {"type": "text", "text": pending}
    # llama.cpp дублирует tool_calls — дедупликация: по id (уникальный ключ),
    # для вызовов без id — по (name, args) (аудит 1.2.5 P1-6).
    seen_ids: set[str] = set()
    seen_calls: set[tuple[str, str]] = set()
    for pos, slot in enumerate(partial.values()):
        if not slot["name"]:
            continue
        if slot["id"]:
            if slot["id"] in seen_ids:
                continue
            seen_ids.add(slot["id"])
        else:
            dedup_key = (slot["name"], slot["args"])
            if dedup_key in seen_calls:
                continue
            seen_calls.add(dedup_key)
        try:
            args = json.loads(slot["args"] or "{}")
        except (json.JSONDecodeError, RecursionError):
            args = {"raw": slot["args"]}
        yield {"type": "tool_call",
               "call": {"id": slot["id"] or f"call_{time.time_ns()}_{pos}",
                        "name": slot["name"], "args": args}}
    yield {"type": "done"}


def _stream_mock(messages: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Офлайн-заглушка: проверка UI и цикла без модели и без ключей."""
    last = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            last = msg.get("content", "")
            if not isinstance(last, str):
                last = " ".join(str(part.get("text") or "") for part in last
                                if isinstance(part, dict)) if isinstance(last, list) else str(last)
            break
    already = any(m.get("role") == "tool" for m in messages)

    # Самопроверка контура: просим инструмент, чтобы проверить разрешения и карточки
    if "тест-инструмент" in last.lower() and not already:
        yield {"type": "tool_call",
               "call": {"id": f"call_mock_{int(time.time() * 1000)}",
                        "name": "fs_list", "args": {"path": "."}}}
        yield {"type": "done"}
        return
    answer = (
        "Провайдер mock активен — это проверка контура, а не модели.\n\n"
        f"Запрос: {last[:200]}\n\n"
        "Цикл сессии, стриминг и карточки инструментов работают. "
        "Выбери Ollama-модель или OpenAI-совместимый провайдер в шапке, чтобы получить настоящий ответ."
    )
    for word in answer.split(" "):
        yield {"type": "text", "text": word + " "}
        time.sleep(0.01)
    yield {"type": "done"}
