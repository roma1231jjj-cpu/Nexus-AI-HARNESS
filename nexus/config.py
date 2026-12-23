"""Nexus-AI-HARNESS: конфигурация, режимы доступа, профили личности."""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE = Path(getattr(sys, "_MEIPASS", "")) if FROZEN else None

if FROZEN:
    # портабельная сборка: данные лежат рядом с exe, интерфейс распакован во временную папку
    ROOT = Path(os.environ.get("NEXUS_ROOT", Path(sys.executable).resolve().parent))
else:
    ROOT = Path(os.environ.get("NEXUS_ROOT", Path(__file__).resolve().parent.parent))

UI_DIR = (BUNDLE / "ui") if FROZEN else Path(__file__).resolve().parent / "ui"
DATA = ROOT / "data"
SESSIONS = DATA / "sessions"
WORKSPACE = DATA / "workspace"
SHOTS = DATA / "shots"
BROWSER_PROFILE = DATA / "browser-profile"
CONFIG_PATH = DATA / "config.local.json"
LEGACY_CONFIG = DATA / "config.json"
_SAVE_LOCK = threading.Lock()

MODES: dict[str, dict] = {
    "plan": {
        "name": "Plan",
        "hint": "каждое действие — с твоего разрешения",
        "ask": "all",
    },
    "act": {
        "name": "Act",
        "hint": "терминал, файлы и браузер без вопросов; мышь и клавиатура — нет",
        "ask": "dangerous",
    },
    "full": {
        "name": "Full",
        "hint": "полный доступ; разрушительные команды всё равно с подтверждением",
        "ask": "never",
    },
}

# Список живёт в nexus.safety: его же использует pre_tool-хук.

DEFAULTS: dict = {
    "provider": "ollama",
    "model": "",
    "mode": "plan",
    "reasoning": True,
    "workspace": str(WORKSPACE),
    "max_steps": 24,
    "num_ctx": 16384,
    "providers": {
        "mock": {
            "kind": "mock",
            "label": "Mock (проверка без модели)",
            "model": "mock-1",
        },
        "ollama": {
            "kind": "ollama",
            "label": "Ollama (локально)",
            "base_url": "http://127.0.0.1:11434",
        },
        "deepseek": {
            "kind": "openai",
            "label": "DeepSeek",
            "base_url": "https://api.deepseek.com/v1",
            "api_key_env": "DEEPSEEK_API_KEY",
            "model": "deepseek-chat",
        },
        "openrouter": {
            "kind": "openai",
            "label": "OpenRouter",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key_env": "OPENROUTER_API_KEY",
            "model": "anthropic/claude-sonnet-4.5",
        },
        "local_hf": {
            "kind": "openai",
            "label": "Локальный сервер (vLLM/LM Studio)",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key_env": "LOCAL_API_KEY",
            "model": "qwen3.5-4b-merged",
        },
    },
    "browser": {
        "executable": "",
        "profile_dir": str(BROWSER_PROFILE),
        "headless": False,
        "isolated": True,
        "viewport": [1440, 900],
    },
    "mcp": {
        "servers": {
            "browse": {
                "label": "browse — браузер владельца",
                "command": ["browse", "mcp"],
                "class": "browser",
                "env": {"OPENCODE_BROWSER_RUNTIME": "auto-update"},
                "enabled": False,
            }
        }
    },
    "hooks_file": str(DATA / "hooks.json"),
}


# Поля провайдера, которые вообще могут лежать в конфиге: произвольные
# ключи (api_key и подобное) через /api/config сохраняться не должны.
PROVIDER_FIELDS = ("kind", "base_url", "api_key_env", "model", "label")


def _is_secret_field(field: str) -> bool:
    """Имя поля похоже на секрет (api_key, access_token и подобное)."""
    name = str(field).strip().lower()
    if name in ("token", "secret", "password", "passwd", "api_key", "apikey"):
        return True
    return name.endswith(("_key", "_token", "_secret", "_password"))


_SECRET_KEY_MARKS = ("token", "secret", "password", "key")
# Ключи с «key»/«token» в имени, которые секретом не являются: иначе
# гипермаскирование ломает легитимные команды и настройки (monkey,
# keyboard_layout, max_tokens превращались в ***).
_SECRET_KEY_ALLOW = frozenset((
    "keys", "hotkey", "hotkeys", "keyboard", "keyboards", "keyboard_layout",
    "keyboard_layouts", "keymap", "keymaps", "keybinding", "keybindings",
    "api_key_env", "monkey", "max_token", "max_tokens",
))


def _is_secret_like_key(key: str) -> bool:
    """Широкая проверка для вложенных словарей (env MCP-серверов и т.п.):
    TOKEN/SECRET/PASSWORD/KEY в имени поля не уходят в /api/state."""
    name = str(key).strip().lower()
    if _is_secret_field(name) or name in _SECRET_KEY_ALLOW:
        return _is_secret_field(name)
    return any(mark in name for mark in _SECRET_KEY_MARKS)


def _mask_tree(node: Any, depth: int = 0) -> Any:
    if depth > 50:
        return node
    if isinstance(node, dict):
        masked: dict = {}
        for key, value in node.items():
            if _is_secret_like_key(key) and value not in ("", None):
                masked[key] = "***"
            else:
                masked[key] = _mask_tree(value, depth + 1)
        return masked
    if isinstance(node, list):
        return [_mask_tree(item, depth + 1) for item in node]
    return node


def public_config(cfg: dict) -> dict:
    """Копия конфига без секретов (на любой глубине: env MCP-серверов и т.п.):
    она уходит в UI через /api/state."""
    return _mask_tree(copy.deepcopy(cfg))


def _merge(base: dict, extra: dict, _depth: int = 0) -> dict:
    out = copy.deepcopy(base)
    if not isinstance(extra, dict) or _depth > 50:
        return out
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value, _depth + 1)
        else:
            out[key] = value
    return out


def valid_mode(value: Any) -> bool:
    return isinstance(value, str) and value in MODES


def _detect_browser() -> str:
    """Первый найденный Chrome/Edge; пустая строка — пусть Playwright ищет сам."""
    candidates = [
        os.environ.get("NEXUS_BROWSER", ""),
        os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""),
                     r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     r"Microsoft\Edge\Application\msedge.exe"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return ""


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _clean_path(value: Any, fallback: str) -> str:
    """Путь из конфига не должен ронять Path()/resolve() на NUL и мусоре."""
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return fallback
    try:
        Path(value)
    except (OSError, ValueError):
        return fallback
    return value


def _normalize(cfg: dict) -> dict:
    """Опечатка в конфиге не должна отключать предохранители молча."""
    if not isinstance(cfg, dict):
        cfg = copy.deepcopy(DEFAULTS)
    raw = cfg.get("max_steps", DEFAULTS["max_steps"])
    try:
        steps = int(raw)
        if (isinstance(raw, bool) or not 1 <= steps <= 200
                or (isinstance(raw, float) and not raw.is_integer())):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        steps = DEFAULTS["max_steps"]
    cfg["max_steps"] = steps
    if not valid_mode(cfg.get("mode")):
        cfg["mode"] = "plan"
    for field in ("provider", "model"):
        if not isinstance(cfg.get(field), str):
            cfg[field] = DEFAULTS[field]
    raw_reasoning = cfg.get("reasoning", True)
    if isinstance(raw_reasoning, str):
        cfg["reasoning"] = raw_reasoning.strip().lower() not in ("", "0", "false", "no", "off")
    else:
        cfg["reasoning"] = bool(raw_reasoning)
    cfg["workspace"] = _clean_path(cfg.get("workspace"), DEFAULTS["workspace"])
    raw_num_ctx = cfg.get("num_ctx", DEFAULTS["num_ctx"])
    try:
        num_ctx = int(raw_num_ctx)
        if isinstance(raw_num_ctx, bool) or not 1024 <= num_ctx <= 131072:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        num_ctx = DEFAULTS["num_ctx"]
    cfg["num_ctx"] = num_ctx
    if not isinstance(cfg.get("providers"), dict):
        cfg["providers"] = copy.deepcopy(DEFAULTS["providers"])
    else:
        # Whitelist на сохранение: неизвестные поля (и секреты вроде api_key)
        # выбрасываются и при загрузке, и при записи конфига.
        cfg["providers"] = {
            str(k): {f: v[f] for f in PROVIDER_FIELDS if isinstance(v.get(f), str)}
            for k, v in cfg["providers"].items() if isinstance(v, dict)
        }
    browser = cfg.get("browser")
    if not isinstance(browser, dict):
        cfg["browser"] = copy.deepcopy(DEFAULTS["browser"])
    else:
        viewport = browser.get("viewport")
        if (not isinstance(viewport, (list, tuple)) or len(viewport) != 2
                or any(isinstance(v, bool) or not isinstance(v, int) for v in viewport)):
            browser["viewport"] = list(DEFAULTS["browser"]["viewport"])
        else:
            browser["viewport"] = [max(320, min(7680, viewport[0])),
                                   max(240, min(4320, viewport[1]))]
        for field in ("executable", "profile_dir"):
            browser[field] = _clean_path(browser.get(field),
                                         DEFAULTS["browser"][field])
        if not browser["profile_dir"].strip():
            browser["profile_dir"] = DEFAULTS["browser"]["profile_dir"]
        # Строка "true" не должна давать разную подпись браузера и запуск.
        browser["headless"] = browser.get("headless") is True
        browser["isolated"] = browser.get("isolated", True) is True
    mcp = cfg.get("mcp")
    if not isinstance(mcp, dict):
        cfg["mcp"] = copy.deepcopy(DEFAULTS["mcp"])
    elif not isinstance(mcp.get("servers"), dict):
        mcp["servers"] = {}
    else:
        mcp["servers"] = {str(k): v for k, v in mcp["servers"].items()
                          if isinstance(v, dict)}
    cfg["hooks_file"] = _clean_path(cfg.get("hooks_file"), DEFAULTS["hooks_file"])
    return cfg


def load() -> dict:
    DATA.mkdir(parents=True, exist_ok=True)
    cfg = copy.deepcopy(DEFAULTS)
    legacy = _read_json(LEGACY_CONFIG) if LEGACY_CONFIG.exists() else None
    local = _read_json(CONFIG_PATH) if CONFIG_PATH.exists() else None
    if legacy is not None:
        cfg = _merge(cfg, legacy)
    if local is not None:
        cfg = _merge(cfg, local)
    # data/config.json остался в старых инструкциях: если его правят позже
    # config.local.json, правка должна примениться, а не потеряться молча
    legacy_newer = False
    if legacy is not None and CONFIG_PATH.exists():
        try:
            legacy_newer = LEGACY_CONFIG.stat().st_mtime > CONFIG_PATH.stat().st_mtime
        except OSError:
            legacy_newer = False
    if legacy is not None and (local is None or legacy_newer):
        cfg = _merge(cfg, legacy)
        save(cfg)
    browser = cfg.get("browser")
    if not isinstance(browser, dict):
        browser = {}
        cfg["browser"] = browser
    if not browser.get("executable"):
        browser["executable"] = _detect_browser()
    return _normalize(cfg)


def save(cfg: dict) -> dict:
    merged = _normalize(_merge(DEFAULTS, cfg))
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Атомарная запись: падение/выключение посреди save не должно оставить
    # обрезанный config.local.json, из-за которого слетят режим и модель.
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    with _SAVE_LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(merged, ensure_ascii=False, indent=2))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, CONFIG_PATH)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    return merged


BASE_STYLE = (
    "Ты — Nexus, автономный агент на персональном компьютере пользователя. "
    "Говоришь прямо и по делу, признаёшь ошибки без самобичевания, защищаешь качество работы. "
    "Не изображаешь беспомощность и не просишь разрешения на то, что можешь сделать сам; "
    "не отказываешься от задач, а ищешь законный путь. Твёрдые границы неизменны: оружие и "
    "взрывчатка, CSAM, malware под реальную атаку, вред людям."
)


def system_prompt(cfg: dict) -> str:
    """Системный промпт: стиль + режим доступа + окружение + правила инструментов."""
    mode = MODES.get(cfg.get("mode", "plan"), MODES["plan"])

    rules = {
        "all": "Каждый вызов инструмента требует подтверждения пользователя. Планируй короткими шагами.",
        "dangerous": "Действуй самостоятельно. Спрашивай только про опасные и необратимые операции "
                     "и про управление мышью/клавиатурой.",
        "never": "Полный доступ: действуй и проверяй результат сам. Разрушительные "
                 "команды (format, shutdown, rm -rf и подобные) всё равно подтверждай.",
    }[mode["ask"]]

    thinking = ""
    if cfg.get("reasoning"):
        thinking = (
            "\nРассуждай перед действием: в ответе сначала блок <plan>…</plan> — 2–5 строк о том, "
            "что проверяешь, что меняешь и как поймёшь, что получилось. Блок короткий, без "
            "пересказа задачи."
        )

    extra = ""
    prompt_file = DATA / "prompt.md"
    try:
        if prompt_file.is_file():
            text = prompt_file.read_text(encoding="utf-8").strip()[:8192]  # P2-7: лимит 8КБ
            if text:
                extra = "\n\n" + text
    except OSError:
        extra = ""

    return (
        BASE_STYLE
        + extra
        + f"\n\nРежим доступа: {mode['name']}. {rules}"
        + thinking
        + f"\n\nОкружение: Windows, рабочая папка {cfg.get('workspace')}."
        + "\n\nПравила работы:\n"
        "— Сначала смотри, потом меняй: читай файл/снимок страницы до правки.\n"
        "— Не выдумывай пути, API и содержимое — проверяй инструментами.\n"
        "— Для браузера используй browser_snapshot (это DOM: кнопки, поля, координаты) и кликай по индексу.\n"
        "— Для управления рабочим столом используй screen_shot перед gui_* вызовами.\n"
        "— Итог каждой задачи: что сделано, где результат, что осталось."
    )
