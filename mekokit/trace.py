"""Decision traces: one Meko conversation per case.

Every agent turn, retrieval, memory write, tool call and access denial is a
message on the case conversation, with timing and token counts. Traces live
in a dedicated datapack, and each message keeps its payload in `output`
with a short label as `input`: hosted Meko auto-extracts memories from
stored turns, and keeping traces apart stops that from polluting the
datapacks agents search.

A local SQLite mirror serves the dashboard quickly; replay and audit read
the trace back from Meko itself.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .meko import Meko, MekoError


class Tracer:
    def __init__(self, meko: Meko, app: str, data_dir: str):
        # "case" (default): one Meko message per decision holding every step, in order.
        # "step": one Meko message per step. Hosted Meko's free tier caps
        # conversation_add_message at 1,000 lifetime calls, so "case" is the default.
        import os
        self.mode = os.getenv("MEKO_TRACE_MODE", "case")
        self.open: dict[str, "Case"] = {}
        self.meko = meko
        self.app = app
        self.owner = f"{app}:orchestrator"
        self.dp = meko.s.trace_datapack
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(Path(data_dir) / f"{app}_traces.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.executescript(
            """CREATE TABLE IF NOT EXISTS cases(id TEXT PRIMARY KEY, key TEXT, title TEXT, created REAL, status TEXT);
               CREATE TABLE IF NOT EXISTS steps(case_id TEXT, n INTEGER, agent TEXT, kind TEXT, label TEXT,
                 input TEXT, output TEXT, reasoning TEXT, ms REAL, tokens_in INTEGER, tokens_out INTEGER, created REAL,
                 PRIMARY KEY(case_id, n));
               CREATE TABLE IF NOT EXISTS artifacts(case_id TEXT, filename TEXT, hash TEXT, verified INTEGER);""")

    def case(self, key: str, title: str) -> "Case":
        cid = self.meko.retry(lambda: self.meko.conversation_create(self.owner, f"[{self.app}] {title}", self.dp))
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO cases VALUES(?,?,?,?,?)", (cid, key, title, time.time(), "open"))
            self.db.commit()
        c = Case(self, cid, key, title)
        self.open[cid] = c
        return c

    def flush_all(self) -> None:
        for c in list(self.open.values()):
            c.flush()

    def resume(self, case_id: str) -> "Case":
        """Continue writing to an existing trace (after a failure)."""
        row = self.db.execute("SELECT key, title FROM cases WHERE id=?", (case_id,)).fetchone()
        n = self.db.execute("SELECT COUNT(*) FROM steps WHERE case_id=?", (case_id,)).fetchone()[0] or len(self.from_meko(case_id))
        c = Case(self, case_id, row["key"] if row else case_id, row["title"] if row else "")
        c.n = n
        c.flushed = n
        self.open[case_id] = c
        return c

    def find(self, key: str) -> str | None:
        r = self.db.execute("SELECT id FROM cases WHERE key=? ORDER BY created DESC LIMIT 1", (key,)).fetchone()
        return r["id"] if r else None

    def steps(self, case_id: str) -> list[dict]:
        rows = self.db.execute("SELECT * FROM steps WHERE case_id=? ORDER BY n", (case_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in ("input", "output"):
                try:
                    d[k] = json.loads(d[k])
                except (json.JSONDecodeError, TypeError):
                    pass
            out.append(d)
        return out

    def artifacts(self, case_id: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM artifacts WHERE case_id=?", (case_id,))]

    def from_meko(self, case_id: str) -> list[dict]:
        """The trace exactly as Meko stores it, parsed back into steps (works for
        one-message-per-case and one-message-per-step traces)."""
        # conversation_add_message is accepted asynchronously on hosted Meko: wait until Meko
        # holds as many steps as were written (local mirror count), up to ~30 seconds
        want = self.db.execute("SELECT COUNT(*) FROM steps WHERE case_id=?", (case_id,)).fetchone()[0]
        for attempt in range(16):
            got = self.meko.conversation_get(case_id, self.owner, self.dp)
            steps = self._parse(got)
            if len(steps) >= want or self.meko.mode == "local":
                return steps
            time.sleep(2)
        return steps

    @staticmethod
    def _parse(got: dict) -> list[dict]:
        steps = []
        for m in got.get("messages", []):
            out = m.get("output")
            if isinstance(out, str):
                try:
                    out = json.loads(out)
                except json.JSONDecodeError:
                    out = {"raw": out}
            if isinstance(out, dict) and isinstance(out.get("steps"), list):
                steps += [{**st, "meko_input": m.get("input")} for st in out["steps"]]
            else:
                steps.append({**(out if isinstance(out, dict) else {}), "meko_input": m.get("input"), "reasoning": m.get("reasoning")})
        return sorted(steps, key=lambda x: x.get("step", 0))

    def reset(self) -> None:
        with self.lock:
            self.db.executescript("DELETE FROM cases; DELETE FROM steps; DELETE FROM artifacts;")


class Case:
    def __init__(self, tracer: Tracer, cid: str, key: str, title: str):
        self.t = tracer
        self.id = cid
        self.key = key
        self.title = title
        self.n = 0
        self.flushed = 0
        self.buffer: list[dict] = []
        self._lock = threading.Lock()

    def step(self, agent: str, label: str, input: Any, output: Any, reasoning: str = "", *, kind: str = "agent",
             ms: float | None = None, tokens_in: int = 0, tokens_out: int = 0, model: str = "") -> int:
        with self._lock:
            n = self.n
            self.n += 1
        t = self.t
        enc = lambda v: v if isinstance(v, str) else json.dumps(v, default=str)  # noqa: E731
        with t.lock:
            t.db.execute("INSERT OR REPLACE INTO steps VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (self.id, n, agent, kind, label, enc(input), enc(output), reasoning, ms or 0,
                          tokens_in, tokens_out, time.time()))
            t.db.commit()
        rec = {"step": n, "agent": f"{t.app}:{agent}", "kind": kind, "label": label, "input": input, "output": output,
               "reasoning": f"[agent={t.app}:{agent} kind={kind} step={n}] {reasoning}"[:1500], "ms": round(ms or 0, 1),
               "tokens_in": tokens_in, "tokens_out": tokens_out}
        if t.mode == "step":
            bland = f"{t.app} trace · step {n} · {agent} · {kind}"
            t.meko.submit(lambda: t.meko.add_message(self.id, t.owner, t.dp, bland, json.dumps(rec, default=str), rec["reasoning"],
                                                       seed=f"{self.id}:{n}"), f"trace {self.id[:8]}#{n}")
        else:
            with self._lock:
                self.buffer.append(rec)
        if tokens_in or tokens_out:
            t.meko.track_tokens(self.id, f"{agent}.{kind}", tokens_in, tokens_out, model or "estimated", t.dp)
        return n

    def artifact(self, filename: str, content: bytes, content_type: str = "text/markdown") -> None:
        t = self.t

        def job() -> None:
            res = t.meko.artifact_put(filename, content, content_type, self.id, t.owner, t.dp)
            with t.lock:
                t.db.execute("INSERT INTO artifacts VALUES(?,?,?,?)",
                             (self.id, filename, res.get("content_hash"), int(bool(res.get("verified")))))
                t.db.commit()
        t.meko.submit(job, f"artifact {filename}")

    def flush(self) -> None:
        """Write buffered steps as one Meko message (input = a short label, output = all steps)."""
        t = self.t
        with self._lock:
            batch, self.buffer = self.buffer, []
        if not batch:
            return
        first, last = batch[0]["step"], batch[-1]["step"]
        agents = sorted({b["agent"].split(":")[-1] for b in batch})
        label = f"{t.app} trace · steps {first}-{last} · {', '.join(agents)}"
        summary = " | ".join(b["reasoning"].split("] ", 1)[-1][:120] for b in batch)[:1500]
        payload = json.dumps({"steps": batch}, default=str)
        t.meko.submit(lambda: t.meko.add_message(self.id, t.owner, t.dp, label, payload, summary, seed=f"{self.id}:{first}-{last}"),
                      f"trace {self.id[:8]} steps {first}-{last}")

    def close(self, status: str = "done") -> None:
        self.flush()
        self.t.open.pop(self.id, None)
        with self.t.lock:
            self.t.db.execute("UPDATE cases SET status=? WHERE id=?", (status, self.id))
            self.t.db.commit()


def timed(fn, *a, **kw):
    t0 = time.perf_counter()
    out = fn(*a, **kw)
    return out, (time.perf_counter() - t0) * 1000


__all__ = ["Tracer", "Case", "timed", "MekoError"]
