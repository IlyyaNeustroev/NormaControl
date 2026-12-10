import re

from app.config.settings import settings

CHARS_PER_TOKEN = 2.2


def max_context_chars(reserve_tokens: int = 2000) -> int:
    budget = max(settings.OLLAMA_NUM_CTX - reserve_tokens, 1000)
    return int(budget * CHARS_PER_TOKEN)


def _hard_split(block: str, max_chars: int) -> list[str]:
    if len(block) <= max_chars:
        return [block]

    pieces, current = [], ""

    for line in block.split("\n"):
        while len(line) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(line[:max_chars])
            line = line[max_chars:]

        if current and len(current) + len(line) + 1 > max_chars:
            pieces.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line

    if current:
        pieces.append(current)

    return pieces


def split_text(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]

    parts, current = [], ""

    for block in re.split(r"\n\s*\n", text):
        for piece in _hard_split(block, max_chars):
            if current and len(current) + len(piece) + 2 > max_chars:
                parts.append(current)
                current = piece
            else:
                current = f"{current}\n\n{piece}" if current else piece

    if current:
        parts.append(current)

    return parts