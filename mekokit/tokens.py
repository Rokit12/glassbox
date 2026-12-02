"""Token counting.

With an Anthropic key, apps report the provider's own usage numbers. Without
one, prompts are still built exactly as they would be sent and counted with
this estimator: a word/punctuation split calibrated to ~4 characters per
token on English prose, which is close to Claude's tokenizer on mixed text
and code. Reports always say which method produced the numbers.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

_PIECE = re.compile(r"[A-Za-z]+|\d+|[^\sA-Za-z\d]")


def count(text: Any) -> int:
    if not isinstance(text, str):
        text = json.dumps(text, default=str)
    if not text:
        return 0
    pieces = _PIECE.findall(text)
    # long words split into several tokens; digits group ~3 per token
    n = 0
    for p in pieces:
        if p.isalpha():
            n += max(1, math.ceil(len(p) / 6))
        elif p.isdigit():
            n += max(1, math.ceil(len(p) / 3))
        else:
            n += 1
    return n


METHOD = "estimated (word/punctuation split, ~4 chars/token)"
