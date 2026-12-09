"""Инструменты агента: файлы, терминал, браузер, рабочий стол.

Каждый инструмент: JSON-схема для модели + исполнитель + класс риска.
Классы: read | write | exec | browser | gui.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import config
from .config import SHOTS
from .safety import is_dangerous as _is_dangerous

MAX_OUTPUT = 12000
# Порог обрезки одной строки при fs_read: минифицированные JS/JSON-строки
# длиннее 1200 символов «читались», но разобрать их было нельзя.
LINE_CUT = 6000
MAX_CAPTURE = 256 * 1024
MAX_READ_BYTES = 4 * 1024 * 1024
MAX_LIMIT = 2000


def _outside_allowed() -> bool:
    return os.environ.get("NEXUS_ALLOW_OUTSIDE", "") == "1"


def _blocked(target: Path) -> str:
    """Файлы, которые инструменты не должны менять: политика и автостарт."""
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    protected = {config.DATA / "hooks.json", config.DATA / "config.local.json",
                 config.DATA / "config.json", config.DATA / "token"}
    if resolved in {p.resolve() for p in protected}:
        return "этот файл защищён: настройки и хуки меняются только вручную"
    if resolved.is_relative_to((config.DATA / "hooks").resolve()):
        return "скрипты хуков защищены: меняются только вручную"
    appdata = os.environ.get("APPDATA")
    if appdata:
        startup = (Path(appdata) / "Microsoft" / "Windows" / "Start Menu" /
                   "Programs" / "Startup")
        if resolved.is_relative_to(startup):
            return "автозагрузка защищена: сюда пишет только пользователь"
    return ""


class Ctx:
    """Контекст выполнения: рабочая папка, браузер, снимки."""

    def __init__(self, workspace: Path, hub: Any, session: dict[str, Any],
                 stop: threading.Event | None = None) -> None:
        self.workspace = workspace
        self.hub = hub
        self.session = session
        self.stop = stop

    def resolve(self, path: str | None) -> Path:
        raw = Path(path or ".")
        target = raw if raw.is_absolute() else self.workspace / raw
        target = target.expanduser().resolve()
        root = self.workspace.resolve()
        if not _outside_allowed() and not target.is_relative_to(root):
            raise PermissionError(
                f"путь вне рабочей папки: {target}. Рабочая папка — {root}; "
                "для доступа вне её задай NEXUS_ALLOW_OUTSIDE=1")
        return target


def _int_arg(value: Any, default: int, name: str) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} должен быть целым числом")
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} должен быть целым числом") from exc


def _read(ctx: Ctx, path: str, offset: int = 1, limit: int = 400) -> str:
    target = ctx.resolve(path)
    if target == (config.DATA / "token").resolve():
        return "файл токена демона не читается инструментами"
    if not target.exists():
        return f"нет файла: {target}"
    if target.is_dir():
        return _list(ctx, path)
    try:
        size = target.stat().st_size
    except OSError as exc:
        return f"не прочитать {target}: {exc}"
    if size > MAX_READ_BYTES:
        return (f"файл {target} слишком большой ({size} байт). "
                "Читай через shell (findstr/Select-String) или укажи точный диапазон.")
    try:
        raw = target.read_bytes()
    except OSError as exc:
        return f"не прочитать {target}: {exc}"
    if b"\x00" in raw[:8192]:
        return (f"{target} похож на бинарный файл (NUL-байты): текстовое чтение "
                "не покажет его содержимое.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = raw.decode("cp1251")
        except UnicodeDecodeError:
            return f"{target}: не удалось определить текстовую кодировку (UTF-8/CP1251)."

    start_line = _int_arg(offset, 1, "offset")
    count = _int_arg(limit, 400, "limit")
    if start_line < 1:
        raise ValueError("offset начинается с 1")
    if count < 1:
        raise ValueError("limit должен быть положительным")
    count = min(count, MAX_LIMIT)
    lines = text.splitlines()
    total = len(lines)
    start = start_line - 1
    if start >= total:
        return f"{target} · всего строк: {total}; offset={start_line} за пределами файла"
    chunk = lines[start:start + count]
    rows: list[str] = []
    budget = 24000
    used = 0
    shown_to = start
    for index, line in enumerate(chunk, start=start + 1):
        shown = line
        if len(shown) > LINE_CUT:
            # 1200 давил минифицированные JS/JSON в нечитаемую кашу: полный
            # вывод всё равно ограничен бюджетом ниже.
            shown = shown[:LINE_CUT] + f"… [строка обрезана, всего {len(line)} симв.]"
        row = f"{index:>5}  {shown}"
        if rows and used + len(row) > budget:
            rows.append("… [вывод обрезан по размеру; уменьши limit или читай дальше]")
            break
        rows.append(row)
        used += len(row)
        shown_to = index
    head = f"{target} · строки {start + 1}-{shown_to} из {total}"
    return head + "\n" + "\n".join(rows)


def _atomic_write(target: Path, data: bytes) -> None:
    """Пишем через временный файл: сбой не оставляет обрезанный исходник."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
                "wb", delete=False, dir=str(target.parent),
                prefix=f".{target.name}.", suffix=".tmp") as fh:
            tmp = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            mode = target.stat().st_mode & 0o777
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, target)
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


_CODE_LINE_RE = re.compile(
    r"^\s*(?:def |class |import |from [\w.]+ import |return\b|if\b|elif\b|else:|"
    r"for\b|while\b|try:|except\b|finally:|with\b|assert\b|raise\b|"
    r"@\w+|print\s*\()|"
    r"^\s*[\w.\[\]'\"]+\s*=[^=]|"
    r"^\s*[\w.]+\s*\(")

_CODE_HEAD_RE = re.compile(r"^\s*[A-Za-z_@\"']")


def _looks_like_code(value: str) -> bool:
    """Настоящий код (def/import/= в начале строки, вызовы) vs текст со скобками.

    Скобки и кавычки сами по себе — не признак: русская фраза «(важно)\nВторая»
    и «It's line one» — обычный текст, а 'text.split("\\n\\n")' — код.
    """
    for segment in value.split("\\n"):
        s = segment.strip()
        if s and _CODE_HEAD_RE.match(s) and _CODE_LINE_RE.search(s):
            return True
    stripped = value.strip()
    if stripped[:1] in ("{", "[") and stripped.endswith(("}", "]")):
        return True
    return False


def _unescape_lines(value: str, min_hits: int = 1, code_guard: bool = True) -> str:
    """Литеральные \n от модели → настоящие переводы строк.

    Модели часто присылают content с заэкранированными \n (двойное
    экранирование в JSON-аргументах), и fs_write сохранял их как текст.
    Код не трогаем: синтаксические конструкции (def/import/= в начале строки),
    шаблоны-разделители (\n\n) и строковые литералы "\n" остаются как есть.
    code_guard=False — для fs_edit: там литеральные \n в old/new разворачиваются
    всегда, если дословный фрагмент в файле не нашёлся.
    """
    if not isinstance(value, str) or "\n" in value:
        return value
    if value.count("\\n") + value.count("\\r") < min_hits:
        return value
    if "\\n\\n" in value or "\\r\\r" in value or "\\r\\n\\r\\n" in value:
        return value
    if code_guard and (_looks_like_code(value)
                       or re.search(r"[\"']\\n[\"']", value)):
        return value
    value = value.replace("\\r\\n", "\n").replace("\\r", "\n").replace("\\n", "\n")
    value = value.replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\")
    return value


def _write(ctx: Ctx, path: str, content: str) -> str:
    if not isinstance(content, str):
        raise ValueError("content должен быть строкой")
    content = _unescape_lines(content)
    target = ctx.resolve(path)
    blocked = _blocked(target)
    if blocked:
        return blocked
    _atomic_write(target, content.encode("utf-8"))
    return f"записано {len(content)} символов → {target}"


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """LF-нормализация с картой «символ → индекс в оригинале»."""
    chars: list[str] = []
    index: list[int] = []
    i = 0
    while i < len(text):
        if text.startswith("\r\n", i):
            chars.append("\n")
            index.append(i)
            i += 2
        elif text[i] == "\r":
            chars.append("\n")
            index.append(i)
            i += 1
        else:
            chars.append(text[i])
            index.append(i)
            i += 1
    return "".join(chars), index


def _edit(ctx: Ctx, path: str, old: str, new: str) -> str:
    if not isinstance(old, str) or not isinstance(new, str):
        raise ValueError("old и new должны быть строками")
    old = _unescape_lines(old)
    new = _unescape_lines(new)
    target = ctx.resolve(path)
    if not target.exists():
        return f"нет файла: {target}"
    blocked = _blocked(target)
    if blocked:
        return blocked
    try:
        if target.stat().st_size > 8 * 1024 * 1024:
            return f"{target}: файл больше 8 МБ — правка целиком небезопасна"
        text = target.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return f"{target}: файл не в UTF-8 — правка не изменяет кодировку молча"
    hay, mapping = _normalize_with_map(text)
    needle = old.replace("\r\n", "\n").replace("\r", "\n")
    if not needle:
        return "пустой фрагмент для замены"
    count = hay.count(needle)
    # Модель экранировала переводы строк в old, а в файле они настоящие:
    # пробуем раскрывать, только если дословный фрагмент не нашёлся.
    if count == 0:
        unescaped = _unescape_lines(needle, min_hits=1, code_guard=False)
        if unescaped != needle:
            count = hay.count(unescaped)
            if count:
                needle = unescaped
                new = _unescape_lines(new, min_hits=1, code_guard=False)
    if count == 0:
        return "фрагмент не найден — прочитай файл и повтори с точным текстом"
    if count > 1:
        return (f"фрагмент встречается {count} раз — уточни old, "
                "добавив соседние строки, чтобы правка не попала не туда")

    start = hay.index(needle)
    orig_start = mapping[start]
    last = start + len(needle) - 1
    orig_last = mapping[last]
    orig_end = orig_last + (2 if text.startswith("\r\n", orig_last) else 1)

    # Стиль перевода строки берём из строки, в которую вставляем: смешанные
    # файлы (CRLF + LF) больше не переписываются целиком.
    line_end = text.find("\n", orig_start)
    if line_end > 0 and text[line_end - 1] == "\r":
        eol = "\r\n"
    elif line_end >= 0:
        eol = "\n"
    else:
        eol = "\r\n" if "\r\n" in text else "\n"
    replacement = new.replace("\r\n", "\n").replace("\r", "\n").replace("\n", eol)
    updated = text[:orig_start] + replacement + text[orig_end:]
    _atomic_write(target, updated.encode("utf-8"))
    return f"заменено в {target}"


def _list(ctx: Ctx, path: str = ".") -> str:
    target = ctx.resolve(path)
    if not target.exists():
        return f"нет пути: {target}"
    if target.is_file():
        try:
            return f"{target} · {target.stat().st_size} байт"
        except OSError as exc:
            return f"не прочитать {target}: {exc}"
    rows = []
    try:
        entries = sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    except OSError as exc:
        return f"не прочитать {target}: {exc}"
    for item in entries[:200]:
        mark = "/" if item.is_dir() else ""
        try:
            size = "" if item.is_dir() else f"  {item.stat().st_size:>9} б"
        except OSError:
            size = "  ? б"
        rows.append(f"{item.name}{mark}{size}")
    return f"{target} ({len(rows)}):\n" + "\n".join(rows)


def _glob(ctx: Ctx, pattern: str, path: str = ".") -> str:
    base = ctx.resolve(path)
    # маска не должна выходить за пределы выбранной папки через ..
    if any(part == ".." for part in re.split(r"[\\/]", pattern)):
        raise PermissionError("маска не может содержать ..")
    # Симлинк внутри рабочей папки не должен открывать имена снаружи.
    root = ctx.workspace.resolve()
    hits: list[str] = []
    try:
        for item in base.glob(pattern):
            if ctx.stop is not None and ctx.stop.is_set():
                break
            try:
                if not _outside_allowed() and not item.resolve().is_relative_to(root):
                    continue
                hits.append(str(item.relative_to(base)))
            except (OSError, ValueError):
                continue
            if len(hits) >= 200:
                break
    except (NotImplementedError, ValueError) as exc:
        raise ValueError(f"некорректная маска: {pattern}") from exc
    except OSError as exc:
        raise ValueError(f"не удалось прочитать {base}: {exc}") from exc
    hits.sort()
    return "\n".join(hits) if hits else f"по маске {pattern} ничего не найдено в {base}"


_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "shots", "dist", "build"}


def _grep(ctx: Ctx, pattern: str, path: str = ".", glob: str = "*") -> str:
    base = ctx.resolve(path)
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"некорректная регулярка: {exc}") from exc
    out = []
    root_ws = ctx.workspace.resolve()
    for root, dirs, files in os.walk(base):
        if ctx.stop is not None and ctx.stop.is_set():
            break
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for name in files:
            if ctx.stop is not None and ctx.stop.is_set():
                return "\n".join(out) if out else "поиск остановлен"

            file = Path(root) / name
            if not file.match(glob):
                continue
            if file.name == "token" and file.parent == config.DATA:
                continue
            try:
                # Симлинк с другим именем не должен обходить запрет на token.
                resolved = file.resolve()
                if resolved == (config.DATA / "token").resolve():
                    continue
                if not _outside_allowed() and not resolved.is_relative_to(root_ws):
                    continue
                if not file.is_file() or file.stat().st_size > 2_000_000:
                    continue
                for num, line in enumerate(file.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                    if rx.search(line):
                        out.append(f"{file.relative_to(base)}:{num}: {line.strip()[:160]}")
                        if len(out) >= 120:
                            return "\n".join(out)
            except OSError:
                continue
    return "\n".join(out) if out else f"совпадений нет: {pattern}"


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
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


def _shell(ctx: Ctx, command: str, timeout: int = 120, cwd: str | None = None) -> str:
    if not isinstance(command, str) or not command.strip():
        raise ValueError("команда должна быть непустой строкой")
    workdir = str(ctx.resolve(cwd) if cwd else ctx.workspace)
    try:
        if isinstance(timeout, bool):
            raise ValueError
        timeout = max(1, min(3600, int(timeout)))
    except (TypeError, ValueError, OverflowError):
        timeout = 120
    if os.name == "nt":
        shell_exe = os.environ.get("COMSPEC", "cmd.exe")
        # chcp 65001: чтобы русский вывод консоли не превращался в кашу
        command_line = f"chcp 65001>nul & {command}"
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        kwargs: dict[str, Any] = {"executable": shell_exe, "creationflags": flags}
    else:
        command_line = command
        kwargs = {"start_new_session": True}
    proc = subprocess.Popen(
        command_line, shell=True, cwd=workdir, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs,
    )

    # Читаем трубы в потоках и храним только первые MAX_CAPTURE байт:
    # иначе «dir /s C:\» раздувал память демона на гигабайты.
    captured: dict[str, bytearray] = {"out": bytearray(), "err": bytearray()}

    def pump(pipe, key: str) -> None:
        try:
            while True:
                chunk = pipe.read(8192)
                if not chunk:
                    break
                room = MAX_CAPTURE - len(captured[key])
                if room > 0:
                    captured[key].extend(chunk[:room])
        except (OSError, ValueError):
            pass

    readers = [threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True)]
    for reader in readers:
        reader.start()

    deadline = time.monotonic() + timeout
    stopped = timed_out = False
    while proc.poll() is None:
        if ctx.stop is not None and ctx.stop.is_set():
            stopped = True
            _kill_tree(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _kill_tree(proc)
            break
        time.sleep(0.1)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    for reader in readers:
        reader.join(timeout=1)
    for pipe in (proc.stdout, proc.stderr):
        try:
            pipe.close()
        except OSError:
            pass

    out = _decode(bytes(captured["out"])).strip()
    err = _decode(bytes(captured["err"])).strip()
    body = out if out else ""
    if err:
        body += ("\n[stderr]\n" if body else "[stderr]\n") + err
    if len(body) > MAX_OUTPUT:
        body = body[:MAX_OUTPUT] + "\n… вывод обрезан"
    body = body or "(пустой вывод)"
    status = f"exit={proc.returncode} cwd={workdir}"
    if stopped:
        status += " [остановлено пользователем]"
    elif timed_out:
        status += f" [таймаут {timeout} с]"
    return f"{status}\n{body}"


def _decode(raw: bytes) -> str:
    for codec in ("utf-8", "cp866", "cp1251"):
        try:
            return raw.decode(codec)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _todo_write(ctx: Ctx, items: list[dict[str, Any]]) -> str:
    if not isinstance(items, list):
        raise ValueError("items должен быть списком")
    aliases = {"doing": "active", "todo": "pending", "completed": "done",
               "canceled": "blocked", "cancelled": "blocked"}
    allowed = {"pending", "active", "done", "blocked"}
    clean = []
    for item in items[:20]:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "pending")).strip().lower()
        status = aliases.get(status, status)
        if status not in allowed:
            status = "pending"
        clean.append({"text": str(item.get("text", ""))[:200], "status": status})
    ctx.session["todos"] = clean
    return "план обновлён: " + ", ".join(f"{i['status']}:{i['text'][:40]}" for i in clean)


# ------------------------------------------------------------------ рабочий стол
def _screen(ctx: Ctx) -> str:
    from . import gui  # noqa: PLC0415

    path = SHOTS / f"screen-{int(time.time())}.png"
    info = gui.screenshot(path)
    mono = gui.screen_info()
    return (f"снимок экрана: {info['path']} ({info['width']}x{info['height']}), "
            f"виртуальный стол {mono['width']}x{mono['height']} в ({mono['x']},{mono['y']}). "
            "Клик по пикселям — gui_click.")


def _gui_json(data: dict[str, Any]) -> str:
    # Возврат {"error": ...} без исключения раньше писал ok=true.
    if data.get("error"):
        raise RuntimeError(str(data["error"]))
    return json.dumps(data, ensure_ascii=False)


def _gui_click(ctx: Ctx, x: int, y: int, button: str = "left", clicks: int = 1) -> str:
    from . import gui  # noqa: PLC0415

    return _gui_json(gui.click(x, y, button, clicks))


def _gui_move(ctx: Ctx, x: int, y: int) -> str:
    from . import gui  # noqa: PLC0415

    gui.move(x, y)
    return f"курсор в {x},{y}"


def _gui_drag(ctx: Ctx, x1: int, y1: int, x2: int, y2: int) -> str:
    from . import gui  # noqa: PLC0415

    return _gui_json(gui.drag(x1, y1, x2, y2))


def _gui_type(ctx: Ctx, text: str) -> str:
    from . import gui  # noqa: PLC0415

    return _gui_json(gui.type_text(text))


def _gui_press(ctx: Ctx, combo: str) -> str:
    from . import gui  # noqa: PLC0415

    return _gui_json(gui.press(combo))


def _gui_scroll(ctx: Ctx, amount: int, x: int | None = None, y: int | None = None) -> str:
    from . import gui  # noqa: PLC0415

    return _gui_json(gui.scroll(amount, x, y))


def _gui_windows(ctx: Ctx) -> str:
    from . import gui  # noqa: PLC0415

    rows = [f"{w['title'][:70]}  {w['rect']}" for w in gui.windows()][:25]
    return "\n".join(rows) or "окон не найдено"


def _gui_focus(ctx: Ctx, title: str) -> str:
    from . import gui  # noqa: PLC0415

    return _gui_json(gui.focus(title))


# ------------------------------------------------------------------ браузер
def _browser_open(ctx: Ctx, url: str) -> str:
    info = ctx.hub.goto(url)
    return f"открыто: {info['url']} · {info['title']}"


def _browser_snapshot(ctx: Ctx, text_limit: int = 2000) -> str:
    try:
        limit = max(0, min(10000, int(text_limit)))
    except (TypeError, ValueError, OverflowError):
        limit = 2000
    data = ctx.hub.snapshot(text_limit=limit)
    lines = [f"URL: {data['url']}", f"TITLE: {data['title']}"]
    if data.get("headings"):
        lines.append("ЗАГОЛОВКИ: " + " | ".join(data["headings"][:8]))
    if data.get("dialog"):
        d = data["dialog"]
        lines.append(f"ДИАЛОГ: {d.get('type', '')} «{d.get('message', '')}» — принят автоматически")
    lines.append("ЭЛЕМЕНТЫ (индекс · тег · подпись · [x,y,w,h]):")
    for el in (data.get("elements") or [])[:100]:
        extra = f" name={el['name']}" if el.get("name") else ""
        href = f" href={el['href']}" if el.get("href") else ""
        lines.append(f"[{el['i']}] {el['tag']}{'[' + el['type'] + ']' if el.get('type') else ''} "
                     f"«{el['text'][:70]}»{extra}{href} {el['box']}")
    lines.append("ТЕКСТ:\n" + (data.get("text") or "")[:limit])
    return "\n".join(lines)[:MAX_OUTPUT]


def _browser_click(ctx: Ctx, index: int | None = None, selector: str | None = None) -> str:
    info = ctx.hub.click(index=index, selector=selector)
    return f"клик по {info['clicked']} → {info['url']}"


def _browser_type(ctx: Ctx, text: str, index: int | None = None,
                  selector: str | None = None, press_enter: bool = False) -> str:
    info = ctx.hub.type_text(text, index=index, selector=selector, press_enter=press_enter)
    return f"введено «{info['typed']}» → {info['url']}"


def _browser_press(ctx: Ctx, combo: str) -> str:
    return json.dumps(ctx.hub.press(combo), ensure_ascii=False)


def _browser_eval(ctx: Ctx, expression: str) -> str:
    value = ctx.hub.evaluate(expression)
    return json.dumps(value, ensure_ascii=False)[:MAX_OUTPUT]


def _browser_close(ctx: Ctx) -> str:
    info = ctx.hub.close()
    return "браузер агента закрыт" if info.get("closed") else "браузер уже был закрыт"


def _browser_shot(ctx: Ctx) -> str:
    path = SHOTS / f"page-{int(time.time())}.png"
    info = ctx.hub.screenshot(path)
    return f"снимок страницы: {info['path']} · viewport {info['viewport']}"


# ------------------------------------------------------------------ реестр
def _tool(name: str, cls: str, schema: dict[str, Any], fn: Callable[..., str],
          risky: bool = False) -> dict[str, Any]:
    return {"name": name, "class": cls, "risky": risky,
            "schema": {"type": "function", "function": {"name": name, **schema}}, "fn": fn}


def _obj(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"description": "", "parameters": {"type": "object", "properties": props, "required": required}}


TOOLS: dict[str, dict[str, Any]] = {}


def register(name: str, cls: str, description: str, parameters: dict[str, Any],
             fn: Callable[..., str], risky: bool = False) -> None:
    """Регистрация внешнего инструмента (MCP и прочие плагины)."""
    TOOLS[name] = _tool(name, cls, {"description": description, "parameters": parameters}, fn, risky)


def _register() -> None:
    add = TOOLS.__setitem__

    add("fs_read", _tool("fs_read", "read", _obj({
        "path": {"type": "string", "description": "путь к файлу"},
        "offset": {"type": "integer", "description": "с какой строки (1..)"},
        "limit": {"type": "integer", "description": "сколько строк"},
    }, ["path"]), _read))

    add("fs_write", _tool("fs_write", "write", _obj({
        "path": {"type": "string"},
        "content": {"type": "string"},
    }, ["path", "content"]), _write))

    add("fs_edit", _tool("fs_edit", "write", _obj({
        "path": {"type": "string"},
        "old": {"type": "string", "description": "точный фрагмент из файла"},
        "new": {"type": "string"},
    }, ["path", "old", "new"]), _edit))

    add("fs_list", _tool("fs_list", "read", _obj({
        "path": {"type": "string"},
    }, []), _list))

    add("fs_glob", _tool("fs_glob", "read", _obj({
        "pattern": {"type": "string", "description": "например **/*.py"},
        "path": {"type": "string"},
    }, ["pattern"]), _glob))

    add("fs_grep", _tool("fs_grep", "read", _obj({
        "pattern": {"type": "string", "description": "регулярное выражение"},
        "path": {"type": "string"},
        "glob": {"type": "string", "description": "маска файлов, по умолчанию *"},
    }, ["pattern"]), _grep))

    add("shell", _tool("shell", "exec", _obj({
        "command": {"type": "string", "description": "команда cmd.exe"},
        "cwd": {"type": "string"},
        "timeout": {"type": "integer"},
    }, ["command"]), _shell, risky=True))

    add("todo_write", _tool("todo_write", "read", _obj({
        "items": {"type": "array", "description": "список {text,status}",
                  "items": {"type": "object", "properties": {
                      "text": {"type": "string"},
                      "status": {"type": "string", "enum": ["pending", "active", "done", "blocked"]}}}},
    }, ["items"]), _todo_write))

    add("screen_shot", _tool("screen_shot", "gui", _obj({}, []), _screen))
    add("gui_click", _tool("gui_click", "gui", _obj({
        "x": {"type": "integer"}, "y": {"type": "integer"},
        "button": {"type": "string", "enum": ["left", "right", "middle"]},
        "clicks": {"type": "integer"},
    }, ["x", "y"]), _gui_click))
    add("gui_move", _tool("gui_move", "gui", _obj({
        "x": {"type": "integer"}, "y": {"type": "integer"},
    }, ["x", "y"]), _gui_move))
    add("gui_drag", _tool("gui_drag", "gui", _obj({
        "x1": {"type": "integer"}, "y1": {"type": "integer"},
        "x2": {"type": "integer"}, "y2": {"type": "integer"},
    }, ["x1", "y1", "x2", "y2"]), _gui_drag))
    add("gui_type", _tool("gui_type", "gui", _obj({
        "text": {"type": "string"},
    }, ["text"]), _gui_type))
    add("gui_press", _tool("gui_press", "gui", _obj({
        "combo": {"type": "string", "description": "например ctrl+t, enter, alt+tab"},
    }, ["combo"]), _gui_press))
    add("gui_scroll", _tool("gui_scroll", "gui", _obj({
        "amount": {"type": "integer", "description": "＋ вверх, − вниз (120 = один щелчок)"},
        "x": {"type": "integer"}, "y": {"type": "integer"},
    }, ["amount"]), _gui_scroll))
    add("gui_windows", _tool("gui_windows", "gui", _obj({}, []), _gui_windows))
    add("gui_focus", _tool("gui_focus", "gui", _obj({
        "title": {"type": "string", "description": "часть заголовка окна"},
    }, ["title"]), _gui_focus))

    add("browser_open", _tool("browser_open", "browser", _obj({
        "url": {"type": "string"},
    }, ["url"]), _browser_open))
    add("browser_snapshot", _tool("browser_snapshot", "browser", _obj({
        "text_limit": {"type": "integer"},
    }, []), _browser_snapshot))
    add("browser_click", _tool("browser_click", "browser", _obj({
        "index": {"type": "integer", "description": "индекс из browser_snapshot"},
        "selector": {"type": "string", "description": "CSS-селектор, если индекса нет"},
    }, []), _browser_click))
    add("browser_type", _tool("browser_type", "browser", _obj({
        "text": {"type": "string"},
        "index": {"type": "integer"},
        "selector": {"type": "string"},
        "press_enter": {"type": "boolean"},
    }, ["text"]), _browser_type))
    add("browser_press", _tool("browser_press", "browser", _obj({
        "combo": {"type": "string"},
    }, ["combo"]), _browser_press))
    add("browser_eval", _tool("browser_eval", "browser", _obj({
        "expression": {"type": "string", "description": "JS-выражение в странице"},
    }, ["expression"]), _browser_eval, risky=True))
    add("browser_screenshot", _tool("browser_screenshot", "browser", _obj({}, []), _browser_shot))
    add("browser_close", _tool("browser_close", "browser", _obj({}, []), _browser_close))


_register()


def schemas() -> list[dict[str, Any]]:
    return [tool["schema"] for tool in TOOLS.values()]


def is_dangerous(command: str) -> bool:
    return _is_dangerous(command)


def execute(ctx: Ctx, name: str, args: dict[str, Any]) -> tuple[str, bool]:
    tool = TOOLS.get(name)
    if tool is None:
        return f"нет такого инструмента: {name}", False
    try:
        inspect.signature(tool["fn"]).bind(ctx, **args)
    except TypeError as exc:
        return f"неверные аргументы {name}: {exc}", False
    try:
        result = tool["fn"](ctx, **args)
        return str(result), True
    except Exception as exc:  # noqa: BLE001
        # TypeError внутри инструмента — это баг кода, а не модели.
        return f"инструмент {name} упал: {type(exc).__name__}: {exc}", False
