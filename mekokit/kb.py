"""Knowledge-base seeding through memory_promote.

Hosted Meko's document upload route (knowledgebase_upload_document + S3)
accepted files but never indexed them in our tests (Nov 2026), while
memory_promote puts content into the datapack's knowledge base, searchable
immediately. So documents are chunked, written as memories by a librarian
agent and promoted. Idempotent: each chunk carries a [doc:name@hash] marker.
"""
from __future__ import annotations

import hashlib
import re

from .meko import Meko


def chunk(text: str, target: int = 900) -> list[str]:
    title = ""
    out: list[str] = []
    for sec in re.split(r"\n(?=#{1,3} )", text.strip()):
        if sec.startswith("# "):
            title = sec.splitlines()[0][2:].strip()
        body = sec.strip()
        while len(body) > target * 1.4:
            cut = body.rfind("\n", 0, target)
            cut = cut if cut > 200 else target
            out.append(body[:cut].strip())
            body = body[cut:].strip()
        if body:
            out.append(body if body.startswith("# ") or not title else f"[{title}] {body}")
    return out


def seed(meko: Meko, dp: str, docs: dict[str, str], agent_id: str) -> dict:
    conv = meko.read_id()
    have = {m["memory"].split("]", 1)[0] for m in meko.memory_get_all(dp, promoted=True, conv=conv)}
    added, skipped = 0, 0
    for name, text in docs.items():
        h = hashlib.sha256(text.encode()).hexdigest()[:8]
        marker = f"[doc:{name}@{h}"
        if any(x.startswith(marker) for x in have):
            skipped += 1
            continue
        ids = []
        for i, ch in enumerate(chunk(text)):
            mid = meko.memory_add(f"{marker} §{i + 1}] {ch}", conv, agent_id, dp,
                                  {"kind": "kb_seed", "doc": name, "hash": h, "chunk": i + 1})
            if mid:
                ids.append(mid)
        if ids:
            meko.memory_promote(ids, conv, agent_id, dp)
            added += 1
    return {"added_docs": added, "already_present": skipped}


def source_of(chunk_text: str) -> str:
    m = re.match(r"\[doc:([^@\]]+)@\w+ §(\d+)\]", chunk_text or "")
    return f"{m.group(1)} §{m.group(2)}" if m else "knowledge base"


def strip_marker(chunk_text: str) -> str:
    return re.sub(r"^\[doc:[^\]]+\]\s*", "", chunk_text or "")
