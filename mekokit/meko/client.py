"""Typed Meko client the app.

Everything here was checked against hosted Meko (Nov 2026):
  * metadata on memory_add is a JSON *string*
  * memory_get_all returns {"memories"|"promoted_memories": [{"data": ...}]}
  * tool results may arrive as JSON text inside structuredContent
  * new conversations can 404 for a few seconds (eventual consistency)
  * memory_delete_all removes ~1 row per call, so bulk deletes go by id
  * stored conversation turns are auto-extracted into memories, so traces
    live in their own datapack (see Tracer)
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import re
import copy
import threading
import time
import uuid
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from ..config import Settings
from .local import LocalMekoServer
from .mcp_http import MCPHttpClient

log = logging.getLogger("mekokit")


_STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "we", "our", "it", "with", "what", "how"}


NOT_IDEMPOTENT = {"memory_add", "conversation_create", "conversation_add_message", "artifact_put", "datapack_create",
                  "memory_promote", "track_token_usage", "amp_cluster_create", "amp_branch_create", "amp_compute_create"}


class MekoError(RuntimeError):
    def __init__(self, tool: str, payload: Any):
        super().__init__(f"{tool} failed: {str(payload)[:400]}")
        self.tool = tool
        self.payload = payload


def norm_memory(r: dict) -> dict:
    """One shape for rows from memory_search, context_search and memory_get_all."""
    r = dict(r)
    r["memory"] = r.get("memory") or r.get("data") or r.get("text") or ""
    meta = r.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except json.JSONDecodeError:
            meta = {}
    r["metadata"] = meta or {}
    r["agent_id"] = r.get("agent_id") or ""
    return r


class Meko:
    def __init__(self, settings: Settings):
        self.s = settings
        self.mode = "cloud" if settings.use_cloud_meko else "local"
        if self.mode == "cloud":
            self.transport: Any = MCPHttpClient(settings.meko_url, settings.meko_api_key)
            self.local: LocalMekoServer | None = None
        else:
            self.local = LocalMekoServer(settings.local_meko_path())
            self.transport = self.local
        self.datapacks: dict[str, str] = {}
        self._dp_lock = threading.Lock()
        self.calls: Counter = Counter()
        self.latency: dict[str, deque] = {}
        self.errors: deque[str] = deque(maxlen=50)
        self._q: queue.Queue = queue.Queue()
        self._pending = 0
        self._plock = threading.Lock()
        threading.Thread(target=self._writer, daemon=True, name="meko-writer").start()

    # -- transport -----------------------------------------------------------
    rate_limited = 0  # times hosted Meko asked us to back off
    transient_retries = 0  # 5xx/timeouts retried

    def for_principal(self, principal: str) -> "Meko | None":
        """A client that acts as another Meko user, so Meko itself enforces that user's datapack roles.
        Cloud: needs MEKO_API_KEY_<PRINCIPAL> (e.g. MEKO_API_KEY_CHARTWELL_BILLING) for a user invited to
        the datapacks with the right role. Local: a view on the stand-in that checks its role table."""
        clone = copy.copy(self)
        clone.principal = principal
        if self.mode == "cloud":
            key = os.getenv("MEKO_API_KEY_" + re.sub(r"[^A-Z0-9]", "_", principal.upper()))
            if not key:
                return None
            clone.transport = MCPHttpClient(self.s.meko_url, key)
        else:
            clone.transport = self.local.as_principal(principal)
        return clone

    def call(self, tool: str, **args: Any) -> Any:
        args = {k: v for k, v in args.items() if v is not None}
        for attempt in range(6):
            t0 = time.perf_counter()
            try:
                res = self.transport.call_tool(tool, args)
            except Exception as e:  # a failed call is a failure, never "empty"
                self._record(tool, t0)
                transient = any(x in repr(e) for x in ("502", "503", "504", "Timeout", "ConnectError", "RemoteProtocolError", "ReadError", "WriteError", "reset by peer"))
                # brief gateway errors: retry calls that are safe to repeat (not adds, which could duplicate)
                if transient and tool not in NOT_IDEMPOTENT and attempt < 5:
                    self.transient_retries += 1
                    time.sleep(2 * (attempt + 1))
                    continue
                raise MekoError(tool, repr(e)) from e
            self._record(tool, t0)
            # hosted Meko rate-limits each API key ("PAT_RATE_LIMITED ... retry after 60s"): wait it out
            if isinstance(res, dict) and res.get("error") == "PAT_RATE_LIMITED" and attempt < 5:
                m = re.search(r"retry after (\d+)", str(res.get("detail", "")))
                wait = int(m.group(1)) if m else 60
                self.rate_limited += 1
                time.sleep(wait + 1 + attempt * 5)
                continue
            break
        if isinstance(res, dict) and "error" in res:
            raise MekoError(tool, res)
        if isinstance(res, str) and res.lower().startswith("error"):
            raise MekoError(tool, res)
        return res

    def _record(self, tool: str, t0: float) -> None:
        self.calls[tool] += 1
        self.latency.setdefault(tool, deque(maxlen=50)).append((time.perf_counter() - t0) * 1000)

    def retry(self, fn: Callable[[], Any], attempts: int = 4) -> Any:
        for i in range(attempts):
            try:
                return fn()
            except MekoError:
                if i == attempts - 1:
                    raise
                time.sleep(1.5 * (i + 1))

    # -- background writes (ordered) ------------------------------------------
    def submit(self, fn: Callable[[], Any], label: str = "") -> None:
        with self._plock:
            self._pending += 1
        self._q.put((fn, label))

    def _writer(self) -> None:
        while True:
            fn, label = self._q.get()
            try:
                self.retry(fn)
            except MekoError as e:
                self.errors.append(f"{label}: {e}")
                log.warning("meko write failed: %s %s", label, e)
            finally:
                with self._plock:
                    self._pending -= 1

    @property
    def pending(self) -> int:
        return self._pending

    def drain(self, timeout: float = 600) -> bool:
        end = time.time() + timeout
        while self._pending and time.time() < end:
            time.sleep(0.05)
        return self._pending == 0

    # -- datapacks -----------------------------------------------------------
    def dp(self, name: str) -> str:
        """Datapack id for a logical name, created on first use."""
        # MEKO_DATAPACK_MAP="*=shared-datapack" (or "a=x,b=y") points logical datapacks at
        # existing ones, e.g. on an account that can't create more. Agents' scopes still use
        # the logical names; separation is then enforced only in the agent runtime.
        mapping = dict(p.split("=", 1) for p in os.getenv("MEKO_DATAPACK_MAP", "").split(",") if "=" in p)
        if name != self.s.trace_datapack:
            name = mapping.get(name, mapping.get("*", name))
        full = name if name in mapping.values() else f"{self.s.datapack_prefix}{name}"
        with self._dp_lock:
            if full in self.datapacks:
                return self.datapacks[full]
            rid = self.read_id()
            res = self.call("datapack_search", name=full, conversation_id=rid)
            rows = res.get("datapacks", []) if isinstance(res, dict) else []
            if rows:
                dpid = rows[0].get("datapack_id") or rows[0].get("id")
            else:
                made = self.call("datapack_create", name=full, conversation_id=rid)
                dpid = made.get("datapack_id") or made.get("id")
            self.datapacks[full] = dpid
            return dpid

    @staticmethod
    def read_id() -> str:
        """32-hex id for read-only calls made outside any conversation."""
        return uuid.uuid4().hex

    # -- conversations -------------------------------------------------------
    def conversation_create(self, agent_id: str, title: str, dp: str) -> str:
        res = self.call("conversation_create", agent_id=agent_id, title=title, datapack_id=self.dp(dp))
        return res.get("id") or res.get("conversation_id")

    def add_message(self, conv: str, agent_id: str, dp: str, input: str, output: str,
                    reasoning: str = "", seed: str | None = None) -> dict:
        return self.call("conversation_add_message", conversation_id=conv, agent_id=agent_id,
                         datapack_id=self.dp(dp), input=input, output=output, reasoning=reasoning, seed=seed)

    def conversation_get(self, conv: str, agent_id: str, dp: str) -> dict:
        return self.call("conversation_get", conversation_id=conv, agent_id=agent_id, datapack_id=self.dp(dp),
                         include_messages=True, limit=200)

    def recall_conversations(self, query: str, conv: str, agent_id: str, dp: str, exclude: tuple = (),
                             max_conversations: int = 6, top: int = 5, owner: str | None = None) -> list[dict]:
        """Search earlier conversations in a datapack. Hosted context_search only looks inside the current
        conversation, so: list the datapack's conversations, read the most recent ones, rank their turns."""
        owner = owner or agent_id  # the agent the conversations belong to
        res = self.call("conversation_list", conversation_id=conv, agent_id=owner, datapack_id=self.dp(dp), limit=50)
        rows = res.get("conversations", []) if isinstance(res, dict) else (res or [])
        rows = [r for r in rows if r.get("id") not in exclude and r.get("id") != conv and r.get("agent_id") in (None, owner)]
        q = set(re.findall(r"[a-z0-9$]+", query.lower())) - _STOP
        def get(r):
            try:
                return r, self.conversation_get(r["id"], owner, dp)
            except MekoError:
                return r, None
        picked = rows[:max_conversations]
        if self.mode == "cloud" and len(picked) > 1:  # independent reads: fetch together
            with ThreadPoolExecutor(min(6, len(picked))) as ex:
                fetched = list(ex.map(get, picked))
        else:
            fetched = [get(r) for r in picked]
        hits = []
        for r, got in fetched:
            if not got:
                continue
            for m in got.get("messages") or []:
                said, reply = str(m.get("input") or ""), str(m.get("output") or "")
                words = set(re.findall(r"[a-z0-9$]+", f"{said} {reply}".lower()))
                score = len(q & words) / max(1, len(q))
                if score > 0:
                    hits.append({"conversation_id": r["id"], "title": got.get("title") or r.get("title"), "input": said[:400],
                                 "output": reply[:400], "score": round(score, 3)})
        hits.sort(key=lambda h: -h["score"])
        return hits[:top]

    # -- recall --------------------------------------------------------------
    def context_search(self, query: str, conv: str, agent_id: str, dp: str, limit: int = 10,
                       force_source: str | None = None) -> dict:
        res = self.call("context_search", query=query, conversation_id=conv, agent_id=agent_id,
                        datapack_id=self.dp(dp), limit=limit, force_source=force_source)
        buckets = res.get("results", {}) if isinstance(res, dict) else {}
        knowledge = buckets.get("knowledge_base") or []
        kb_via = "context_search"
        if not knowledge and force_source in (None, "auto", "knowledge_base"):
            # Hosted Meko (Nov 2026): context_search's KB bucket came back empty for
            # knowledge added via memory_promote, while knowledgebase_search finds it.
            knowledge = self.knowledge_search(query, conv, agent_id, dp, limit)
            kb_via = "knowledgebase_search (fallback)"
        return {
            "memory": [norm_memory(m) for m in buckets.get("memory") or []],
            "knowledge": knowledge,
            "kb_via": kb_via,
            "conversation": (buckets.get("conversation") or {}).get("hits", [])
            if isinstance(buckets.get("conversation"), dict) else [],
            "token_savings": res.get("token_savings", {}) if isinstance(res, dict) else {},
            "match_quality": res.get("match_quality") if isinstance(res, dict) else None,
        }

    def memory_search(self, query: str, conv: str, agent_id: str, dp: str, limit: int = 10) -> list[dict]:
        res = self.call("memory_search", query=query, conversation_id=conv, agent_id=agent_id,
                        datapack_id=self.dp(dp), limit=limit)
        return [norm_memory(r) for r in res.get("results", [])] if isinstance(res, dict) else []

    def knowledge_search(self, query: str, conv: str, agent_id: str, dp: str, limit: int = 5) -> list[dict]:
        res = self.call("knowledgebase_search", query=query, conversation_id=conv, agent_id=agent_id,
                        datapack_id=self.dp(dp), limit=limit)
        return res.get("results", []) if isinstance(res, dict) else []

    def memory_get_all(self, dp: str, promoted: bool = False, conv: str | None = None) -> list[dict]:
        out, page, conv = [], 1, conv or self.read_id()
        while True:
            args = dict(conversation_id=conv, datapack_id=self.dp(dp), page=page, page_size=100)
            if promoted:
                args["promoted"] = True
            res = self.call("memory_get_all", **args)
            rows = (res.get("results") or res.get("memories") or res.get("promoted_memories") or []) \
                if isinstance(res, dict) else (res or [])
            out.extend(norm_memory(r) for r in rows)
            if not isinstance(res, dict) or page >= int(res.get("total_pages") or 1):
                return out
            page += 1

    # -- writes --------------------------------------------------------------
    def memory_add(self, text: str, conv: str, agent_id: str, dp: str, metadata: dict | None = None,
                   verify: bool = True) -> str:
        res = self.call("memory_add", text=text, conversation_id=conv, agent_id=agent_id,
                        datapack_id=self.dp(dp), metadata=json.dumps(metadata or {}))
        rows = res.get("results", []) if isinstance(res, dict) else []
        mid = rows[0].get("id", "") if rows else ""
        if verify and mid:  # a success-shaped write is not proof
            self.call("memory_get_by_id", memory_id=mid, conversation_id=conv, agent_id=agent_id,
                      datapack_id=self.dp(dp))
        return mid

    def memory_update(self, memory_id: str, text: str, conv: str, agent_id: str, dp: str) -> None:
        self.call("memory_update", memory_id=memory_id, text=text, conversation_id=conv, agent_id=agent_id,
                  datapack_id=self.dp(dp))

    def memory_promote(self, ids: list[str], conv: str, agent_id: str, dp: str) -> dict:
        return self.call("memory_promote", memory_ids=ids, conversation_id=conv, agent_id=agent_id,
                         datapack_id=self.dp(dp))

    def delete_memories(self, dp: str, agent_ids: set[str]) -> int:
        """Delete these agents' (unpromoted) memories from a datapack, by id in
        parallel: hosted memory_delete_all only removes ~1 row per call."""
        conv = self.read_id()
        rows = [r for r in self.memory_get_all(dp, conv=conv) if r["agent_id"] in agent_ids]

        def rm(r: dict) -> bool:
            try:
                self.call("memory_delete_by_id", memory_id=r["id"], conversation_id=conv, agent_id=r["agent_id"],
                          datapack_id=self.dp(dp))
                return True
            except MekoError:
                return False
        with ThreadPoolExecutor(8) as ex:
            return sum(ex.map(rm, rows))

    def artifact_put(self, filename: str, content: bytes, content_type: str, conv: str, agent_id: str,
                     dp: str) -> dict:
        res = self.call("artifact_put", filename=filename, content_type=content_type,
                        content_base64=base64.b64encode(content).decode(), conversation_id=conv,
                        agent_id=agent_id, datapack_id=self.dp(dp))
        res["verified"] = res.get("content_hash") == hashlib.sha256(content).hexdigest()
        return res

    def artifact_get(self, content_hash: str, conv: str, agent_id: str, dp: str) -> bytes:
        res = self.call("artifact_get", content_hash=content_hash, conversation_id=conv, agent_id=agent_id,
                        datapack_id=self.dp(dp))
        return base64.b64decode(res.get("content_base64", ""))

    def track_tokens(self, conv: str, name: str, input_tokens: int, output_tokens: int, model: str, dp: str) -> None:
        self.submit(lambda: self.call("track_token_usage", conversation_id=conv, name=name, input_tokens=input_tokens,
                                      output_tokens=output_tokens, model=model, datapack_id=self.dp(dp)),
                    f"usage {name}")

    # -- misc ------------------------------------------------------------------
    def stats(self) -> dict:
        return {
            "mode": self.mode,
            "datapacks": dict(self.datapacks),
            "pending_writes": self.pending,
            "calls": dict(self.calls),
            "avg_ms": {k: round(sum(v) / len(v), 1) for k, v in self.latency.items() if v},
            "errors": list(self.errors)[-5:],
        }
