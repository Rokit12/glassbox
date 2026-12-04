"""In-process stand-in for the hosted Meko MCP server (shapes verified live, Nov 2026).

Implements the subset of Meko tools Tripwire uses, with the same argument
names and response shapes documented in yugabyte/meko-skills
(tools-cookbook.md). It exists so the project runs end-to-end before a Meko
key is available and so tests are hermetic. Set MEKO_API_KEY to switch to the
real service; nothing else changes.

Retrieval is a small hybrid scorer (hashed TF cosine + exact-token boost for
identifiers like device ids), standing in for Meko's pgvector + keyword +
entity hybrid search.
"""
from __future__ import annotations

import os

import base64
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.:\-]*[a-z0-9]|[a-z0-9]")
STOP = set("a an and are as at be by for from has have in is it of on or that the this to was were with".split())


def tokenize(text: str) -> list[str]:
    toks = [t for t in TOKEN_RE.findall(text.lower()) if t not in STOP]
    out = list(toks)
    for t in toks:  # split compound ids so "ip:10.2.3.4" also matches "10.2.3"
        parts = re.split(r"[_.:\-]", t)
        if len(parts) > 1:
            out.extend(p for p in parts if p and p not in STOP)
    return out


def est_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _vec(text: str) -> Counter:
    return Counter(tokenize(text))


def _cos(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0) for k, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


def _is_identifier(tok: str) -> bool:
    return any(c.isdigit() for c in tok) and len(tok) >= 4


def _score(query: str, text: str) -> tuple[float, float]:
    qv, tv = _vec(query), _vec(text)
    raw = _cos(qv, tv)
    ids = {t for t in qv if _is_identifier(t)}
    hits = sum(1 for t in ids if t in tv)
    boost = min(0.5, 0.18 * hits)  # entity boost, like Meko's hybrid rank
    return raw + boost, raw


def _hex() -> str:
    return uuid.uuid4().hex


class LocalMekoServer:
    MIN_SCORE = 0.08

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.calls: Counter = Counter()
        self._init()

    def _init(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS datapacks(id TEXT PRIMARY KEY, name TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS memories(
              id TEXT PRIMARY KEY, datapack_id TEXT, agent_id TEXT, conversation_id TEXT,
              text TEXT, metadata TEXT, promoted INTEGER DEFAULT 0, created REAL, updated REAL);
            CREATE TABLE IF NOT EXISTS kb_chunks(
              id TEXT PRIMARY KEY, datapack_id TEXT, document_id TEXT, filename TEXT,
              chunk_text TEXT, source TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS conversations(
              id TEXT PRIMARY KEY, datapack_id TEXT, agent_id TEXT, title TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS messages(
              id TEXT PRIMARY KEY, conversation_id TEXT, agent_id TEXT, seq INTEGER,
              input TEXT, output TEXT, reasoning TEXT, seed TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS artifacts(
              content_hash TEXT PRIMARY KEY, artifact_id TEXT, datapack_id TEXT, filename TEXT,
              content_type TEXT, content BLOB, conversation_id TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS acl(principal TEXT, datapack_id TEXT, role TEXT, PRIMARY KEY(principal, datapack_id));
            CREATE TABLE IF NOT EXISTS token_usage(
              id TEXT PRIMARY KEY, conversation_id TEXT, name TEXT, model TEXT,
              input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, created REAL);
            """
        )
        self.db.commit()

    # -- sharing roles (stand-in for Meko's Share > Invite People) ----------
    def grant(self, principal: str, datapack_id: str, role: str) -> None:
        assert role in ROLE_RANK, role
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO acl VALUES(?,?,?)", (principal, datapack_id, role))
            self.db.commit()

    def as_principal(self, principal: str) -> "PrincipalView":
        return PrincipalView(self, principal)

    # -- dispatch ----------------------------------------------------------
    def call_tool(self, name: str, args: dict) -> Any:
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return {"error": "unknown_tool", "detail": name}
        self.calls[name] += 1
        with self.lock:
            try:
                return fn(**args)
            except TypeError as e:
                return {"error": "VALIDATION_ERROR", "detail": str(e)}

    def _dp(self, datapack_id: str | None) -> str:
        if datapack_id:
            return datapack_id
        row = self.db.execute("SELECT id FROM datapacks ORDER BY created LIMIT 1").fetchone()
        if row:
            return row["id"]
        return self.t_datapack_create(name="meko_default_datapack")["datapack_id"]

    @staticmethod
    def _need_conv(conversation_id: str | None) -> dict | None:
        if not conversation_id or not re.fullmatch(r"[0-9a-f\-]{32,36}", conversation_id):
            return {"error": "conversation_id_required"}
        return None

    # -- datapacks ---------------------------------------------------------
    def t_datapack_create(self, name: str, conversation_id: str = "", **_: Any) -> dict:
        dp = str(uuid.uuid4())
        if self.db.execute("SELECT 1 FROM datapacks WHERE name=?", (name,)).fetchone():
            return {"error": "conflict", "detail": "datapack name must be unique"}
        self.db.execute("INSERT INTO datapacks VALUES(?,?,?)", (dp, name, time.time()))
        self.db.commit()
        return {"datapack_id": dp, "name": name}

    def t_datapack_list(self, conversation_id: str = "", **_: Any) -> list:
        return [{"datapack_id": r["id"], "datapack_name": r["name"]}
                for r in self.db.execute("SELECT id, name FROM datapacks ORDER BY created")]

    def t_datapack_search(self, conversation_id: str = "", query: str = "", name: str = "", **_: Any) -> dict:
        if not conversation_id:
            return {"error": "conversation_id_required"}
        rows = self.t_datapack_list()
        if name:
            rows = [r for r in rows if r["datapack_name"] == name]
        elif query:
            rows = [r for r in rows if query.lower() in r["datapack_name"].lower()]
        return {"datapacks": rows, "has_more": False, "next_cursor": "", "total": None}

    def t_datapack_describe(self, datapack_id: str, conversation_id: str = "", **_: Any) -> dict:
        q = lambda sql: self.db.execute(sql, (datapack_id,)).fetchone()[0]  # noqa: E731
        return {
            "id": datapack_id,
            "memory_count": q("SELECT COUNT(*) FROM memories WHERE datapack_id=? AND promoted=0"),
            "collective_memory_count": q("SELECT COUNT(*) FROM memories WHERE datapack_id=? AND promoted=1"),
            "knowledge_chunk_count": q("SELECT COUNT(*) FROM kb_chunks WHERE datapack_id=?"),
            "knowledge_base_file_count": q("SELECT COUNT(DISTINCT document_id) FROM kb_chunks WHERE datapack_id=?"),
        }

    # -- memory ------------------------------------------------------------
    def t_memory_add(self, text: str, conversation_id: str, agent_id: str = "meko_agent",
                     datapack_id: str = "", metadata: Any = None, **_: Any) -> dict:
        if err := self._need_conv(conversation_id):
            return err
        mid = str(uuid.uuid4())
        now = time.time()
        if metadata is not None and not isinstance(metadata, str):
            return {"error": "VALIDATION_ERROR", "detail": "metadata must be a JSON string"}
        meta = metadata or "{}"
        self.db.execute(
            "INSERT INTO memories VALUES(?,?,?,?,?,?,0,?,?)",
            (mid, self._dp(datapack_id), agent_id or "meko_agent", conversation_id, text, meta, now, now),
        )
        self.db.commit()
        return {"results": [{"id": mid, "memory": text, "event": "ADD"}]}

    def _mem_row(self, r: sqlite3.Row, score: float | None = None, raw: float | None = None) -> dict:
        d = {
            "id": r["id"], "memory": r["text"], "agent_id": r["agent_id"],
            "meko_conversation_id": r["conversation_id"], "metadata": json.loads(r["metadata"] or "{}"),
            "created_at": r["created"], "updated_at": r["updated"],
        }
        if score is not None:
            d["score"] = round(score, 4)
            d["raw_similarity_score"] = round(raw or 0, 4)
        return d

    def _search_mem(self, query: str, dp: str, limit: int, floor: float) -> list[dict]:
        rows = self.db.execute("SELECT * FROM memories WHERE datapack_id=? AND promoted=0", (dp,)).fetchall()
        scored = []
        for r in rows:
            s, raw = _score(query, r["text"])
            if s >= floor:
                scored.append((s, raw, r))
        scored.sort(key=lambda x: -x[0])
        return [self._mem_row(r, s, raw) for s, raw, r in scored[:limit]]

    def t_memory_search(self, query: str, conversation_id: str, agent_id: str = "", datapack_id: str = "",
                        limit: int = 10, run_id: str = "", **_: Any) -> dict:
        if err := self._need_conv(conversation_id):
            return err
        res = self._search_mem(query, self._dp(datapack_id), int(limit), self.MIN_SCORE)
        if run_id:
            res = [m for m in res if m["meko_conversation_id"] == run_id]
        return {"results": res}

    def t_memory_get_all(self, conversation_id: str, agent_id: str = "", datapack_id: str = "",
                         page: int = 1, page_size: int = 20, promoted: bool = False, **_: Any) -> dict:
        dp = self._dp(datapack_id)
        total = self.db.execute("SELECT COUNT(*) FROM memories WHERE datapack_id=? AND promoted=?",
                                (dp, int(promoted))).fetchone()[0]
        rows = self.db.execute(
            "SELECT * FROM memories WHERE datapack_id=? AND promoted=? ORDER BY created DESC LIMIT ? OFFSET ?",
            (dp, int(promoted), int(page_size), (int(page) - 1) * int(page_size))).fetchall()
        key = "promoted_memories" if promoted else "memories"  # matches hosted Meko
        return {key: [{"id": r["id"], "data": r["text"], "agent_id": r["agent_id"],
                       "conversation_id": r["conversation_id"], "created_at": r["created"]} for r in rows],
                "total": total, "page": page,
                "page_size": page_size, "total_pages": max(1, math.ceil(total / int(page_size)))}

    def t_memory_get_by_id(self, memory_id: str, conversation_id: str = "", agent_id: str = "", **_: Any) -> dict:
        r = self.db.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return self._mem_row(r) if r else {"error": "not_found"}

    def t_memory_update(self, memory_id: str, text: str, conversation_id: str = "", agent_id: str = "", **_: Any) -> dict:
        r = self.db.execute("SELECT promoted FROM memories WHERE id=?", (memory_id,)).fetchone()
        if not r:
            return {"error": "not_found"}
        if r["promoted"]:
            return {"error": "memory_is_promoted"}
        self.db.execute("UPDATE memories SET text=?, updated=? WHERE id=?", (text, time.time(), memory_id))
        self.db.commit()
        return {"id": memory_id, "memory": text, "event": "UPDATE"}

    def t_memory_delete_by_id(self, memory_id: str, conversation_id: str = "", agent_id: str = "", **_: Any) -> dict:
        n = self.db.execute("DELETE FROM memories WHERE id=? AND promoted=0", (memory_id,)).rowcount
        self.db.commit()
        return {"deleted": bool(n)} if n else {"error": "not_found"}

    def t_memory_promote(self, memory_ids: list[str], conversation_id: str, agent_id: str = "",
                         datapack_id: str = "", **_: Any) -> dict:
        inserted, missing = [], []
        for mid in memory_ids:
            r = self.db.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            if not r:
                missing.append(mid)
                continue
            self.db.execute("UPDATE memories SET promoted=1 WHERE id=?", (mid,))
            self.db.execute("INSERT OR REPLACE INTO kb_chunks VALUES(?,?,?,?,?,?,?)",
                            (mid, r["datapack_id"], f"memory:{mid}", "promoted-memory", r["text"], "memory", time.time()))
            inserted.append(mid)
        self.db.commit()
        return {"inserted_ids": inserted, "updated_ids": [], "not_found_ids": missing}

    # -- knowledge base ----------------------------------------------------
    def t_knowledgebase_search(self, query: str, conversation_id: str, datapack_id: str,
                               agent_id: str = "", limit: int = 10, **_: Any) -> dict:
        if err := self._need_conv(conversation_id):
            return err
        res = self._search_kb(query, datapack_id, int(limit))
        return {"results": res, "count": len(res)}

    def _search_kb(self, query: str, dp: str, limit: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM kb_chunks WHERE datapack_id=?", (dp,)).fetchall()
        scored = []
        for r in rows:
            s, _raw = _score(query, r["chunk_text"])
            if s > 0.05:
                scored.append((s, r))
        scored.sort(key=lambda x: -x[0])
        return [{"id": r["id"], "chunk_text": r["chunk_text"], "document_id": r["document_id"],
                 "filename": r["filename"], "distance": round(1 - s, 4), "match_type": "hybrid"}
                for s, r in scored[:limit]]

    def ingest_document(self, datapack_id: str, filename: str, text: str) -> int:
        """Local equivalent of the Cloud UI 'Add Knowledge' / knowledgebase_upload_document."""
        doc_id = hashlib.sha256(text.encode()).hexdigest()[:16]
        with self.lock:
            self.db.execute("DELETE FROM kb_chunks WHERE datapack_id=? AND filename=?", (datapack_id, filename))
            chunks = _chunk_markdown(text)
            for i, ch in enumerate(chunks):
                self.db.execute("INSERT INTO kb_chunks VALUES(?,?,?,?,?,?,?)",
                                (f"{doc_id}-{i}", datapack_id, doc_id, filename, ch, "upload", time.time()))
            self.db.commit()
        return len(chunks)

    # -- context_search ----------------------------------------------------
    def t_context_search(self, query: str, conversation_id: str, agent_id: str = "", datapack_id: str = "",
                         limit: int = 10, force_source: str = "", **_: Any) -> dict:
        if err := self._need_conv(conversation_id):
            return err
        dp = self._dp(datapack_id)
        mem = self._search_mem(query, dp, int(limit), 0.0) if force_source in ("", "memory") else None
        kb = self._search_kb(query, dp, int(limit)) if force_source in ("", "knowledge_base") else None
        conv = None
        if force_source in ("", "conversation"):
            hits = []
            for r in self.db.execute(
                    "SELECT m.* FROM messages m JOIN conversations c ON c.id=m.conversation_id "
                    "WHERE c.datapack_id=? AND m.conversation_id=? ORDER BY m.created DESC LIMIT 400", (dp, conversation_id)):
                # like hosted Meko: the conversation bucket covers the current conversation only
                s, _ = _score(query, f"{r['input']} {r['output']}")
                if s > 0.15:
                    hits.append((s, r))
            hits.sort(key=lambda x: -x[0])
            conv = {"hits": [{"conversation_id": r["conversation_id"], "agent_id": r["agent_id"],
                              "input": (r["input"] or "")[:400], "output": (r["output"] or "")[:400],
                              "score": round(s, 3)} for s, r in hits[:10]],
                    "thread": []}
        # token_savings: what a "stuff everything into the prompt" agent would have sent
        all_mem = self.db.execute("SELECT COALESCE(SUM(LENGTH(text)),0) FROM memories WHERE datapack_id=?", (dp,)).fetchone()[0]
        all_kb = self.db.execute("SELECT COALESCE(SUM(LENGTH(chunk_text)),0) FROM kb_chunks WHERE datapack_id=?", (dp,)).fetchone()[0]
        total = (all_mem + all_kb) // 4
        sent = sum(est_tokens(m["memory"]) for m in (mem or [])) + sum(est_tokens(k["chunk_text"]) for k in (kb or []))
        res, best = self._sl_run(query, dp, int(limit))
        self._sl_log(query, dp, agent_id, conversation_id, res, best)
        return {"results": {"memory": mem, "knowledge_base": kb, "conversation": conv},
                "token_savings": {"total_tokens": total, "tokens_sent": sent, "tokens_saved": max(0, total - sent)}}

    # -- self-learning (stand-in for hosted Meko's Self-learning tab) ---------------------------
    # Hosted Meko logs every context_search with a band (high / mid / low) and a reason, lists the weak
    # searches as to-dos, and replays one on demand to verify a fix. Same shapes, local scores.
    SL_HIGH, SL_MID = 0.6, 0.3

    def _sl_band(self, best: float | None) -> tuple[str, str]:
        if best is None:
            return "low", "nothing_matched"
        if best >= self.SL_HIGH:
            return "high", ""
        return ("mid", "partial_match") if best >= self.SL_MID else ("low", "weak_match")

    def _sl_run(self, query: str, dp: str, limit: int = 10) -> tuple[list, float | None]:
        mem = self._search_mem(query, dp, int(limit), 0.0) or []
        kb = self._search_kb(query, dp, int(limit)) or []
        res = [{"s": "memory", "id": m["id"], "score": m.get("score", 0), "title": m["memory"][:200], "kind": "memory"} for m in mem]
        res += [{"s": "knowledge_base", "id": k.get("chunk_id", ""), "score": k.get("score", 0), "title": k["chunk_text"][:200], "kind": "chunk"} for k in kb]
        res.sort(key=lambda r: -(r["score"] or 0))
        return res[:limit], (res[0]["score"] if res else None)

    def _sl_log(self, query, dp, agent_id, conversation_id, results, best) -> None:
        band, reason = self._sl_band(best)
        self.db.execute("CREATE TABLE IF NOT EXISTS sl_log(id TEXT PRIMARY KEY, dp TEXT, query TEXT, agent_id TEXT, conversation_id TEXT, "
                        "band TEXT, reason TEXT, best REAL, results TEXT, ts REAL)")
        self.db.execute("INSERT INTO sl_log VALUES(?,?,?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), dp, query, agent_id, conversation_id, band,
                        reason, best, json.dumps(results[:10]), time.time()))
        self.db.commit()

    def _sl_rows(self, dp: str, last: str) -> list:
        self.db.execute("CREATE TABLE IF NOT EXISTS sl_log(id TEXT PRIMARY KEY, dp TEXT, query TEXT, agent_id TEXT, conversation_id TEXT, "
                        "band TEXT, reason TEXT, best REAL, results TEXT, ts REAL)")
        days = int(str(last or "14d").rstrip("d") or 14)
        return self.db.execute("SELECT * FROM sl_log WHERE dp=? AND ts>=? ORDER BY ts DESC", (dp, time.time() - days * 86400)).fetchall()

    def _sl_row(self, r, full: bool = False) -> dict:
        out = {"id": r["id"], "searched_at": r["ts"], "query": r["query"], "band": r["band"], "best_score": r["best"],
               "reason": r["reason"] or None, "category": "coverage" if r["band"] != "high" else None,
               "agent_id": r["agent_id"], "conversation_id": r["conversation_id"],
               "todos": ["add_context"] if r["band"] != "high" else []}
        if full:
            out["results"] = json.loads(r["results"])
        return out

    def t_selflearning_status(self, datapack_id: str = "", last: str = "", conversation_id: str = "", **_: Any) -> dict:
        rows = self._sl_rows(self._dp(datapack_id), last or "14d")
        high = sum(1 for r in rows if r["band"] == "high")
        weak = [r for r in rows if r["band"] != "high"]
        seen, ex = set(), []
        for r in weak:
            if r["query"] not in seen and len(ex) < 3:
                seen.add(r["query"]); ex.append({"log_id": r["id"], "label": r["query"][:80], "detail": r["reason"].replace("_", " "),
                                                 "count": sum(1 for x in weak if x["query"] == r["query"])})
        return {"datapack_id": self._dp(datapack_id),
                "quality": {"pct": round(100 * high / len(rows)) if rows else None, "potential_pct": 100, "searches": len(rows), "high": high},
                "todos": [{"id": "add_context", "group": "improve", "state": "todo" if weak else "done",
                           "title": f"Add context for {len(weak)} searches that found little or nothing", "searches": len(weak),
                           "points": round(100 * len(weak) / len(rows)) if rows else 0,
                           "shortfall": [{"field": "category", "op": "eq", "value": "coverage"}], "examples": ex}]}

    def t_selflearning_query_log(self, datapack_id: str = "", band: str = "low", last: str = "7d", log_id: str = "",
                                 page: int = 1, conversation_id: str = "", **_: Any) -> dict:
        if log_id:
            self._sl_rows(self._dp(datapack_id), "1d")
            r = self.db.execute("SELECT * FROM sl_log WHERE id=?", (log_id,)).fetchone()
            return self._sl_row(r, full=True) if r else {"error": "not_found"}
        want = None if band == "all" else set(band.split(","))
        rows = [r for r in self._sl_rows(self._dp(datapack_id), last) if want is None or r["band"] in want]
        p = max(1, int(page))
        return {"rows": [self._sl_row(r) for r in rows[(p - 1) * 10:p * 10]], "page": p, "has_more": len(rows) > p * 10}

    def t_selflearning_shortfalls(self, todo_id: str, datapack_id: str = "", last: str = "", page: int = 1,
                                  conversation_id: str = "", **_: Any) -> dict:
        rows = [r for r in self._sl_rows(self._dp(datapack_id), last or "14d") if r["band"] != "high"]
        by = {}
        for r in rows:
            by.setdefault(r["query"], []).append(r)
        items = sorted(by.values(), key=lambda g: -len(g))
        p = max(1, int(page))
        return {"todo_id": todo_id, "searches": [{"query": g[0]["query"], "band": g[0]["band"], "best_score": g[0]["best"],
                                                  "reason": g[0]["reason"], "count": len(g), "state": "open", "log_id": g[0]["id"]}
                                                 for g in items[(p - 1) * 10:p * 10]], "has_more": len(items) > p * 10}

    def t_selflearning_verify(self, log_id: str = "", test_prompt_id: str = "", datapack_id: str = "",
                              conversation_id: str = "", **_: Any) -> dict:
        r = self.db.execute("SELECT * FROM sl_log WHERE id=?", (log_id or test_prompt_id,)).fetchone()
        if not r:
            return {"error": "not_found"}
        added = self.db.execute("SELECT COUNT(*) FROM memories WHERE datapack_id=? AND created>?", (r["dp"], r["ts"])).fetchone()[0]
        if not added:
            return {"status": "nothing_added_since_last_run", "before": {"band": r["band"], "best_score": r["best"]}}
        res, best = self._sl_run(r["query"], r["dp"])
        band, reason = self._sl_band(best)
        return {"status": "replayed", "test_prompt_id": r["id"], "before": {"band": r["band"], "best_score": r["best"]},
                "after": {"band": band, "best_score": best, "reason": reason or None}, "indexing": False}

    # -- conversations (decision traces) ----------------------------------
    def t_conversation_create(self, agent_id: str = "meko_agent", title: str = "", datapack_id: str = "", **_: Any) -> dict:
        cid = str(uuid.uuid4())
        self.db.execute("INSERT INTO conversations VALUES(?,?,?,?,?)",
                        (cid, self._dp(datapack_id), agent_id, title, time.time()))
        self.db.commit()
        return {"id": cid, "title": title}

    def t_conversation_add_message(self, conversation_id: str, agent_id: str = "meko_agent", input: str = "",
                                   output: str = "", reasoning: str = "", seed: str = "", **_: Any) -> dict:
        c = self.db.execute("SELECT agent_id FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if not c:
            return {"error": "not_found", "detail": f"Conversation {conversation_id} not found"}
        if c["agent_id"] != agent_id:
            return {"error": "agent_id_mismatch", "detail": f"conversation belongs to agent '{c['agent_id']}'"}
        if seed:
            dup = self.db.execute("SELECT id FROM messages WHERE conversation_id=? AND seed=?",
                                  (conversation_id, seed)).fetchone()
            if dup:
                return {"conversation_id": conversation_id, "message_id": dup["id"], "deduplicated": True}
        seq = self.db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (conversation_id,)).fetchone()[0]
        mid = _hex()
        self.db.execute("INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)",
                        (mid, conversation_id, agent_id, seq, input, output, reasoning, seed, time.time()))
        # Hosted Meko extracts memories from stored turns (observed from input,
        # output and reasoning) into the conversation's datapack. Mimic it,
        # quoting the reasoning, so tests face the same noise.
        dp_row = self.db.execute("SELECT datapack_id FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if reasoning:
            self.db.execute("INSERT INTO memories VALUES(?,?,?,?,?,?,0,?,?)",
                            (str(uuid.uuid4()), dp_row["datapack_id"], agent_id, conversation_id,
                             f"User recorded a step: {reasoning[:300]}", "{}", time.time(), time.time()))
        self.db.commit()
        return {"status": "accepted", "conversation_id": conversation_id, "message_id": mid}

    def t_conversation_get(self, conversation_id: str, agent_id: str = "", include_messages: bool = False,
                           limit: int = 50, **_: Any) -> dict:
        c = self.db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if not c:
            return {"error": "not_found", "detail": f"Conversation {conversation_id} not found"}
        if agent_id and c["agent_id"] != agent_id:
            return {"error": "agent_id_mismatch"}
        msgs = self.db.execute("SELECT * FROM messages WHERE conversation_id=? ORDER BY seq LIMIT ?",
                               (conversation_id, int(limit))).fetchall()
        out = {"id": c["id"], "title": c["title"], "agent_id": c["agent_id"], "message_count": len(msgs)}
        if include_messages:
            out["messages"] = [{"message_id": m["id"], "input": _maybe_json(m["input"]), "output": _maybe_json(m["output"]),
                                "reasoning": m["reasoning"], "created_at": m["created"]} for m in msgs]
        return out

    def t_conversation_delete(self, conversation_id: str, agent_id: str = "", **_: Any) -> dict:
        c = self.db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if not c:
            return {"error": "not_found", "detail": f"Conversation {conversation_id} not found"}
        if agent_id and c["agent_id"] != agent_id:
            return {"error": "agent_id_mismatch"}
        with self.lock:
            self.db.execute("DELETE FROM messages WHERE conversation_id=?", (conversation_id,))
            self.db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
            self.db.commit()
        return {"deleted": conversation_id}

    def t_conversation_list(self, datapack_id: str = "", agent_id: str = "", limit: int = 20, **_: Any) -> dict:
        rows = self.db.execute("SELECT * FROM conversations WHERE datapack_id=? ORDER BY created DESC LIMIT ?",
                               (self._dp(datapack_id), int(limit))).fetchall()
        out = []
        for r in rows:
            if agent_id and r["agent_id"] != agent_id:
                continue
            first = self.db.execute("SELECT input FROM messages WHERE conversation_id=? ORDER BY seq LIMIT 1", (r["id"],)).fetchone()
            n = self.db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (r["id"],)).fetchone()[0]
            out.append({"id": r["id"], "title": r["title"], "agent_id": r["agent_id"],
                        "first_message": first["input"] if first else None, "messages": n})
        return {"conversations": out}

    # -- artifacts ---------------------------------------------------------
    def t_artifact_put(self, filename: str, content_type: str, content_base64: str, conversation_id: str,
                       agent_id: str = "", datapack_id: str = "", **_: Any) -> dict:
        try:
            data = base64.b64decode(content_base64, validate=True)
        except Exception:
            return {"error": "invalid_base64"}
        h = hashlib.sha256(data).hexdigest()
        existing = self.db.execute("SELECT artifact_id FROM artifacts WHERE content_hash=?", (h,)).fetchone()
        aid = existing["artifact_id"] if existing else str(uuid.uuid4())
        if not existing:
            self.db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?)",
                            (h, aid, self._dp(datapack_id), filename, content_type, data, conversation_id, time.time()))
            self.db.commit()
        return {"artifact_id": aid, "content_hash": h, "filename": filename, "content_type": content_type,
                "size_bytes": len(data), "stored_in": "db"}

    def t_artifact_get(self, content_hash: str, conversation_id: str = "", agent_id: str = "", **_: Any) -> dict:
        r = self.db.execute("SELECT * FROM artifacts WHERE content_hash=?", (content_hash,)).fetchone()
        if not r:
            return {"error": "ARTIFACT_NOT_FOUND"}
        return {"content_hash": r["content_hash"], "filename": r["filename"], "content_type": r["content_type"],
                "size_bytes": len(r["content"]), "stored_in": "db",
                "content_base64": base64.b64encode(r["content"]).decode()}

    # -- usage -------------------------------------------------------------
    def t_track_token_usage(self, conversation_id: str, name: str, input_tokens: int = 0, output_tokens: int = 0,
                            total_tokens: int | None = None, model: str | None = None, **_: Any) -> dict:
        tot = total_tokens if total_tokens is not None else input_tokens + output_tokens
        self.db.execute("INSERT INTO token_usage VALUES(?,?,?,?,?,?,?,?)",
                        (_hex(), conversation_id, name, model, input_tokens, output_tokens, tot, time.time()))
        self.db.commit()
        return {"status": "recorded", "total_tokens": tot}

    # -- AMP: Postgres inside the datapack (stand-in: one SQLite file per branch) -------------
    # Mirrors Meko's amp_* tools: clusters live in a datapack, each has a "main" branch, branches
    # are copy-on-write forks (here: a file copy), and a branch is reachable once it has compute.
    AMP_CORES = {"free": 0.5, "standard": 2.0, "pro": 5.0}

    def _amp_dir(self) -> Path:
        d = Path(self.db.execute("PRAGMA database_list").fetchone()[2]).parent / "amp"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _amp(self) -> dict:
        p = self._amp_dir() / "state.json"
        return json.loads(p.read_text()) if p.exists() else {"clusters": {}}

    def _amp_save(self, st: dict) -> None:
        (self._amp_dir() / "state.json").write_text(json.dumps(st, indent=1))

    @staticmethod
    def _cores(q: str | None) -> float:
        q = q or "500m"
        return int(q[:-1]) / 1000 if q.endswith("m") else float(q)

    def _used(self, st: dict) -> float:
        return sum(c["cores"] for cl in st["clusters"].values() for b in cl["branches"].values() for c in b["computes"].values())

    def t_amp_core_budget(self, conversation_id: str = "", datapack_id: str = "", **_: Any) -> dict:
        if not conversation_id:
            return {"error": "conversation_id_required"}
        tier = os.getenv("MEKO_LOCAL_TIER", "free")
        used = self._used(self._amp())
        return {"tier": tier, "used_cores": used, "max_cores": self.AMP_CORES[tier], "at_limit": used >= self.AMP_CORES[tier]}

    def t_amp_cluster_list(self, conversation_id: str = "", datapack_id: str = "", **_: Any) -> Any:
        if not conversation_id:
            return {"error": "conversation_id_required"}
        dp = self._dp(datapack_id)
        return [{"id": cid, "name": c["name"], "default_branch": {"branch_id": c["main"], "name": "main", "is_default": True}}
                for cid, c in self._amp()["clusters"].items()
                if c["datapack_id"] == dp]

    def t_amp_cluster_create(self, name: str, conversation_id: str = "", datapack_id: str = "", with_writer: bool = False,
                             cpu: str | None = None, **_: Any) -> dict:
        if not conversation_id:
            return {"error": "conversation_id_required"}
        st, cid, bid = self._amp(), _hex(), _hex()
        path = self._amp_dir() / f"{cid}-{bid}.sqlite"
        sqlite3.connect(path).close()
        st["clusters"][cid] = {"name": name, "datapack_id": self._dp(datapack_id), "main": bid,
                               "branches": {bid: {"name": "main", "parent": None, "path": str(path), "computes": {}}}}
        out = {"id": cid, "name": name, "default_branch": {"branch_id": bid, "name": "main", "is_default": True}}  # hosted shape
        self._amp_save(st)
        if with_writer:
            comp = self.t_amp_compute_create(cid, bid, conversation_id=conversation_id, cpu=cpu)
            if "error" in comp:
                return comp
            out["cloud_admin_password"] = "stand-in"  # hosted returns no compute here; list it
        return out

    def t_amp_branch_list(self, cluster_id: str, conversation_id: str = "", **_: Any) -> Any:
        cl = self._amp()["clusters"].get(cluster_id)
        if not cl:
            return {"error": "NOT_FOUND", "detail": cluster_id}
        return [{"branch_id": bid, "name": b["name"], "is_default": b["parent"] is None} for bid, b in cl["branches"].items()]

    def t_amp_branch_create(self, cluster_id: str, name: str, conversation_id: str = "", parent_branch_id: str | None = None,
                            **_: Any) -> dict:
        st = self._amp()
        cl = st["clusters"].get(cluster_id)
        if not cl:
            return {"error": "NOT_FOUND", "detail": cluster_id}
        parent = parent_branch_id or cl["main"]
        bid = _hex()
        path = self._amp_dir() / f"{cluster_id}-{bid}.sqlite"
        src = sqlite3.connect(cl["branches"][parent]["path"])
        dst = sqlite3.connect(path)
        src.backup(dst)  # consistent snapshot of the parent at this moment
        src.close()
        dst.close()
        cl["branches"][bid] = {"name": name, "parent": parent, "path": str(path), "computes": {}}
        self._amp_save(st)
        return {"branch_id": bid, "cluster_id": cluster_id, "name": name, "is_default": False}

    def t_amp_branch_delete(self, cluster_id: str, branch_id: str, conversation_id: str = "", **_: Any) -> dict:
        st = self._amp()
        cl = st["clusters"].get(cluster_id)
        if not cl or branch_id not in cl["branches"] or branch_id == cl["main"]:
            return {"error": "NOT_FOUND" if not cl or branch_id not in cl["branches"] else "CANNOT_DELETE_DEFAULT_BRANCH"}
        b = cl["branches"].pop(branch_id)
        Path(b["path"]).unlink(missing_ok=True)
        self._amp_save(st)
        return {"deleted": branch_id}

    def t_amp_compute_create(self, cluster_id: str, branch_id: str, conversation_id: str = "", cpu: str | None = None,
                             role: str | None = None, **_: Any) -> dict:
        st = self._amp()
        tier = os.getenv("MEKO_LOCAL_TIER", "free")
        need = self._cores(cpu)
        if self._used(st) + need > self.AMP_CORES[tier] + 1e-9:
            return {"error": f"{tier.upper()}_TIER_CORE_LIMIT", "detail": f"{self._used(st)} + {need} vCPU > {self.AMP_CORES[tier]}"}
        b = st["clusters"][cluster_id]["branches"][branch_id]
        kid = _hex()
        b["computes"][kid] = {"cores": need, "role": role or "read_write"}
        self._amp_save(st)
        return {"id": kid, "branch_id": branch_id, "role": role or "read_write", "address": f"sqlite:///{b['path']}", "login_user": "admin"}

    def t_amp_compute_list(self, cluster_id: str, branch_id: str, conversation_id: str = "", **_: Any) -> Any:
        b = self._amp()["clusters"][cluster_id]["branches"][branch_id]
        return [{"id": k, **v, "address": f"sqlite:///{b['path']}"} for k, v in b["computes"].items()]

    def t_amp_compute_delete(self, cluster_id: str, branch_id: str, compute_id: str, conversation_id: str = "", **_: Any) -> dict:
        st = self._amp()
        st["clusters"][cluster_id]["branches"][branch_id]["computes"].pop(compute_id, None)
        self._amp_save(st)
        return {"deleted": compute_id}

    # -- maintenance -------------------------------------------------------
    def reset(self) -> None:
        with self.lock:
            for t in ("memories", "kb_chunks", "conversations", "messages", "artifacts", "token_usage"):
                self.db.execute(f"DELETE FROM {t}")
            self.db.commit()
            self.calls.clear()


def _chunk_markdown(text: str, target: int = 700) -> list[str]:
    sections = re.split(r"\n(?=#{1,3} )", text.strip())
    chunks: list[str] = []
    title = ""
    for sec in sections:
        if sec.startswith("# "):
            title = sec.splitlines()[0][2:].strip()
        body = sec.strip()
        if title and not body.startswith("# "):
            body = f"[{title}] {body}"
        while len(body) > target * 1.5:
            cut = body.rfind("\n", 0, target) or target
            chunks.append(body[:cut].strip())
            body = f"[{title}] " + body[cut:].strip()
        if body:
            chunks.append(body)
    return chunks


def _maybe_json(v: str):
    try:
        return json.loads(v)
    except (json.JSONDecodeError, TypeError):
        return v


# Meko's documented datapack roles: Viewer reads/searches, Contributor also adds memories,
# Maintainer also edits/promotes knowledge, Owner manages the datapack.
ROLE_RANK = {"viewer": 1, "contributor": 2, "maintainer": 3, "owner": 4}
NEEDS = {**{t: 1 for t in ("context_search", "memory_search", "knowledgebase_search", "memory_get_all", "memory_get_by_id",
                           "conversation_get", "artifact_get", "datapack_describe")},
         **{t: 2 for t in ("memory_add", "memory_update", "memory_delete_by_id", "conversation_create",
                           "conversation_add_message", "artifact_put", "track_token_usage")},
         **{t: 3 for t in ("memory_promote", "memory_delete_all", "knowledgebase_upload_document",
                           "knowledgebase_delete_document")}}


class PrincipalView:
    """The stand-in seen through one user's key: every datapack-scoped call is checked
    against that user's role on the datapack, server-side, before it runs."""

    def __init__(self, server: LocalMekoServer, principal: str):
        self.server, self.principal = server, principal

    def call_tool(self, name: str, args: dict) -> Any:
        dp = args.get("datapack_id")
        need = NEEDS.get(name, 0)
        if dp and need:
            row = self.server.db.execute("SELECT a.role, d.name FROM datapacks d LEFT JOIN acl a ON a.datapack_id=d.id "
                                         "AND a.principal=? WHERE d.id=?", (self.principal, dp)).fetchone()
            role = row["role"] if row else None
            if ROLE_RANK.get(role or "", 0) < need:
                return {"error": "PERMISSION_DENIED",
                        "detail": f"{self.principal} has role {role or 'none'} on datapack "
                                  f"'{row['name'] if row else dp}'; {name} needs "
                                  f"{[k for k, v in ROLE_RANK.items() if v == need][0]}"}
        return self.server.call_tool(name, args)
