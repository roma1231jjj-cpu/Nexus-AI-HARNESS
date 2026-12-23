"""HTTP-демон Nexus: UI + JSON API + SSE-поток событий сессии."""

from __future__ import annotations

import html
import atexit
import hmac
import json
import mimetypes
import os
import queue
import signal
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import config, training, tools, update
from .agent import Runner, SessionBus
from .browser import BrowserHub
from .hooks import Hooks
from .mcp import McpHub
from .store import ID_RE, Store
from .version import VERSION

UI_DIR = config.UI_DIR
MAX_BODY = 24 * 1024 * 1024
MAX_MESSAGE_CHARS = 200_000
SEARCH_QUERY_LIMIT = 200
# prune_empty на каждый POST — glob+stat под локом: гасим пустые не чаще раза
# в 5 минут (после создания сессии; на старте демона чистим всегда).
PRUNE_INTERVAL = 300.0


def _token() -> str:
    """Токен демона: файл в data/, создаётся один раз."""
    path = config.DATA / "token"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    except OSError:
        pass
    value = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # O_EXCL + 0600: файл не появляется на мгновение доступным всем.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        except OSError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


TOKEN = _token()
COOKIE = "nx_token"


def _login_cookie(max_age: int = 60 * 60 * 24 * 365) -> str:
    lifetime = f"; Max-Age={max_age}" if max_age > 0 else "; Max-Age=0"
    return f"{COOKIE}={TOKEN}; Path=/; HttpOnly; SameSite=Strict{lifetime}"


def _token_equal(supplied: str) -> bool:
    """Сравнение токена в байтах.

    hmac.compare_digest() на не-ASCII строках кидает TypeError: «неверный»,
    «日本語» в заголовке/cookie/теле login давали 500 вместо 401. Заголовки
    http.server декодирует как latin-1 — сначала возвращаем исходные байты,
    настоящий юникод из JSON-тела кодируем в UTF-8.
    """
    if not supplied:
        return False
    try:
        data = supplied.encode("latin-1")
    except UnicodeEncodeError:
        data = supplied.encode("utf-8", "replace")
    return hmac.compare_digest(data, TOKEN.encode("utf-8"))


def _config_stamp() -> tuple[tuple[str, int, int], ...]:
    stamp = []
    for path in (config.CONFIG_PATH, config.LEGACY_CONFIG):
        try:
            stat = path.stat()
            stamp.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            continue
    return tuple(stamp)


class App:
    def __init__(self) -> None:
        self.cfg = config.load()
        self._cfg_stamp = _config_stamp()
        self.store = Store()
        self.bus = SessionBus()
        self.hub = BrowserHub(self.cfg.get("browser", {}))
        self.hooks = Hooks(Path(self.cfg.get("hooks_file") or (config.DATA / "hooks.json")),
                           Path(self.cfg.get("workspace") or config.WORKSPACE))
        self.mcp = McpHub(self.cfg.get("mcp", {}), config.DATA / "logs")
        # MCP-серверы (особенно недоступные — 30 с таймаут) не должны держать
        # старт демона: подключаем в фоне, статус обновляется по мере готовности,
        # порт слушается сразу.
        self._mcp_lock = threading.Lock()
        self._mcp_closed = threading.Event()
        self.mcp_status: list[dict[str, Any]] = [
            {"name": name, "ok": False, "connecting": True}
            for name, spec in self.mcp.specs.items()
            if isinstance(spec, dict) and spec.get("enabled") is not False
        ]
        self.runner = Runner(self.store, self.bus, self.hub, self.hooks)
        self._lock = threading.Lock()
        self._last_prune = 0.0
        # Пять «Новая сессия» подряд не копятся: чистим пустые на старте.
        try:
            self.store.prune_empty(keep=1)
        except Exception:  # noqa: BLE001
            pass
        threading.Thread(target=self._mcp_worker, daemon=True, name="nexus-mcp").start()
        self.update_state: dict[str, Any] = {"ok": False, "code": "ev.updatePending", "vars": {},
                                             "reason": "проверка ещё не шла"}
        threading.Thread(target=self._update_worker, daemon=True, name="nexus-update").start()

    def _mcp_worker(self) -> None:
        def progress(row: dict[str, Any]) -> None:
            with self._mcp_lock:
                self.mcp_status = [row if item.get("name") == row.get("name") else item
                                   for item in self.mcp_status]

        try:
            status = self.mcp.connect(progress=progress)
        except Exception as exc:  # noqa: BLE001
            status = [{"name": "*", "ok": False, "error": f"{type(exc).__name__}: {exc}"}]
        with self._mcp_lock:
            self.mcp_status = status
        if self._mcp_closed.is_set():
            return
        try:
            self.mcp.register(tools)
        except Exception:  # noqa: BLE001
            pass

    def close_mcp(self) -> None:
        self._mcp_closed.set()
        try:
            self.mcp.close()
        except Exception:  # noqa: BLE001
            pass

    def _update_worker(self) -> None:
        try:
            self.update_state = update.check()
        except Exception as exc:  # noqa: BLE001
            self.update_state = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}

    def prune_sessions(self, protect: set[str] | None = None) -> None:
        now = time.monotonic()
        if now - self._last_prune < PRUNE_INTERVAL:
            return
        self._last_prune = now
        try:
            self.store.prune_empty(keep=1, protect=protect)
        except Exception:  # noqa: BLE001
            pass

    def refresh(self, patch: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            if patch:
                self.cfg = config.save({**self.cfg, **patch})
            else:
                self.cfg = config.load()
            self._cfg_stamp = _config_stamp()
            self.hub.cfg = self.cfg.get("browser", {})
            hooks_path = Path(self.cfg.get("hooks_file") or (config.DATA / "hooks.json"))
            workspace = Path(self.cfg.get("workspace") or config.WORKSPACE)
            if (hooks_path.resolve() != self.hooks.path
                    or workspace.resolve() != self.hooks.workspace):
                # Смена файла хуков/рабочей папки применяется без рестарта.
                self.hooks = Hooks(hooks_path, workspace)
                self.runner.hooks = self.hooks
            return self.cfg

    _models_cache: dict[str, Any] = {"when": 0.0, "stamp": None, "list": []}

    def _models_cached(self) -> list[str]:
        stamp = _config_stamp()
        now = time.monotonic()
        if (now - self._models_cache["when"] < 15.0
                and self._models_cache["stamp"] == stamp):
            return self._models_cache["list"]
        try:
            models = provider_models(self.cfg)
        except Exception:
            models = self._models_cache["list"] if self._models_cache["stamp"] == stamp else []
        self._models_cache.update({"when": now, "stamp": stamp, "list": models})
        return models

    def state(self) -> dict[str, Any]:
        # Правка data/config.json руками применяется без перезапуска демона.
        if _config_stamp() != self._cfg_stamp:
            self.refresh()
        models: list[str] = []
        try:
            # B2/B3: /api/state дергают часто; опрос провайдеров по сети — не чаще раза в 15 с.
            models = self._models_cached()
        except Exception:
            models = []
        provider_id = self.cfg.get("provider") or ""
        provider_conf = (self.cfg.get("providers") or {}).get(provider_id) or {}
        effective_model = str(self.cfg.get("model") or provider_conf.get("model") or "")
        return {
            # В UI конфиг уходит без секретов: api_key и подобное маскируется.
            "config": config.public_config(self.cfg),
            # UI проверяет именно это поле: у провайдера может быть модель
            # по умолчанию, пока cfg.model пуст.
            "model": effective_model,
            "modes": [{"id": k, **v} for k, v in config.MODES.items()],
            "sessions": self.store.list(),
            "models": models,
            "version": VERSION,
            "workspace": self.cfg.get("workspace"),
            # training сюда сознательно не входит: 69% ответа /api/state при
            # том, что UI берёт его только из /api/training.
            "mcp": {**self.mcp.summary(), "status": self.mcp_status},
            "hooks": self.hooks.summary(),
            "hooks_error": getattr(self.hooks, "load_error", ""),
            "tools": [{"name": name, "class": tool.get("class")} for name, tool in tools.TOOLS.items()],
            "update": self.update_state,
        }


def provider_models(cfg: dict[str, Any]) -> list[str]:
    from .providers import list_models

    return list_models(cfg)


def provider_delete(cfg: dict[str, Any], provider_id: str) -> tuple[str, str, int, Any]:
    """Удаление провайдера из конфига. Возвращает (ошибка, данные/код, http-статус, словарь)."""
    providers = cfg.get("providers") or {}
    if provider_id not in providers:
        return "нет такого провайдера", "ev.noProvider", 404, None
    if provider_id == cfg.get("provider"):
        return "провайдер активен — сначала выбери другой", "ev.providerActive", 409, None
    rest = {k: v for k, v in providers.items() if k != provider_id}
    return "", "", 0, rest


APP = App()


class _BadBody(Exception):
    pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"Nexus/{VERSION}"

    def log_message(self, *args: Any) -> None:  # тихий лог
        pass

    def setup(self) -> None:
        super().setup()
        # Slowloris: без таймаута поток навсегда застревает в readline/чтении тела.
        try:
            self.connection.settimeout(30)
        except OSError:
            pass

    # ---------------------------------------------------------------- helpers
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8",
              extra: dict[str, str] | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            # Отказы (401/403/415) рвут keep-alive явно: клиент не должен
            # переиспользовать соединение после неудачного запроса.
            self.send_header("Connection", "close")
        if not extra or "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        # интерфейс и API нельзя встраивать в чужой iframe: иначе страница
        # может подсунуть нашу вкладку и работать с ней кликами
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Клиент ушёл: не пытаемся отправить поверх него ещё один ответ.
            self.close_connection = True

    # ---------------------------------------------------------------- доступ
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            name, _, rest = host.partition("]")
            name += "]"
            port = rest.lstrip(":")
        else:
            name, _, port = host.partition(":")
        if name not in ("127.0.0.1", "localhost", "[::1]"):
            return False
        return port in ("", str(self.server.server_address[1]))

    def _origin_ok(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip().lower()
        if not origin:
            # Запрос без Origin — это curl/CLI или SSE/EventSource, а не CSRF:
            # чужая страница не может поставить ни наш Cookie (SameSite=Strict),
            # ни заголовок X-Nexus-Token. Разрешаем, но только с валидным токеном.
            return True
        port = self.server.server_address[1]
        return origin in (f"http://127.0.0.1:{port}", f"http://localhost:{port}",
                          f"http://[::1]:{port}")

    def _authorized(self) -> bool:
        # Заголовок — для curl/CLI, cookie — для браузера (страница, SSE).
        if _token_equal(self.headers.get("X-Nexus-Token") or ""):
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and _token_equal(value):
                return True
        return False

    def _deny(self) -> None:
        # Недочитанное тело в keep-alive стало бы «следующим запросом».
        self.close_connection = True
        if self.path.startswith("/api/"):
            self._json({"error": "unauthorized", "code": "ev.unauthorized"}, 401)
        else:
            self._send(403, b"forbidden", "text/plain; charset=utf-8")

    def _json(self, data: Any, code: int = 200, extra: dict[str, str] | None = None) -> None:
        try:
            body = json.dumps(data, ensure_ascii=False).encode()
        except (TypeError, ValueError, RecursionError):
            body = b'{"error":"unserializable response","code":"ev.internal"}'
            code = 500
        self._send(code, body, extra=extra)

    def _body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            # BaseHTTPRequestHandler не разбирает chunked: иначе остаток тела
            # станет следующим запросом в keep-alive.
            self.close_connection = True
            raise _BadBody("Transfer-Encoding не поддерживается")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) > 1 and len({item.strip() for item in lengths}) != 1:
            self.close_connection = True
            raise _BadBody("противоречивый Content-Length")
        raw_length = (lengths[0] if lengths else "0").strip()
        if not raw_length.isdigit():
            raise _BadBody("некорректный Content-Length")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise _BadBody("некорректный Content-Length") from exc
        if length < 0:
            raise _BadBody("некорректный Content-Length")
        if length == 0:
            return {}
        if length > MAX_BODY:
            # Остаток тела нельзя оставлять в keep-alive сокете: он станет
            # «следующим запросом». Закрываем соединение, не вычитывая гигабайты.
            self.close_connection = True
            raise _BadBody("тело запроса слишком большое")
        try:
            raw = self.rfile.read(length)
        except OSError as exc:
            self.close_connection = True
            raise _BadBody("тело запроса не дочитано") from exc
        if len(raw) != length:
            self.close_connection = True
            raise _BadBody("тело запроса не дочитано")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
            raise _BadBody("некорректный JSON") from exc
        if not isinstance(data, dict):
            raise _BadBody("ожидался JSON-объект")
        return data

    def _login(self) -> None:
        if not self._host_ok() or not self._origin_ok():
            self.close_connection = True
            return self._send(403, b"forbidden", "text/plain; charset=utf-8")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.close_connection = True
            return self._send(415, b"json required", "text/plain; charset=utf-8")
        try:
            body = self._body()
        except _BadBody as exc:
            self.close_connection = True
            return self._json({"error": str(exc), "code": "ev.badBody", "vars": {}}, 400)
        supplied = str(body.get("token") or "")
        if not _token_equal(supplied):
            self.close_connection = True
            return self._json({"error": "неверный токен", "code": "ev.unauthorized",
                               "vars": {}}, 401)
        # Cookie ставит только сам демон после проверки токена: GET / токен
        # раздаёт только тем, кто им уже владеет.
        return self._json({"ok": True}, 200, {"Set-Cookie": _login_cookie()})

    def _static(self, rel: str, token: bool = False) -> None:
        base = Path(UI_DIR).resolve()
        path = (base / rel.lstrip("/")).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix in (".js", ".css", ".html"):
            ctype += "; charset=utf-8"
        try:
            body = path.read_bytes()
        except OSError:
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        # JS/CSS без кэша: после обновления харнесса браузер не должен
        # смешивать новый HTML со старым app.js.
        extra = {"Cache-Control": "no-cache"}
        if token and path.suffix == ".html":
            # Токен уходит только в разметку страницы, которую мы отдали сами.
            # Cookie не нужна: она превращала любой GET / в выдачу доступа.
            meta = f'<meta name="nexus-token" content="{html.escape(TOKEN)}">'
            body = body.replace(b"</head>", (meta + "\n</head>").encode(), 1)
            extra = {"Cache-Control": "no-store"}
        self._send(200, body, ctype, extra)

    # ---------------------------------------------------------------- GET
    def do_GET(self) -> None:
        # Тело GET/DELETE не читается: оставлять его в keep-alive нельзя.
        if (self.headers.get("Transfer-Encoding")
                or self.headers.get("Content-Length") not in (None, "", "0")):
            self.close_connection = True
        try:
            self._get()
        except Exception as exc:  # noqa: BLE001
            self.close_connection = True
            try:
                self._json({"error": f"внутренняя ошибка: {type(exc).__name__}",
                            "code": "ev.internal", "vars": {}}, 500)
            except Exception:  # noqa: BLE001
                pass

    def _get(self) -> None:
        path = self.path.split("?")[0]
        parts = [p for p in path.split("/") if p]

        if not self._host_ok():
            return self._deny()
        if path == "/api/health":
            # Версия без авторизации — бесплатная разведка (какая сборка и
            # уязвимы ли её известные баги); отдаём её только своим.
            if self._authorized():
                return self._json({"ok": True, "version": VERSION})
            return self._json({"ok": True})
        if path.startswith("/api/") and not self._authorized():
            return self._deny()

        if path in ("/", "/index.html"):
            if not self._origin_ok():
                return self._deny()
            # Токен в разметке — только при валидном доступе (cookie или заголовок).
            # Аноним получает ту же страницу без meta-токена: UI покажет вход.
            if self._authorized():
                return self._static("index.html", token=True)
            return self._static("index.html")
        if path in ("/app.js", "/display.js", "/i18n.js", "/style.css", "/tokens.css", "/components.css", "/favicon.svg"):
            return self._static(path)
        if path == "/api/state":
            return self._json(APP.state())
        if path == "/api/backup":
            return self._json(update.backup_list())
        if path == "/api/training":
            return self._json(training.stats())
        if path == "/api/training/status":
            return self._json(training.status())
        if path == "/api/models":
            try:
                return self._json({"models": provider_models(APP.cfg)})
            except Exception as exc:  # noqa: BLE001
                return self._json({"models": [], "error": str(exc)})
        if path == "/api/sessions":
            query = parse_qs(urlsplit(self.path).query)
            q = (query.get("q") or [""])[0].strip()
            if len(q) > SEARCH_QUERY_LIMIT:
                q = q[:SEARCH_QUERY_LIMIT]
            if q:
                return self._json({"sessions": APP.store.search(q), "query": q})
            return self._json({"sessions": APP.store.list()})

        if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            session = APP.store.get(parts[2])
            if session is None:
                return self._json({"error": "нет сессии", "code": "ev.noSession", "vars": {}}, 404)
            session["running"] = APP.runner.is_running(parts[2])
            return self._json(session)

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "events":
            # SSE для удалённой/опечатанной сессии иначе висит 200 и клиент
            # считает поток живым, хотя событий не будет никогда.
            if APP.store.get(parts[2]) is None:
                return self._json({"error": "нет сессии", "code": "ev.noSession",
                                   "vars": {}}, 404)
            return self._sse(parts[2])

        if len(parts) == 3 and parts[0] == "api" and parts[1] == "shots":
            base = Path(config.SHOTS).resolve()
            shot = (base / parts[2]).resolve()
            if not shot.is_relative_to(base):
                return self._send(403, b"forbidden", "text/plain; charset=utf-8")
            if shot.is_file():
                try:
                    return self._send(200, shot.read_bytes(), "image/png")
                except OSError:
                    return self._send(404, b"no shot", "text/plain")
            return self._send(404, b"no shot", "text/plain")

        return self._send(404, b"not found", "text/plain; charset=utf-8")

    # ---------------------------------------------------------------- POST
    def _post_allowed(self) -> int:
        if not self._host_ok():
            return 403
        if not self._authorized():
            return 401
        if not self._origin_ok():
            return 403
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        return 0 if ctype == "application/json" else 415

    def do_POST(self) -> None:
        try:
            self._post()
        except _BadBody as exc:
            # Тело могло остаться непрочитанным — keep-alive продолжать нельзя.
            self.close_connection = True
            self._json({"error": str(exc), "code": "ev.badBody", "vars": {}}, 400)
        except Exception as exc:  # noqa: BLE001
            self.close_connection = True
            try:
                self._json({"error": f"внутренняя ошибка: {type(exc).__name__}",
                            "code": "ev.internal", "vars": {}}, 500)
            except Exception:  # noqa: BLE001
                pass

    def _post(self) -> None:
        path = self.path.split("?")[0]
        parts = [p for p in path.split("/") if p]

        # Вход без токена: единственный POST, которому авторизация не нужна.
        if path == "/api/login":
            return self._login()

        rejected = self._post_allowed()
        if rejected:
            self.close_connection = True
            if rejected == 415:
                return self._send(415, b"json required", "text/plain; charset=utf-8")
            if rejected == 403:
                return self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return self._deny()

        if path == "/api/sessions":
            body = self._body()
            session = APP.store.create(str(body.get("title") or ""))
            # Новая пустая сессия не должна копиться: старые пустые гасим.
            # B1: только что созданную и все сессии с живым ходом не трогаем —
            # иначе вторая вкладка/двойной клик удаляли чужую сессию.
            APP.prune_sessions({str(session.get("id") or "")} | APP.runner.running_ids())
            return self._json(session)

        if path == "/api/training/add":
            body = self._body()
            category = str(body.get("category", ""))
            name = str(body.get("name", "материал"))
            text = str(body.get("content", ""))
            fmt = str(body.get("format", "text"))
            try:
                if fmt == "jsonl":
                    result = training.add_jsonl(category, name, text)
                else:
                    result = {"written": training.add_text(category, name, text)}
            except ValueError as exc:
                return self._json({"error": str(exc), "code": "ev.addFailed",
                                   "vars": {"e": str(exc)}}, 400)
            return self._json({**result, "stats": training.stats()})

        if path == "/api/training/seed":
            self._body()  # даже если тело не нужно, его нельзя оставлять в сокете
            script = config.ROOT / "packaging" / "seed_training.py"
            if not script.exists():
                return self._json({"error": "нет packaging/seed_training.py",
                                   "code": "ev.noSeedScript", "vars": {}}, 404)
            try:
                done = subprocess.run([sys.executable, str(script)], cwd=str(config.ROOT),
                                      capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", timeout=600)
            except (OSError, subprocess.SubprocessError) as exc:
                return self._json({"ok": False, "error": f"seed не запустился: {exc}",
                                   "code": "ev.seedFailed", "vars": {}}, 500)
            return self._json({"ok": done.returncode == 0,
                               "output": (done.stdout or done.stderr or "")[-1500:],
                               "stats": training.stats()})

        if path == "/api/training/compose":
            body = self._body()
            categories = body.get("categories") or []
            if (not isinstance(categories, list)
                    or len(categories) > len(training.CATEGORY_IDS)
                    or any(not isinstance(item, str) for item in categories)):
                return self._json({"error": "категории должны быть списком строк",
                                   "code": "ev.trainBadCategories", "vars": {}}, 400)
            counts = training.compose(categories, body.get("val_ratio", 0.03))
            return self._json(counts)

        if path == "/api/training/start":
            result = training.start(self._body())
            return self._json(result, 409 if result.get("error") else 200)

        if path == "/api/training/stop":
            self._body()
            return self._json(training.stop())

        if path == "/api/update":
            self._body()
            result = update.apply()
            APP.update_state = update.check(force=True)
            return self._json({**result, "state": APP.update_state})

        if path == "/api/restart":
            self._body()
            # Ответ отдаём сразу: перезапуск происходит после закрытия ответа.
            threading.Thread(target=_request_restart, args=(self.server,), daemon=True).start()
            return self._json({"ok": True, "restarting": True,
                               "code": "ev.restartScheduled"})

        if path == "/api/backup/restore":
            body = self._body()
            result = update.backup_restore(str(body.get("name") or ""))
            return self._json(result, 200 if result.get("ok") else 400)

        if path == "/api/config":
            body = self._body()
            if "mode" in body and not config.valid_mode(body.get("mode")):
                return self._json({"error": "неизвестный режим", "code": "ev.badMode",
                                   "vars": {}}, 400)
            for field in ("workspace", "hooks_file"):
                if field in body and not isinstance(body[field], str):
                    return self._json({"error": f"{field} должен быть строкой",
                                       "code": "ev.badConfig", "vars": {"field": field}}, 400)
            if "max_steps" in body:
                steps = body["max_steps"]
                if isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= 200:
                    return self._json({"error": "max_steps: целое от 1 до 200",
                                       "code": "ev.badConfig", "vars": {"field": "max_steps"}}, 400)
            for field in ("provider", "model"):
                if field in body and not isinstance(body[field], str):
                    return self._json({"error": f"{field} должен быть строкой",
                                       "code": "ev.badConfig", "vars": {"field": field}}, 400)
            for field in ("providers", "browser"):
                if field in body and not isinstance(body[field], dict):
                    return self._json({"error": f"{field} должен быть объектом",
                                       "code": "ev.badConfig", "vars": {"field": field}}, 400)
            APP.refresh(body)
            # UI ждёт и эффективную модель провайдера, а не только cfg.
            return self._json(APP.state())

        if path == "/api/approve":
            body = self._body()
            ok = APP.bus.decide(str(body.get("call_id", "")), str(body.get("decision", "deny")))
            return self._json({"ok": ok})

        if len(parts) == 4 and parts[:2] == ["api", "sessions"]:
            session_id, action = parts[2], parts[3]
            if action == "message":
                body = self._body()
                text = str(body.get("text") or "").strip()
                if not text:
                    return self._json({"error": "пустое сообщение", "code": "ev.emptyMessage",
                                       "vars": {}}, 400)
                if len(text) > MAX_MESSAGE_CHARS:
                    return self._json({"error": "сообщение слишком длинное",
                                       "code": "ev.messageTooLong",
                                       "vars": {"max": MAX_MESSAGE_CHARS}}, 413)
                if APP.store.get(session_id) is None:
                    return self._json({"error": "нет сессии", "code": "ev.noSession",
                                       "vars": {}}, 404)
                if body.get("mode"):
                    if not config.valid_mode(body["mode"]):
                        return self._json({"error": "неизвестный режим", "code": "ev.badMode",
                                           "vars": {}}, 400)
                    APP.refresh({"mode": body["mode"]})
                started = APP.runner.start_turn(session_id, text, APP.cfg)
                return self._json({"started": started},
                                  200 if started else 409)
            if action == "stop":
                self._body()
                # Незнакомый id иначе навсегда создавал Event в SessionBus:
                # токен-клиент мог раздувать память случайными адресами.
                if not ID_RE.fullmatch(session_id):
                    return self._json({"error": "нет сессии", "code": "ev.noSession",
                                       "vars": {}}, 404)
                if (APP.store.get(session_id) is None
                        and not APP.runner.is_running(session_id)):
                    return self._json({"error": "нет сессии", "code": "ev.noSession",
                                       "vars": {}}, 404)
                APP.bus.stop(session_id)
                return self._json({"ok": True})

        # неизвестный маршрут: вычитываем тело, иначе keep-alive сломается
        self._body()
        # удаление сессии — только DELETE, POST остаётся для сообщений/остановки
        return self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_DELETE(self) -> None:
        path = self.path.split("?")[0]
        parts = [p for p in path.split("/") if p]
        if not self._host_ok() or not self._authorized() or not self._origin_ok():
            return self._deny()
        try:
            self._body()
        except _BadBody as exc:
            self.close_connection = True
            return self._json({"error": str(exc), "code": "ev.badBody", "vars": {}}, 400)
        if len(parts) == 3 and parts[:2] == ["api", "providers"]:
            err, code, status, rest = provider_delete(APP.cfg, parts[2])
            if status:
                return self._json({"error": err, "code": code, "vars": {}}, status)
            APP.refresh({"providers": rest})
            return self._json({"deleted": parts[2]})
        if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            # Удалять файл под работающим ходом нельзя: воркер продолжит
            # выполнять инструменты без сессии, а часть инструментов (браузер,
            # мышь) не проверяет Stop во время вызова. Останавливаем и просим
            # повторить удаление, когда ход действительно завершится.
            if APP.runner.is_running(parts[2]):
                APP.bus.stop(parts[2])
                return self._json({"error": "сессия ещё выполняется — остановлена, повторите удаление",
                                   "code": "ev.sessionBusy", "vars": {}}, 409)
            deleted = APP.store.delete(parts[2])
            if deleted:
                APP.bus.forget(parts[2])
            if deleted and APP.hooks:
                APP.hooks.fire("session_end", session=parts[2])
            return self._json({"deleted": deleted})
        return self._send(404, b"not found", "text/plain; charset=utf-8")

    # ---------------------------------------------------------------- SSE
    def _sse(self, session_id: str) -> None:
        q = APP.bus.subscribe(session_id)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            try:
                # Медленный/зависший клиент не должен держать поток и очередь вечно.
                self.connection.settimeout(60)
            except OSError:
                pass
            self.wfile.write(b": nexus stream\n\n")
            self.wfile.flush()
            while True:
                try:
                    event = q.get(timeout=15)
                    try:
                        payload = json.dumps(event, ensure_ascii=False)
                    except (TypeError, ValueError, RecursionError):
                        continue
                    self.wfile.write(f"data: {payload}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError, TypeError, ValueError,
                RecursionError):
            # Событие с несериализуемым полем не должно ломать уже отправленный
            # SSE-ответ повторной попыткой послать JSON-ошибку.
            self.close_connection = True
        finally:
            # Ошибка уже на этапе заголовков тоже не должна оставлять очередь.
            APP.bus.unsubscribe(session_id, q)


def _shutdown_resources() -> None:
    try:
        APP.close_mcp()
    except Exception:  # noqa: BLE001
        pass
    try:
        APP.hub.stop()
    except Exception:  # noqa: BLE001
        pass


def _install_signal_handlers() -> None:
    """SIGTERM/SIGINT и atexit: без них terminate() живого демона оставляет
    MCP-ребёнка сиротой, а finally в serve() не выполняется."""

    def stop(_signum: Any, _frame: Any) -> None:
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, stop)
        except (OSError, ValueError):
            pass
    try:
        atexit.register(_shutdown_resources)
    except Exception:  # noqa: BLE001
        pass


def _daemon_log(message: str) -> None:
    try:
        config.DATA.mkdir(parents=True, exist_ok=True)
        path = config.DATA / "daemon.log"
        if path.exists() and path.stat().st_size > 1024 * 1024:
            os.replace(path, path.with_suffix(".log.1"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


_RESTART = threading.Event()


def _request_restart(server: ThreadingHTTPServer) -> None:
    """Мягкий перезапуск: shutdown serve_forever, новый процесс dopo exit —
    новый демон поднимает run.py на том же порту уже без старых процессов."""
    _daemon_log("запрошен перезапуск через /api/restart")
    _RESTART.set()
    try:
        server.shutdown()
    except Exception as exc:  # noqa: BLE001
        _daemon_log(f"shutdown при перезапуске: {type(exc).__name__}: {exc}")


def _spawn_replacement(port: int) -> None:
    """Запуск нового демона detached; ждёт освобождения порта до 10 с."""
    import socket as _socket

    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with _socket.create_connection(("127.0.0.1", port), timeout=0.2):
                # Старый демон ещё держит порт — ждём.
                time.sleep(0.3)
        except OSError:
            break
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    if config.FROZEN:
        cmd = [sys.executable, "--port", str(port), "--no-browser"]
    else:
        root = config.ROOT
        script = root / "run.py"
        if not script.exists():
            _daemon_log("перезапуск отменён: run.py не найден")
            return
        cmd = [sys.executable, str(script), str(port)]
    try:
        subprocess.Popen(cmd, cwd=config.ROOT, creationflags=flags,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL)
        _daemon_log("новый демон запущен")
    except OSError as exc:
        _daemon_log(f"перезапуск не удался: {exc}")


def serve(port: int = 8848, host: str = "127.0.0.1") -> None:
    _daemon_log(f"запуск на http://{host}:{port}/, версия {VERSION}")
    # Браузер агента не должен открывать собственный UI: в его DOM лежит токен.
    os.environ["NEXUS_DAEMON_PORT"] = str(port)
    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        _daemon_log(f"не удалось занять {host}:{port}: {exc}")
        # App уже мог поднять MCP и Playwright: занятый порт не должен
        # оставлять их сиротами.
        APP.close_mcp()
        try:
            APP.hub.stop()
        except Exception:  # noqa: BLE001
            pass
        raise
    server.daemon_threads = True
    _install_signal_handlers()
    print(f"Nexus-AI-HARNESS: http://{host}:{port}/  (модель: {APP.cfg.get('model') or '—'}, "
          f"режим: {APP.cfg.get('mode')})")
    restarting = False
    try:
        server.serve_forever()
        restarting = _RESTART.is_set()
    except KeyboardInterrupt:
        print("\nостановлено")
    except Exception as exc:  # noqa: BLE001
        _daemon_log(f"сбой демона: {type(exc).__name__}: {exc}")
        raise
    finally:
        server.server_close()
        _daemon_log("остановлен")
        # MCP-серверы и Playwright — отдельные процессы; не оставляем сиротами.
        APP.close_mcp()
        try:
            APP.hub.stop()
        except Exception as exc:  # noqa: BLE001
            _daemon_log(f"ошибка закрытия браузера: {exc}")
    if restarting:
        _spawn_replacement(port)
