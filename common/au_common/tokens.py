import math
import re

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)

try:  # Optional exact tokenizer
    import tiktoken  # type: ignore

    _ENC = tiktoken.get_encoding("cl100k_base")
except Exception:  # pragma: no cover - optional dependency
    _ENC = None


def count_tokens(text: str) -> int:
    if not text:
        return 0
    if _ENC is not None:
        return len(_ENC.encode(text))
    # Heuristic: ~1.3 tokens per word-ish unit, never below chars/4.
    words = len(_TOKEN_RE.findall(text))
    return max(math.ceil(words * 1.3), math.ceil(len(text) / 4))


def split_tokens(text: str) -> list[str]:
    """Whitespace-preserving split used for windowed chunking."""
    return re.findall(r"\S+\s*", text)
