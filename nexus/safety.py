"""Единый список разрушительных команд для политики агента и pre_tool-хука."""

from __future__ import annotations

import re

# Регэкспы намеренно проверяют команду целиком, а не отдельные слова:
# иначе «echo format» блокировался, а «rm -rf C:\\Users» проходил.
DANGEROUS: tuple[str, ...] = (
    # удаление корней и рекурсивное удаление на Windows/POSIX
    r"\brm\s+(?:(?:-[a-z-]+\s+)*)(?:[\"']?[a-z]:[\\/]|[\"']?(?:/|~|\$home)\b)",
    r"\brm\s+(?:(?:-[a-z-]+\s+)*)(?:-r|-rf|-fr|--recursive|-recurse)\b",
    r"\b(?:remove-item|ri|erase|rd|rmdir)\b.*(?:-recurse\b|-force\b|/s\b|/q\b)",
    r"\bdel\s+(?:/[a-z]+\s*)+",
    # форматирование и разметка диска — только в начале команды/после разделителя
    r"(?:^|[&|;]\s*|\b(?:cmd(?:\.exe)?\s+/c|start(?:-process)?)\s+)"
    r"(?:(?:/[a-z]+|\"[^\"]*\"|'[^']*')\s+)*[\"']?(?:format|format-volume)\b",
    r"\b(?:diskpart|bcdedit|vssadmin|clear-disk|initialize-disk|remove-partition|remove-volume)\b",
    r"\bcipher\s+/w\b",
    r"\b(?:shutdown|restart-computer|stop-computer)\b",
    # скачивание и немедленный запуск
    r"\b(?:curl|wget|invoke-webrequest|iwr)\b.*\|\s*(?:powershell|pwsh|cmd|bash|sh|iex|invoke-expression)\b",
    r"\b(?:certutil|bitsadmin)\b.*(?:-urlcache|-transfer|https?://)",
    r"\bcertutil\b.*(?:-addstore\b|-enterprise\b|-delstore\b|-exportpfx\b|-verifystore\b)",
    r"\bmshta\b.*(?:https?://|\.hta\b)",
    r"\b(?:rundll32|regsvr32)\b.*https?://",
    r"\b(?:iex|invoke-expression)\b.*(?:downloadstring|invoke-webrequest|iwr)",
    r"\bpowershell(?:\.exe)?\b.*\s-(?:enc|encodedcommand)\b",
    # учётные записи, службы, реестр, права
    r"\bnet\s+localgroup\s+administrators\b.*\/add\b",
    r"\bnet\s+user\b.*\/add\b",
    r"\breg\s+(?:add|delete)\b",
    r"\b(?:schtasks|takeown|icacls)\b",
    r"\bwmic\b.*\bdelete\b",
    r"\b(?:taskkill|stop-process)\b.*\b(?:explorer|lsass|winlogon|csrss)\b",
)


def is_dangerous(command: str) -> bool:
    """True, если команда способна снести систему, аккаунты или данные."""
    if not isinstance(command, str):
        # Нестроковая команда всё равно не выполнится, но политика не должна
        # падать на ней с AttributeError.
        return True
    lowered = command.lower().replace("`", "")
    # DOTALL: перенос строки не должен прятать -Recurse от проверки.
    return any(re.search(pattern, lowered, re.DOTALL) for pattern in DANGEROUS)
