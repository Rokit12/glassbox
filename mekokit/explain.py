"""Turn a Meko decision trace into a plain-English walkthrough.

Reads the trace back from Meko (conversation_get), not from the app's own
database, so the explanation is exactly what the audit record supports.
"""
from __future__ import annotations

import json
from typing import Any

from .trace import Tracer

KIND_VERB = {"retrieval": "looked up", "memory_write": "saved to shared memory", "tool": "ran a check",
             "human": "a person stepped in", "denied": "was refused access", "agent": "decided", "error": "hit an error", "checkpoint": "saved a checkpoint"}


def _short(v: Any, n: int = 220) -> str:
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    return s if len(s) <= n else s[: n - 1] + "…"


def _found(out: Any) -> list[str]:
    """One readable line per retrieved item."""
    if isinstance(out, dict):
        items = []
        for k, v in out.items():
            if isinstance(v, list) and v:
                items += [f"{k}: {_item(x)}" for x in v[:4]]
            elif v not in (None, [], {}, ""):
                items.append(f"{k}: {_short(v, 120)}")
        return items or ["nothing relevant"]
    if isinstance(out, list):
        return [_item(x) for x in out[:6]] or ["nothing relevant"]
    return [_short(out)]


def _item(x: Any) -> str:
    if isinstance(x, dict):
        who = (x.get("by") or x.get("agent_id") or x.get("from") or "").split(":")[-1]
        text = x.get("text") or x.get("memory") or x.get("title") or json.dumps(x, default=str)
        extra = f" (matched {', '.join(x['matched'])})" if x.get("matched") else ""
        return (f"{who}: " if who else "") + _short(text, 170) + extra
    return _short(x, 170)


def walkthrough(tracer: Tracer, case_id: str, headline: str, outcome: str) -> str:
    steps = tracer.from_meko(case_id)
    agents = []
    for s in steps:
        a = (s.get("agent") or "?").split(":")[-1]
        if a not in agents:
            agents.append(a)
    total_ms = sum(float(s.get("ms") or 0) for s in steps)
    toks = sum(int(s.get("tokens_in") or 0) + int(s.get("tokens_out") or 0) for s in steps)
    lines = [f"## {headline}", "", f"**Outcome:** {outcome}", "",
             f"**Agents involved:** {', '.join(agents)} · **steps:** {len(steps)} · "
             f"**time:** {total_ms / 1000:.1f}s · **LLM tokens:** {toks} · **Meko conversation:** `{case_id}`", "",
             "### What happened, step by step", ""]
    for i, s in enumerate(steps, 1):
        a = (s.get("agent") or "?").split(":")[-1]
        verb = KIND_VERB.get(s.get("kind", "agent"), "acted")
        why = (s.get("reasoning") or "").split("] ", 1)[-1]
        lines.append(f"{i}. **{a}** {verb} — *{s.get('label', '')}*. {why}")
        if s.get("kind") == "retrieval":
            lines += [f"   - {x}" for x in _found(s.get("output"))]
    lines += ["", "### Why this outcome",
              "The final step above lists the evidence the deciding agent used. Every retrieval it relied on appears earlier "
              "in the same trace, so each claim can be checked against the record.", ""]
    return "\n".join(lines)
