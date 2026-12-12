"""Parsing and defaults for owner-configured automatic reaction emoji."""

from __future__ import annotations


DEFAULT_TARGET_REACTIONS = ("💩", "💊", "💀", "🤮")
DEFAULT_OWNER_REACTIONS = ("🥰", "😍", "😘", "💖", "💕", "🫶", "✨")


def _is_emoji_base(char: str) -> bool:
    code = ord(char)
    return (
        0x1F000 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0x2300 <= code <= 0x23FF
        or code in {0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x3030, 0x303D, 0x3297, 0x3299}
        or char in "#*"
    )


def parse_reaction_emoji_list(value: str) -> tuple[str, ...]:
    """Accept emoji on separate lines or pasted directly together; reject prose/commas."""
    source = (value or "").strip()
    if not source or "," in source:
        raise ValueError("Пришли только эмодзи: по одному в строке или просто подряд, без запятых.")

    result: list[str] = []
    index = 0
    while index < len(source):
        if source[index].isspace():
            index += 1
            continue
        start = index

        def consume_component(position: int) -> int:
            if position >= len(source):
                raise ValueError("В списке встретился текст или символ, который не распознан как эмодзи.")
            if source[position] in "#*0123456789":
                keycap_end = position + 1
                if keycap_end < len(source) and ord(source[keycap_end]) == 0xFE0F:
                    keycap_end += 1
                if keycap_end >= len(source) or ord(source[keycap_end]) != 0x20E3:
                    raise ValueError("Цифры принимаются только в формате эмодзи-клавиши, например 1️⃣.")
                return keycap_end + 1
            if not _is_emoji_base(source[position]):
                raise ValueError("В списке встретился текст или символ, который не распознан как эмодзи.")
            base = ord(source[position])
            position += 1
            if 0x1F1E6 <= base <= 0x1F1FF and position < len(source) and 0x1F1E6 <= ord(source[position]) <= 0x1F1FF:
                position += 1
            while position < len(source) and ord(source[position]) in {0xFE0E, 0xFE0F}:
                position += 1
            if position < len(source) and 0x1F3FB <= ord(source[position]) <= 0x1F3FF:
                position += 1
            if position < len(source) and ord(source[position]) == 0x20E3:
                position += 1
            return position

        index = consume_component(index)
        while index < len(source) and ord(source[index]) == 0x200D:
            index = consume_component(index + 1)
        while index < len(source) and 0xE0020 <= ord(source[index]) <= 0xE007F:
            index += 1
        result.append(source[start:index])
        if len(result) > 20:
            raise ValueError("Можно указать не больше 20 эмодзи.")

    if not result:
        raise ValueError("Список эмодзи пуст.")
    return tuple(dict.fromkeys(result))
