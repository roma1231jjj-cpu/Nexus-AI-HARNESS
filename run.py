"""Запуск демона Nexus-AI-HARNESS."""

import sys

if __name__ == "__main__":
    args = [a for a in sys.argv[1:]]
    if "--update" in args or "--check-update" in args:
        # обновление до импорта демона: App() на импорте поднимает конфиг,
        # MCP-процессы и сеть, а «обновить и выйти» этого не требует
        from nexus import update

        if "--update" in args:
            result = update.apply()
            print(result.get("output") or result.get("reason") or "")
            raise SystemExit(0 if result.get("ok") else 1)
        print(update.check(force=True))
        raise SystemExit(0)
    from nexus.cli import PortError, port_from_args
    from app_main import prepare

    try:
        port = port_from_args(args)
    except PortError as exc:
        print(f"Nexus-AI-HARNESS: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    prepare()
    # Импорт демона поднимает App (конфиг, MCP, хуки): только после проверки порта.
    from nexus.daemon import serve
    try:
        serve(port=port)
    except OSError as exc:
        print(f"Nexus-AI-HARNESS: не удалось занять порт {port}: {exc}",
              file=sys.stderr)
        raise SystemExit(2) from exc
