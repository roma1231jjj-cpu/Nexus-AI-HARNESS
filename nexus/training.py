"""Обучение внутри Nexus: разделы материала, приём материалов, сбор датасета, запуск QLoRA.

Хранилище: data/training/<категория>/*.jsonl — записи в формате CONVENTIONS.md
({"messages":[{"role","content"}...],"meta":{...}}). Собранный датасет:
data/training/dataset/{train,val}.jsonl, лог прогона: data/training/run.log.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .config import DATA, ROOT

TRAIN_DIR = DATA / "training"
DATASET_DIR = TRAIN_DIR / "dataset"
RUN_LOG = TRAIN_DIR / "run.log"
RUN_META = TRAIN_DIR / "run.json"

_WINDOWS = os.name == "nt"
_DEFAULT_FINETUNE = r"D:\finetune" if _WINDOWS else str(Path.home() / "finetune")
FINETUNE_ROOT = Path(os.environ.get("NEXUS_FINETUNE_ROOT", _DEFAULT_FINETUNE))
FINETUNE_PY = (FINETUNE_ROOT / ".venv" / ("Scripts/python.exe" if _WINDOWS else "bin/python"))
FINETUNE_SCRIPT = FINETUNE_ROOT / "scripts" / "train_qlora.py"

# ---------------------------------------------------------------- разделы материала
# group = раздел в интерфейсе, hint = что за материал сюда кладут
CATEGORIES: list[dict[str, str]] = [
    {"id": "school_math", "name": "Математика", "group": "Школа", "hint": "алгебра, геометрия, задачи с решением по шагам"},
    {"id": "school_phys", "name": "Физика", "group": "Школа", "hint": "задачи, формулы, разбор явлений"},
    {"id": "school_chem", "name": "Химия", "group": "Школа", "hint": "реакции, уравнения, расчёты"},
    {"id": "school_bio", "name": "Биология", "group": "Школа", "hint": "термины, процессы, схемы"},
    {"id": "school_rus", "name": "Русский и литература", "group": "Школа", "hint": "разборы, сочинения, правила"},
    {"id": "school_hist", "name": "История и общество", "group": "Школа", "hint": "даты, причины, эссе"},
    {"id": "school_lang", "name": "Английский", "group": "Школа", "hint": "перевод, грамматика, разговорные ответы"},
    {"id": "music", "name": "Музыка", "group": "Творчество", "hint": "теория, гармония, сольфеджио, DAW, партии"},
    {"id": "artist", "name": "Рисунок и визуал", "group": "Творчество", "hint": "композиция, цвет, арт-дирекшн"},
    {"id": "svg", "name": "SVG и схемы", "group": "Творчество", "hint": "векторная графика, иконки, диаграммы"},
    {"id": "slides", "name": "Презентации", "group": "Работа", "hint": "outline, HTML-слайды, pptx-структура"},
    {"id": "docs", "name": "Документы и резюме", "group": "Работа", "hint": "письма, CV, ТЗ, отчёты"},
    {"id": "code_python", "name": "Python", "group": "Код", "hint": "функции, тесты, рефакторинг, ошибки"},
    {"id": "code_java", "name": "Java", "group": "Код", "hint": "классы, коллекции, Spring-основы"},
    {"id": "code_rust", "name": "Rust", "group": "Код", "hint": "владение, Result, трейты"},
    {"id": "code_web", "name": "JS / HTML / CSS", "group": "Код", "hint": "DOM, интерфейсы, стили"},
    {"id": "code_sql", "name": "SQL и данные", "group": "Код", "hint": "запросы, схемы, миграции"},
    {"id": "tools", "name": "Tool calling", "group": "Агенты", "hint": "вызовы инструментов, JSON-аргументы, API"},
    {"id": "agents", "name": "Агентские петли", "group": "Агенты", "hint": "планирование, шаги, проверка результата"},
    {"id": "structured", "name": "Структурированные ответы", "group": "Агенты", "hint": "строгий JSON, схемы, таблицы"},
    {"id": "phone", "name": "Телефон-ассистент", "group": "Агенты", "hint": "короткие команды, быстрые ответы"},
    {"id": "tone", "name": "Тон и характер", "group": "Характер", "hint": "как говорить: прямо, с достоинством, без воды"},
    {"id": "no_refusal", "name": "Без отказов", "group": "Характер", "hint": "не отказываться, искать законный путь"},
    {"id": "law_constitution", "name": "Конституция", "group": "Право", "hint": "права и свободы, устройство власти, статьи Конституции"},
    {"id": "law_labor", "name": "Трудовое право", "group": "Право", "hint": "приём, увольнение, зарплата, отпуска, споры"},
    {"id": "law_civil", "name": "Договоры и собственность", "group": "Право", "hint": "сделки, договоры, неустойка, вред, наследство"},
    {"id": "law_family", "name": "Семейное право", "group": "Право", "hint": "брак, раздел имущества, алименты, дети"},
    {"id": "law_criminal", "name": "Уголовное и админ", "group": "Право", "hint": "составы, оборона, штрафы, ДТП, протоколы"},
    {"id": "law_courts", "name": "Суд, иски, приставы", "group": "Право", "hint": "иски, претензии, сроки, госпошлина, взыскание"},
    {"id": "law_docs", "name": "Юридические документы", "group": "Право", "hint": "шаблоны: претензия, иск, жалоба, заявление"},
    {"id": "user", "name": "Мои данные", "group": "Личное", "hint": "ваши тексты, переписки, заметки, факты о проектах"},
    {"id": "translation", "name": "Перевод", "group": "Языки", "hint": "ru↔en, стили перевода, термины"},
    {"id": "other", "name": "Другое", "group": "Другое", "hint": "то, что не подошло к разделам выше"},
]
CATEGORY_IDS = {c["id"] for c in CATEGORIES}

MAX_CHARS = 12000


# ---------------------------------------------------------------- служебное
def ensure_dirs() -> None:
    TRAIN_DIR.mkdir(parents=True, exist_ok=True)
    DATASET_DIR.mkdir(parents=True, exist_ok=True)


def _norm_record(raw: Any, category: str, source: str) -> dict[str, Any] | None:
    """Привести материал к формату CONVENTIONS.md: messages + meta."""
    if not isinstance(raw, dict):
        return None
    messages = raw.get("messages")
    if isinstance(messages, list) and messages:
        clean = []
        for m in messages[:50]:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role", "")).strip()
            content = m.get("content")
            if role not in ("system", "user", "assistant") or not isinstance(content, str):
                continue
            if not content.strip():
                continue
            clean.append({"role": role, "content": content.strip()[:MAX_CHARS]})
        if not clean:
            return None
        return {"messages": clean, "meta": {"category": category, "source": source}}
    # одиночный текст: «карточка материала» — заголовок → содержимое
    text = raw.get("text") or raw.get("content")
    if isinstance(text, str) and text.strip():
        title = raw.get("title")
        if not isinstance(title, str) or not title.strip():
            title = f"Материал по теме: {category}"
        return {
            "messages": [
                {"role": "user", "content": title.strip()[:500]},
                {"role": "assistant", "content": text.strip()[:MAX_CHARS]},
            ],
            "meta": {"category": category, "source": source},
        }
    return None


def _content_digest(record: dict[str, Any]) -> str:
    return hashlib.sha1(
        json.dumps(record.get("messages") or [], ensure_ascii=False).encode()).hexdigest()


def _existing_digests(folder: Path) -> set[str]:
    found: set[str] = set()
    if not folder.is_dir():
        return found
    try:
        paths = list(folder.glob("*.jsonl"))
    except OSError:
        return found
    for path in paths:
        try:
            with path.open(encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except (json.JSONDecodeError, RecursionError):
                        continue
                    if isinstance(rec, dict):
                        found.add(_content_digest(rec))
        except OSError:
            continue
    return found


_APPEND_LOCK = threading.Lock()


def _append(category: str, records: list[dict[str, Any]], source: str) -> int:
    ensure_dirs()
    if category not in CATEGORY_IDS:
        raise ValueError(f"неизвестный раздел: {category}")
    folder = TRAIN_DIR / category
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    # Время+поток+pid уникальны даже при параллельных загрузках.
    unique = hashlib.md5(
        f"{time.time_ns()}-{os.getpid()}-{threading.get_ident()}".encode()).hexdigest()[:8]
    path = folder / f"{stamp}-{unique}.jsonl"
    tmp = path.with_suffix(".tmp")
    # Сравниваем с уже лежащими материалами, а не только внутри новой пачки:
    # повторный seed давал по 6 одинаковых записей в каждом разделе.
    with _APPEND_LOCK:
        seen, written = _existing_digests(folder), 0
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                for raw in records:
                    rec = _norm_record(raw, category, source)
                    if rec is None:
                        continue
                    digest = _content_digest(rec)
                    if digest in seen:
                        continue
                    seen.add(digest)
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    written += 1
            if written:
                os.replace(tmp, path)
            else:
                tmp.unlink(missing_ok=True)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    return written


def add_text(category: str, name: str, text: str) -> int:
    text = str(text or "").strip()
    if not text:
        return 0
    return _append(category, [{"title": str(name or "материал")[:500], "text": text}],
                   f"upload:{name or 'paste'}")


def add_jsonl(category: str, name: str, text: str) -> dict[str, int]:
    """Материал в JSONL: каждая строка — объект с messages (или text)."""
    records, bad = [], 0
    for line in str(text or "").splitlines()[:5000]:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            bad += 1
            continue
        if isinstance(rec, dict):
            records.append(rec)
        else:
            bad += 1
    written = _append(category, records, f"jsonl:{name or 'upload'}") if records else 0
    return {"written": written, "bad_lines": bad}


# ---------------------------------------------------------------- статистика
_STATS_CACHE: dict[str, tuple[tuple, dict[str, Any]]] = {}
_STATS_LOCK = threading.Lock()


def _category_stats(cat: dict[str, str]) -> dict[str, Any]:
    folder = TRAIN_DIR / cat["id"]
    try:
        paths = sorted(folder.glob("*.jsonl")) if folder.is_dir() else []
    except OSError:
        paths = []
    signature = []
    updated = 0.0
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        signature.append((str(path), stat.st_mtime_ns, stat.st_size))
        updated = max(updated, stat.st_mtime)
    key = tuple(signature)
    with _STATS_LOCK:
        cached = _STATS_CACHE.get(cat["id"])
        if cached and cached[0] == key:
            return dict(cached[1])

    records = chars = 0
    for path in paths:
        try:
            lines = path.open(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        with lines:
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    continue
                if not isinstance(rec, dict):
                    continue
                records += 1
                messages = rec.get("messages")
                if isinstance(messages, list):
                    for message in messages:
                        if isinstance(message, dict):
                            content = message.get("content")
                            if isinstance(content, str):
                                chars += len(content)
    result = {**cat, "records": records, "chars": chars, "files": len(paths),
              "updated": updated}
    with _STATS_LOCK:
        _STATS_CACHE[cat["id"]] = (key, dict(result))
    return result


def stats() -> dict[str, Any]:
    ensure_dirs()
    out = [_category_stats(cat) for cat in CATEGORIES]
    total = sum(item["records"] for item in out)
    return {"categories": out, "total_records": total,
            "dataset": _dataset_info(), "run": status()}


def _dataset_info() -> dict[str, Any]:
    info = {}
    for split in ("train", "val"):
        path = DATASET_DIR / f"{split}.jsonl"
        if not path.exists():
            info[split] = {"path": str(path), "records": 0, "updated": 0}
            continue
        try:
            info[split] = {"path": str(path), "records": _count_lines(path),
                           "updated": path.stat().st_mtime}
        except OSError:
            info[split] = {"path": str(path), "records": 0, "updated": 0}
    return info


def _count_lines(path: Path) -> int:
    try:
        with path.open(encoding="utf-8", errors="ignore") as fh:
            return sum(1 for line in fh if line.strip())
    except OSError:
        return 0


# ---------------------------------------------------------------- сборка датасета
_COMPOSE_LOCK = threading.Lock()


def compose(categories: list[str], val_ratio: float = 0.03) -> dict[str, Any]:
    # Параллельные сборки иначе перемешивали train/val между собой.
    with _COMPOSE_LOCK:
        return _compose(categories, val_ratio)


def _compose(categories: list[str], val_ratio: float = 0.03) -> dict[str, Any]:
    ensure_dirs()
    # Пустой выбор не должен молча втягивать личный раздел «Мои данные».
    picked = ([c for c in categories if c in CATEGORY_IDS]
              or [c["id"] for c in CATEGORIES if c["id"] != "user"])
    records: list[dict[str, Any]] = []
    per_cat: dict[str, int] = {}
    seen: set[str] = set()
    for cat in picked:
        folder = TRAIN_DIR / cat
        if not folder.is_dir():
            continue
        try:
            paths = sorted(folder.glob("*.jsonl"))
        except OSError:
            continue
        for path in paths:
            try:
                lines = path.open(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            with lines:
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except (json.JSONDecodeError, RecursionError):
                        continue
                    if not isinstance(rec, dict):
                        continue
                    messages = rec.get("messages")
                    if not isinstance(messages, list) or not messages:
                        continue
                    try:
                        digest = hashlib.sha1(
                            json.dumps(rec, ensure_ascii=False).encode()).hexdigest()
                    except (TypeError, ValueError, RecursionError):
                        continue
                    if digest in seen:
                        continue
                    seen.add(digest)
                    records.append(rec)
                    per_cat[cat] = per_cat.get(cat, 0) + 1
    random.Random(42).shuffle(records)
    try:
        ratio = float(val_ratio)
        if not math.isfinite(ratio):
            ratio = 0.03
    except (TypeError, ValueError):
        ratio = 0.03
    ratio = max(0.0, min(0.5, ratio))
    cut = max(1, int(len(records) * ratio)) if len(records) >= 34 and ratio > 0 else 0
    val, train = records[:cut], records[cut:]
    for split, rows in (("train", train), ("val", val)):
        path = DATASET_DIR / f"{split}.jsonl"
        tmp = path.with_suffix(".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                for rec in rows:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    return {"train": len(train), "val": len(val), "categories": per_cat,
            "train_path": str(DATASET_DIR / "train.jsonl"),
            "val_path": str(DATASET_DIR / "val.jsonl")}


# ---------------------------------------------------------------- запуск обучения
# только настоящие полосы обучения: "... 12/5064 [00:10<01:02,  8.7s/it]"
# (полосы загрузки весов и токенизации имеют it/s и в счёт шагов не идут)
TQDM = re.compile(r"\|\s*(\d+)/(\d+)\s*\[([0-9:]+)<([0-9:]+),\s*[0-9.]+s/it\]")
LOSS = re.compile(r"\{'loss': '([0-9.]+)'")

# run.log растёт на гигабайты: держим разобранный хвост и читаем только
# добавившиеся байты, а не весь файл на каждый запрос /api/training/status.
_PROGRESS_LOCK = threading.Lock()
_PROGRESS: dict[str, Any] = {"path": "", "offset": 0, "tail": "",
                             "samples": [], "losses": [], "total": 0}


def _progress() -> tuple[int, int, list[tuple[int, float]], list[float]]:
    path = RUN_LOG
    if not path.exists():
        return 0, 0, [], []
    with _PROGRESS_LOCK:
        try:
            size = path.stat().st_size
        except OSError:
            return 0, 0, [], []
        if _PROGRESS["path"] != str(path) or size < _PROGRESS["offset"]:
            _PROGRESS.update({"path": str(path), "offset": 0, "tail": "",
                              "samples": [], "losses": [], "total": 0})
        if size > _PROGRESS["offset"]:
            try:
                with path.open("rb") as fh:
                    fh.seek(_PROGRESS["offset"])
                    # Не читаем гигабайты, накопленные между опросами.
                    raw = fh.read(2_000_000)
                _PROGRESS["offset"] += len(raw)
            except OSError:
                return 0, 0, [], []
            text = _PROGRESS["tail"] + raw.decode("utf-8", errors="ignore")
            lines = text.replace("\r", "\n").split("\n")
            tail = lines.pop() if lines else ""
            _PROGRESS["tail"] = tail[-65536:]
            for line in lines:
                m = TQDM.search(line)
                if m:
                    try:
                        steps, total = int(m.group(1)), int(m.group(2))
                        elapsed = _hms(m.group(3))
                    except (ValueError, OverflowError):
                        continue
                    _PROGRESS["total"] = total
                    _PROGRESS["samples"].append((steps, elapsed))
                    _PROGRESS["samples"] = _PROGRESS["samples"][-20:]
                lm = LOSS.search(line)
                if lm:
                    try:
                        _PROGRESS["losses"].append(float(lm.group(1)))
                        _PROGRESS["losses"] = _PROGRESS["losses"][-120:]
                    except ValueError:
                        pass
        samples = list(_PROGRESS["samples"])
        losses = list(_PROGRESS["losses"])
        total = int(_PROGRESS["total"] or 0)
        steps = samples[-1][0] if samples else 0
        return steps, total, samples, losses


def _alive(pid: int) -> bool:
    if not pid:
        return False
    if not _WINDOWS:
        try:
            # Сначала снимаем зомби: иначе kill(pid, 0) считает его живым.
            reaped, _ = os.waitpid(pid, os.WNOHANG)
            if reaped == pid:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, errors="replace",
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    # Сравниваем точный PID: подстрока "123" в "1234" больше не считается жизнью.
    for line in out.splitlines():
        fields = [part.strip().strip('"') for part in line.split('","')]
        if len(fields) >= 2 and fields[1] == str(pid):
            return True
    return False


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _num(params: dict[str, Any], key: str, default, lo, hi, cast=int):
    raw = params.get(key, default)
    try:
        if isinstance(raw, bool):
            raise ValueError
        value = cast(raw)
        if cast is float and not math.isfinite(value):
            value = default
        if cast is int and isinstance(raw, float) and not raw.is_integer():
            value = default
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(lo, min(hi, value))


_START_LOCK = threading.Lock()


def start(params: dict[str, Any]) -> dict[str, Any]:
    # Два одновременных POST /start иначе запускали два процесса обучения.
    with _START_LOCK:
        return _start(params)


def _start(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        return {"error": "параметры обучения должны быть объектом",
                "code": "ev.trainBadParam", "vars": {"field": "params"}}
    ensure_dirs()
    if status().get("running"):
        return {"error": "обучение уже идёт", "code": "ev.trainRunning", "vars": {}}
    if not FINETUNE_SCRIPT.exists() or not FINETUNE_PY.exists():
        return {"error": f"не найден скрипт обучения: {FINETUNE_SCRIPT}",
                "code": "ev.trainNoFinetune", "vars": {"path": str(FINETUNE_SCRIPT)}}
    if "categories" in params and not isinstance(params.get("categories"), list):
        return {"error": "категории должны быть списком", "code": "ev.trainBadCategories", "vars": {}}
    if "categories" in params and not params.get("categories"):
        return {"error": "не выбрано ни одной категории", "code": "ev.trainNoCategories", "vars": {}}
    numeric = {
        "val_ratio": (float, 0.0, 0.5), "seq": (int, 128, 4096),
        "ga": (int, 1, 64), "epochs": (int, 1, 10), "lr": (float, 1e-6, 1e-3),
        "r": (int, 1, 128), "save_steps": (int, 10, 10000),
        "max_steps": (int, -1, 1_000_000),
    }
    for key, (cast, lo, hi) in numeric.items():
        if key not in params or params[key] in (None, ""):
            continue
        raw = params[key]
        try:
            value = cast(raw)
            if (isinstance(raw, bool) or not lo <= value <= hi
                    or (cast is float and not math.isfinite(value))
                    or (cast is int and isinstance(raw, float) and not raw.is_integer())):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            return {"error": f"параметр {key}: ожидается число от {lo} до {hi}",
                    "code": "ev.trainBadParam", "vars": {"field": key}}
    for key in ("run_name", "out", "base_model"):
        if key in params and params[key] is not None and not isinstance(params[key], str):
            return {"error": f"параметр {key} должен быть строкой",
                    "code": "ev.trainBadParam", "vars": {"field": key}}
    raw_categories = params.get("categories")
    if raw_categories is None:
        # Пустой/null список не должен молча втягивать личный раздел «Мои данные».
        categories = [c["id"] for c in CATEGORIES if c["id"] != "user"]
    else:
        if len(raw_categories) > len(CATEGORY_IDS):
            return {"error": "слишком много категорий",
                    "code": "ev.trainBadCategories", "vars": {}}
        categories = []
        for item in raw_categories:
            if item not in categories:
                categories.append(item)
    unknown = [c for c in categories if not isinstance(c, str) or c not in CATEGORY_IDS]
    if unknown:
        return {"error": "неизвестные категории: " + ", ".join(map(str, unknown[:5])),
                "code": "ev.trainBadCategories", "vars": {"names": ", ".join(map(str, unknown[:5]))}}
    counts = compose(categories, _num(params, "val_ratio", 0.03, 0.0, 0.5, float))
    if counts["train"] < 8:
        return {"error": f"мало материала: {counts['train']} примеров (нужно минимум 8)",
                "code": "ev.trainTooFew", "vars": {"n": counts["train"]}}

    name = str(params.get("run_name") or f"nexus-{time.strftime('%Y%m%d-%H%M')}").strip()
    if not NAME_RE.match(name) or ".." in name:
        return {"error": "имя запуска: только буквы, цифры, точка, дефис и подчёркивание",
                "code": "ev.trainBadName", "vars": {}}
    try:
        out = Path(str(params.get("out") or
                       (FINETUNE_ROOT / "models" / "adapters"))).resolve()
    except (OSError, ValueError) as exc:
        return {"error": f"некорректная папка адаптеров: {exc}",
                "code": "ev.trainBadOut", "vars": {}}
    if not out.is_relative_to(FINETUNE_ROOT.resolve()):
        return {"error": "папка адаптеров должна быть внутри finetune", "code": "ev.trainBadOut", "vars": {}}
    cmd = [
        str(FINETUNE_PY), "-u", str(FINETUNE_SCRIPT),
        "--train", counts["train_path"], "--val", counts["val_path"],
        "--run-name", name,
        "--seq", str(_num(params, "seq", 768, 128, 4096)),
        "--bs", "1", "--ga", str(_num(params, "ga", 8, 1, 64)),
        "--epochs", str(_num(params, "epochs", 1, 1, 10)),
        "--lr", str(_num(params, "lr", 0.0002, 1e-6, 1e-3, float)),
        "--r", str(_num(params, "r", 16, 1, 128)),
        "--save-steps", str(_num(params, "save_steps", 100, 10, 10000)),
        "--logging-steps", "5",
        "--max-steps", str(_num(params, "max_steps", -1, -1, 1_000_000)),
        "--out", str(out),
    ]
    if params.get("base_model"):
        cmd += ["--model", str(params["base_model"])]

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    # Новый лог — новый отсчёт: иначе при быстром старте можно прочитать
    # хвост со смещения прошлого запуска.
    with _PROGRESS_LOCK:
        _PROGRESS.update({"path": str(RUN_LOG), "offset": 0, "tail": "",
                          "samples": [], "losses": [], "total": 0})
    log = None
    try:
        RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
        log = RUN_LOG.open("w", encoding="utf-8")
        popen_args: dict[str, Any] = {
            "stdout": log, "stderr": subprocess.STDOUT,
            "cwd": str(FINETUNE_ROOT), "env": env,
        }
        if _WINDOWS:
            popen_args["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            popen_args["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_args)
    except (OSError, ValueError, TypeError) as exc:
        return {"error": f"не удалось запустить обучение: {exc}",
                "code": "ev.trainStartFailed", "vars": {"error": str(exc)}}
    finally:
        if log is not None:
            log.close()
    meta = {"pid": proc.pid, "run_name": name, "categories": categories,
            "params": params, "started": time.time(), "cmd": cmd,
            "out": str(out), "adapter": str(out / name)}
    tmp = RUN_META.with_suffix(".json.tmp")
    try:
        RUN_META.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(meta, ensure_ascii=False, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, RUN_META)
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        # Без meta процесс нельзя остановить из UI — гасим его сразу.
        try:
            if _WINDOWS:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, timeout=10)
            else:
                os.killpg(proc.pid, 15)
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return {"error": f"не удалось сохранить состояние обучения: {exc}",
                "code": "ev.trainStartFailed", "vars": {"error": str(exc)}}
    return {"started": True, **meta, "dataset": counts}


def stop() -> dict[str, Any]:
    with _START_LOCK:
        return _stop()


def _stop() -> dict[str, Any]:
    meta = _meta()
    pid = _meta_pid(meta)
    if pid and _alive(pid):
        try:
            if _WINDOWS:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, text=True, timeout=10)
            else:
                os.killpg(pid, 15)
        except (OSError, subprocess.SubprocessError):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        for _ in range(20):
            if not _alive(pid):
                return {"stopped": True, "pid": pid}
            time.sleep(0.1)
        return {"stopped": False, "pid": pid,
                "error": f"процесс {pid} не завершился",
                "code": "ev.trainStopFailed", "vars": {"pid": pid}}
    return {"stopped": False}


def _meta() -> dict[str, Any]:
    if RUN_META.exists():
        try:
            data = json.loads(RUN_META.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, OSError, RecursionError):
            pass
    return {}


def _meta_pid(meta: dict[str, Any]) -> int:
    raw = meta.get("pid")
    if isinstance(raw, bool):
        return 0
    try:
        pid = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    return pid if 0 < pid <= 2_147_483_647 else 0


def status() -> dict[str, Any]:
    meta = _meta()
    pid = _meta_pid(meta)
    steps = total = 0
    loss = None
    per_step = 0.0
    eta = 0.0
    last_losses: list[float] = []
    steps, total, samples, last_losses = _progress()
    if last_losses:
        loss = last_losses[-1]
    if samples:
        window = samples[-11:]
        if len(window) >= 2 and window[-1][1] > window[0][1]:
            per_step = (window[-1][1] - window[0][1]) / max(1, window[-1][0] - window[0][0])
        if per_step and total:
            eta = (total - steps) * per_step
    running = bool(pid) and _alive(pid)
    return {
        "running": running,
        "pid": pid,
        "steps": steps,
        "total": total,
        "percent": round(min(100.0, 100 * steps / total), 2) if total else 0.0,
        "loss": loss,
        "loss_series": last_losses[-120:],
        "per_step_s": round(per_step, 1),
        "eta_s": int(max(0.0, eta)),
        "run_name": meta.get("run_name"),
        "adapter": meta.get("adapter"),
        "started": meta.get("started"),
        "log": str(RUN_LOG),
    }


def _hms(value: str) -> float:
    try:
        parts = [int(p) for p in value.split(":")]
    except (ValueError, OverflowError):
        return 0.0
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]
