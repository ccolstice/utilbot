"""Shared command grammar and text effects for private and group Secretary modes."""

from __future__ import annotations

import re
import unicodedata


COMMAND_RE = re.compile(r"^\.(mute|unmute|typing|type|del|spam|hack|flip|tiny)(?:\s+([\s\S]*))?$", re.IGNORECASE)
DURATION_RE = re.compile(r"^(\d+)(s|sec|сек|m|min|мин|h|час|d|д)?$", re.IGNORECASE)
TYPE_CHARACTER_INTERVAL = 0.12
TYPE_GRAPHEMES_PER_UPDATE = 3
GROUP_TYPE_INTERVAL = 0.3
GROUP_TYPE_GRAPHEMES_PER_UPDATE = 60

FLIP_MAP = str.maketrans({
    **dict(zip("abcdefghijklmnopqrstuvwxyz", "ɐqɔpǝɟƃɥᴉɾʞןɯuodbɹsʇnʌʍxʎz")),
    **dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "∀𐐒ƆᗡƎℲפHIſꓘ˥WNOԀΌᴚS⊥∩ΛMX⅄Z")),
    **dict(zip("0123456789", "0ƖᄅƐㄣϛ9ㄥ86")),
    **{chr(codepoint): chr(codepoint) for codepoint in range(0x0400, 0x0530)},
    **{"!": "¡", "?": "¿", ".": "˙", ",": "'", "'": ",", "(": ")", ")": "(",
       "[": "]", "]": "[", "{": "}", "}": "{", "<": ">", ">": "<", "_": "‾", "&": "⅋", ";": "؛"},
})
TINY_MAP = str.maketrans({
    **dict(zip("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ")),
    **dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")),
})
TINY_CYRILLIC_MAP = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "ʺ", "ы": "y", "ь": "ʹ", "э": "e", "ю": "yu", "я": "ya",
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "Yo",
    "Ж": "Zh", "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M",
    "Н": "N", "О": "O", "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U",
    "Ф": "F", "Х": "H", "Ц": "Ts", "Ч": "Ch", "Ш": "Sh", "Щ": "Shch",
    "Ъ": "ʺ", "Ы": "Y", "Ь": "ʹ", "Э": "E", "Ю": "Yu", "Я": "Ya",
})


def parse_duration(raw: str) -> int | None:
    match = DURATION_RE.fullmatch((raw or "").strip().lower())
    if not match:
        return None
    amount = int(match.group(1))
    if amount <= 0:
        return None
    unit = match.group(2) or "s"
    multiplier = 60 if unit in {"m", "min", "мин"} else 3600 if unit in {"h", "час"} else 86400 if unit in {"d", "д"} else 1
    return amount * multiplier


def graphemes(text: str) -> list[str]:
    """Split combining marks, emoji modifiers, joiners, and flags as clusters."""
    result: list[str] = []
    regional_count = 0
    for char in text:
        codepoint = ord(char)
        is_regional = 0x1F1E6 <= codepoint <= 0x1F1FF
        attaches = bool(result) and (
            unicodedata.category(char).startswith("M")
            or 0xFE00 <= codepoint <= 0xFE0F
            or 0xE0100 <= codepoint <= 0xE01EF
            or 0x1F3FB <= codepoint <= 0x1F3FF
            or char == "\u200d"
            or result[-1].endswith("\u200d")
            or (is_regional and regional_count % 2 == 1)
        )
        if attaches:
            result[-1] += char
        else:
            result.append(char)
        regional_count = regional_count + 1 if is_regional else 0
    return result
