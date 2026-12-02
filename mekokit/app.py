"""Base class every glassbox app implements, plus the shared context."""
from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass
from typing import Any

from .config import Settings
from .llm import LLM
from .meko import Meko
from .trace import Tracer


@dataclass
class Ctx:
    s: Settings
    meko: Meko
    tracer: Tracer
    llm: LLM

    @classmethod
    def build(cls, app: str, settings: Settings | None = None) -> "Ctx":
        s = settings or Settings()
        meko = Meko(s)
        return cls(s, meko, Tracer(meko, app, s.data_dir), LLM(s))


def trusted(mem: dict, kinds: set[str], authors: set[str] | None = None, headers: dict[str, str] | None = None) -> str | None:
    """Kind of a memory if it is one of *our* records, else None.

    Hosted Meko auto-extracts memories from stored turns; those can quote our
    headers and identifiers, so a memory counts only if it carries our
    metadata kind, or was written by one of our agents and *starts* with a
    known header.
    """
    k = (mem.get("metadata") or {}).get("kind")
    if k in kinds:
        return k
    if authors is not None and mem.get("agent_id") not in authors:
        return None
    text = (mem.get("memory") or "").lstrip()
    for kind, header in (headers or {}).items():
        if kind in kinds and text.upper().startswith(header.upper()):
            return kind
    return None


class App:
    """Subclass and fill in. Long actions run on a worker thread; the UI polls."""

    slug = "app"
    name = "App"
    theme = ""
    tagline = ""
    steps: list[dict] = []          # [{"id","label","sub"}] global actions, in demo order
    metric_columns: list[str] = []  # e.g. ["Cycle 1", "Cycle 2"]

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self.meko = ctx.meko
        self.tracer = ctx.tracer
        self.llm = ctx.llm
        self.status: dict[str, Any] = {"state": "idle", "label": "", "done": 0, "total": 0}
        self._busy = threading.Lock()

    # -- to implement ----------------------------------------------------------
    def setup(self) -> None: ...
    def reset(self) -> None: ...
    def metrics(self) -> list[dict]: return []            # [{"label", "values": {col: v}, "better": "lower|higher"}]
    def items(self) -> list[dict]: return []              # [{"id","title","subtitle","badge","tone","group"}]
    def item(self, item_id: str) -> dict: return {}       # detail; may include "case_id"
    def memory_panels(self) -> list[dict]: return []      # [{"title","datapack","cards":[{"kind","text","by","tags"}]}]
    def action(self, name: str, payload: dict) -> Any:
        fn = getattr(self, f"do_{name}", None)
        if fn is None:
            raise KeyError(name)
        return fn(payload)

    def do_reset(self, payload: dict) -> None:
        self.reset()
        self.tracer.reset()
    def item_action(self, item_id: str, name: str, payload: dict) -> Any: raise KeyError(name)
    def replay(self, item_id: str) -> dict: return {"error": "replay not supported"}

    # -- runner -----------------------------------------------------------------
    def progress(self, label: str, done: int = 0, total: int = 0) -> None:
        self.status.update(state="running", label=label, done=done, total=total)

    def run_bg(self, name: str, payload: dict) -> bool:
        if not self._busy.acquire(blocking=False):
            return False

        def job() -> None:
            try:
                self.status.update(state="running", label=name, done=0, total=0, error="")
                self.action(name, payload)
                self.tracer.flush_all()
                self.status.update(state="draining", label="flushing writes to Meko…")
                self.meko.drain()
                self.status.update(state="idle", label=f"{name} done")
            except Exception as e:
                traceback.print_exc()
                self.status.update(state="idle", label=f"{name} failed", error=str(e)[:300])
            finally:
                self._busy.release()
        threading.Thread(target=job, daemon=True).start()
        return True

    def run(self, name: str, payload: dict | None = None) -> Any:
        """Synchronous run (headless scripts, tests)."""
        out = self.action(name, payload or {})
        self.tracer.flush_all()
        self.meko.drain()
        return out

    def meta(self) -> dict:
        return {"slug": self.slug, "name": self.name, "theme": self.theme, "tagline": self.tagline,
                "steps": self.steps, "metric_columns": self.metric_columns, "llm": self.llm.label}


def now() -> float:
    return time.time()
