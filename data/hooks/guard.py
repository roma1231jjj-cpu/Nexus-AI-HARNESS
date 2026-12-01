"""pre_tool: блокирует разрушительные команды. Код 2 = отказ, stderr уходит модели."""

import json
import re
import sys
from pathlib import Path

# В исходниках используем общий nexus.safety, но в портабельной сборке рядом
# с exe Python-пакета нет — тогда работает тот же список, продублированный ниже.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from nexus.safety import is_dangerous
except ImportError:
    FALLBACK = (
        r"\brm\s+(?:(?:-[a-z-]+\s+)*)(?:[\"']?[a-z]:[\\/]|[\"']?(?:/|~|\$home)\b)",
        r"\brm\s+(?:(?:-[a-z-]+\s+)*)(?:-r|-rf|-fr|--recursive|-recurse)\b",
        r"\b(?:remove-item|ri|erase|rd|rmdir)\b.*(?:-recurse\b|-force\b|/s\b|/q\b)",
        r"\bdel\s+(?:/[a-z]+\s*)+",
        r"(?:^|[&|;]\s*|\b(?:cmd(?:\.exe)?\s+/c|start(?:-process)?)\s+)"
        r"(?:(?:/[a-z]+|\"[^\"]*\"|'[^']*')\s+)*[\"']?(?:format|format-volume)\b",
        r"\b(?:diskpart|bcdedit|vssadmin|clear-disk|initialize-disk|remove-partition|remove-volume)\b",
        r"\bcipher\s+/w\b",
        r"\b(?:shutdown|restart-computer|stop-computer)\b",
        r"\b(?:curl|wget|invoke-webrequest|iwr)\b.*\|\s*(?:powershell|pwsh|cmd|bash|sh|iex|invoke-expression)\b",
        r"\b(?:certutil|bitsadmin)\b.*(?:-urlcache|-transfer|https?://)",
        r"\bcertutil\b.*(?:-addstore\b|-enterprise\b|-delstore\b|-exportpfx\b|-verifystore\b)",
        r"\bmshta\b.*(?:https?://|\.hta\b)",
        r"\b(?:rundll32|regsvr32)\b.*https?://",
        r"\b(?:iex|invoke-expression)\b.*(?:downloadstring|invoke-webrequest|iwr)",
        r"\bpowershell(?:\.exe)?\b.*\s-(?:enc|encodedcommand)\b",
        r"\bnet\s+localgroup\s+administrators\b.*\/add\b",
        r"\bnet\s+user\b.*\/add\b",
        r"\breg\s+(?:add|delete)\b",
        r"\b(?:schtasks|takeown|icacls)\b",
        r"\bwmic\b.*\bdelete\b",
        r"\b(?:taskkill|stop-process)\b.*\b(?:explorer|lsass|winlogon|csrss)\b",
    )

    def is_dangerous(command: str) -> bool:
        lowered = (command or "").lower().replace("`", "")
        return any(re.search(pattern, lowered, re.DOTALL) for pattern in FALLBACK)

payload = json.load(sys.stdin)
tool = payload.get("tool", "")
args = payload.get("args") or {}
command = str(args.get("command", ""))

if tool == "shell" and is_dangerous(command):
    print(f"нельзя выполнять разрушительную команду: {command[:80]}", file=sys.stderr)
    sys.exit(2)
print("ok")
