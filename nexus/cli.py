"""Разбор аргументов запуска: порт, обновление, окно."""

from __future__ import annotations

DEFAULT_PORT = 8848


class PortError(ValueError):
    pass


def port_from_args(args: list[str], default: int = DEFAULT_PORT) -> int:
    """--port 8850, --port=8850 или голый номер. Ошибка не прячется в 8848."""
    raw: str | None = None
    i = 0
    while i < len(args):
        item = args[i]
        if item == "--port":
            if i + 1 >= len(args):
                raise PortError("после --port нужен номер")
            raw = args[i + 1]
            i += 2
            continue
        if item.startswith("--port="):
            raw = item.split("=", 1)[1]
        i += 1
    if raw is None:
        raw = next((item for item in args if item.isdigit()), None)
    if raw is None:
        return default
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise PortError(f"некорректный порт: {raw!r}") from exc
    if not 1 <= port <= 65535:
        raise PortError(f"порт вне диапазона 1..65535: {port}")
    return port
