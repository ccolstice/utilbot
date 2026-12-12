"""Keep code snippets out of human-readable archive copies and memory notes."""

from __future__ import annotations

import re


_CODE_LINE_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"^\s*(?:from\s+\S+\s+import\b|import\s+\S+)",
    r"^\s*(?:async\s+)?(?:def|class|function)\s+\w+",
    r"^\s*(?:const|let|var)\s+[$\w]+\s*=",
    r"^\s*(?:SELECT|INSERT|UPDATE|DELETE|CREATE\s+(?:TABLE|INDEX)|ALTER\s+TABLE|DROP\s+TABLE)\b",
    r"^\s*(?:if|elif|else\s+if|for|while|switch|catch)\s*[(:]",
    r"^\s*(?:return|yield|raise|throw)\b|^\s*(?:try|except)\s*:",
    r"^\s*(?:git|python|pip|npm|docker|curl|wget|sqlite3|turso)\s+",
    r"^\s*(?:[A-Za-z]:[\\/]|\.{1,2}[\\/])\S+\.(?:py|js|ts|jsx|tsx|json|ya?ml|toml|sql|log|sh|bat|ps1)\s*$",
    r"^\s*\S+\.(?:py|js|ts|jsx|tsx|json|ya?ml|toml|sql|log|sh|bat|ps1)\s*$",
    r"^\s*(?:#!|#include\b|//|/\*|\*/)",
    r"^\s*[\w$.-]+\s*=\s*.+(?:;\s*)?$",
    r"^\s*[\w$]+\.[\w$]+\([^)]*\)\s*;?\s*$",
    r"^\s*</?[A-Za-z][^>]*>\s*$",
    r"^\s*\{\s*[\"']\w+[\"']\s*:",
    r"^\s*[{}\[\]();,]+\s*$",
))
_FENCE_PATTERN = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_PATTERN = re.compile(r"(`+)(.*?)\1")


def remove_code_lines(text: str | None) -> tuple[str, bool]:
    """Remove fenced blocks and recognizable standalone code/command lines."""
    kept: list[str] = []
    fence: str | None = None
    removed = False
    for raw_line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        fence_match = _FENCE_PATTERN.match(raw_line)
        if fence is not None:
            removed = True
            if fence_match and fence_match.group(1)[0] == fence[0]:
                fence = None
            continue
        if fence_match:
            fence = fence_match.group(1)
            removed = True
            continue
        line = _INLINE_CODE_PATTERN.sub("", raw_line).rstrip()
        if line != raw_line.rstrip():
            removed = True
        if any(pattern.search(line) for pattern in _CODE_LINE_PATTERNS):
            removed = True
            continue
        kept.append(line)

    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    normalized: list[str] = []
    for line in kept:
        if line.strip() or not normalized or normalized[-1].strip():
            normalized.append(line)
    return "\n".join(normalized).strip(), removed
