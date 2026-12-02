"""LLM access with honest accounting.

Agents always build the real prompt. With ANTHROPIC_API_KEY set, Claude
answers and the provider's usage numbers are recorded. Without a key, the
agent's deterministic fallback produces the answer and tokens are counted
from the exact prompt and output text with mekokit.tokens (labelled
"estimated" everywhere they are shown).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Callable

from . import tokens
from .config import Settings


@dataclass
class Completion:
    text: str
    data: dict | None
    tokens_in: int
    tokens_out: int
    model: str
    estimated: bool
    seconds: float = 0.0  # measured model latency with a key; otherwise estimated (see est_seconds)


# Latency estimate used only when no model is called: time to first token plus
# input processing plus output generation, in line with published Claude Sonnet throughput.
EST_TTFT_S, EST_IN_TPS, EST_OUT_TPS = 0.6, 5000, 60


def est_seconds(tokens_in: int, tokens_out: int) -> float:
    return round(EST_TTFT_S + tokens_in / EST_IN_TPS + tokens_out / EST_OUT_TPS, 2)


log = logging.getLogger("mekokit.llm")


class LLM:
    def __init__(self, settings: Settings):
        self.s = settings
        self.enabled = settings.use_llm and os.getenv("LLM_DRY_RUN", "") != "1"  # dry run: count only, never generate
        self._client = None
        if self.enabled:
            import anthropic

            self._client = anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=5)
        self._thinking_off: dict | None = {"type": "between_tools"}  # how this API turns thinking off for the 5.5 models
        self._counter = None
        self.exact_counts = 0  # prompts counted exactly in a dry run
        self.calls = 0       # real model calls that succeeded
        self.fallbacks = 0   # calls that fell back to the deterministic text (no key, or the model failed)
        self.errors: list[str] = []
        if self.enabled:
            import atexit
            atexit.register(self._report)

    def _report(self) -> None:
        print(f"llm: {self.s.model} · {self.calls} model calls · {self.fallbacks} fallbacks"
              + (f" · first errors: {self.errors[:3]}" if self.errors else ""), flush=True)

    def _count_exact(self, system: str, prompt: str) -> int | None:
        """LLM_DRY_RUN=1 with an API key: count the prompt with messages.count_tokens (exact, free, no generation)."""
        if os.getenv("LLM_DRY_RUN", "") != "1" or not self.s.anthropic_api_key:
            return None
        try:
            if self._counter is None:
                import anthropic
                self._counter = anthropic.Anthropic(api_key=self.s.anthropic_api_key, max_retries=5)
            r = self._counter.messages.count_tokens(model=self.s.model, system=system or " ",
                                                   messages=[{"role": "user", "content": prompt or " "}])
            self.exact_counts += 1
            return int(r.input_tokens)
        except Exception as e:
            if len(self.errors) < 20:
                self.errors.append(f"count_tokens: {type(e).__name__}: {str(e)[:120]}")
            return None

    def _create(self, system: str, prompt: str, max_tokens: int):
        """One Messages API call. Agent turns here are short and structured, so extended thinking is off unless
        LLM_THINKING=1 (models that think by default would otherwise spend a small budget before answering)."""
        kw = dict(model=self.s.model, max_tokens=max_tokens, system=system, messages=[{"role": "user", "content": prompt}])
        if os.getenv("LLM_THINKING", "") != "1" and self._thinking_off is not None:
            try:
                return self._client.messages.create(**kw, thinking=self._thinking_off)
            except Exception as e:  # this model takes no such setting: stop sending it
                if "thinking" not in str(e):
                    raise
                self._thinking_off = None
        return self._client.messages.create(**kw)

    @property
    def label(self) -> str:
        if self.enabled:
            return self.s.model
        if os.getenv("LLM_DRY_RUN", "") == "1" and self.s.anthropic_api_key:
            return f"deterministic agents; prompts counted exactly for {self.s.model} (dry run)"
        return "deterministic (no LLM key)"

    def complete(self, system: str, prompt: str, fallback: Callable[[], str], *, want_json: bool = False,
                 max_tokens: int = 800) -> Completion:
        if self.enabled:
            try:
                t0 = time.perf_counter()
                msg = self._create(system, prompt, max_tokens)
                text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
                if not text.strip() and msg.stop_reason == "max_tokens":  # budget spent before any answer: once more, bigger
                    msg = self._create(system, prompt, max_tokens * 4)
                    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
                if not text.strip():
                    raise RuntimeError(f"empty reply (stop_reason={msg.stop_reason})")
                data = _json(text) if want_json else None
                if not want_json or data is not None:
                    self.calls += 1
                    return Completion(text, data, msg.usage.input_tokens, msg.usage.output_tokens, self.s.model, False,
                                      round(time.perf_counter() - t0, 2))
                reason = "model reply was not valid JSON"
            except Exception as e:  # model unavailable: fall back, but say so (never silently)
                reason = f"{type(e).__name__}: {str(e)[:160]}"
            self.fallbacks += 1
            if len(self.errors) < 20:
                self.errors.append(reason)
            log.warning("LLM fallback to deterministic text: %s", reason)
            text = fallback()
            tin, tout = tokens.count(system) + tokens.count(prompt), tokens.count(text)
            return Completion(text, _json(text) if want_json else None, tin, tout, f"deterministic (fallback: {reason[:60]})",
                              True, est_seconds(tin, tout))
        self.fallbacks += 1
        text = fallback()
        tin, tout = tokens.count(system) + tokens.count(prompt), tokens.count(text)
        exact = self._count_exact(system, prompt)
        if exact is not None:  # dry run: input tokens counted exactly by Anthropic's tokenizer, nothing generated
            return Completion(text, _json(text) if want_json else None, exact, tout, "deterministic (exact input tokens)", True,
                              est_seconds(exact, tout))
        return Completion(text, _json(text) if want_json else None, tin, tout, "deterministic", True,
                          est_seconds(tin, tout))


def _json(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
