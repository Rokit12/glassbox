"""Retrieval quality, measured, and Meko's self-learning loop, closed.

Two parts, used by every app:

1. Relevance probes. A held-out set of questions per app, each with a check for the right answer (a
   regular expression its text must match, such as "ADR-001"). Each probe is asked twice through
   context_search: as the app's agents phrase it today (often a keyword list) and as a plain question.
   Reported: hit@1, hit@3 and MRR (mean reciprocal rank of the first right answer).

2. The self-learning loop, on Meko's own tools. selflearning_query_log lists the searches the app's
   agents actually made that Meko rated low or mid. For each, the model picks which of that search's
   own results answers it (or none) and rewrites the search as a clear question. A context note is
   added: the question, then the chosen result's text VERBATIM, so no new facts enter memory. Then
   selflearning_verify replays the search and reports Meko's band before and after.

The probes are not used to choose fixes, so running them after the loop is a fair check of whether the
notes help questions the loop never saw.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field


@dataclass
class Probe:
    question: str          # how a person would ask
    keywords: str          # how the app's agents ask today
    dp: str                # datapack name
    expect: str            # regex the right answer's text matches
    note: str = ""


def _text(r: dict) -> str:
    return r.get("memory") or r.get("chunk_text") or r.get("text") or r.get("content") or json.dumps(r)[:600]


def ranked(meko, query: str, conv: str, agent_id: str, dp: str, limit: int = 10) -> list[dict]:
    """Memory and knowledge results in one list, as an agent reads them. The two sources score on different
    scales (and Meko's memory bucket always returns its top matches, related or not), so they are interleaved
    by each source's own rank rather than sorted by raw score."""
    res = meko.context_search(query, conv, agent_id, dp, limit=limit)
    mem = [{"text": _text(m), "score": float(m.get("score") or 0), "source": "memory"} for m in res["memory"]]
    kb = [{"text": _text(k), "score": float(k.get("score") or 0), "source": "knowledge"} for k in res["knowledge"]]
    rows = []
    for i in range(max(len(mem), len(kb))):
        rows += ([mem[i]] if i < len(mem) else []) + ([kb[i]] if i < len(kb) else [])
    return rows[:limit]


def run_probes(meko, probes: list[Probe], conv: str, agent_id: str) -> dict:
    out = {"keywords": [], "question": []}
    for p in probes:
        for form in ("keywords", "question"):
            rows = ranked(meko, getattr(p, form), conv, agent_id, p.dp)
            rank = next((i + 1 for i, r in enumerate(rows) if re.search(p.expect, r["text"], re.I)), None)
            out[form].append({"q": getattr(p, form), "dp": p.dp, "rank": rank, "top": rows[0]["text"][:120] if rows else ""})

    def agg(xs):
        n = len(xs) or 1
        return {"n": len(xs), "hit@1": round(sum(1 for x in xs if x["rank"] == 1) / n, 3),
                "hit@3": round(sum(1 for x in xs if x["rank"] and x["rank"] <= 3) / n, 3),
                "mrr": round(sum(1 / x["rank"] for x in xs if x["rank"]) / n, 3)}
    return {"summary": {f: agg(v) for f, v in out.items()}, "probes": out}


def quality(meko, dp: str, conv: str, last: str = "30d") -> dict:
    st = meko.call("selflearning_status", datapack_id=meko.dp(dp), last=last, conversation_id=conv)
    return st.get("quality", {})


RESOLVE_SYSTEM = (
    "You maintain a team's shared memory. A search an agent made found only weak matches. You get the search and its "
    "numbered results. Pick the ONE result that actually answers the search, or null if none does. Also rewrite the "
    "search as one clear, specific question a person would ask. Do not add facts. Reply with JSON only: "
    '{"answer": <result number or null>, "question": "<the question>"}')


def _resolve(llm, query: str, results: list[dict]) -> dict:
    """The model chooses among the search's own results; without a model, a strict fallback keeps the top result
    only when it shares most of the search's distinctive words."""
    listing = "\n".join(f"[{i}] {r['text'][:600]}" for i, r in enumerate(results))

    def fallback():
        words = {w for w in re.findall(r"[a-z0-9_-]{4,}", query.lower())}
        best = results[0]["text"].lower() if results else ""
        share = sum(1 for w in words if w in best) / (len(words) or 1)
        return json.dumps({"answer": 0 if results and share >= 0.5 else None, "question": query})
    if llm is None or not getattr(llm, "enabled", False):
        return json.loads(fallback())
    c = llm.complete(RESOLVE_SYSTEM, f"SEARCH: {query}\n\nRESULTS:\n{listing}", fallback, want_json=True, max_tokens=300)
    return c.data or json.loads(fallback())


def _full(meko, r: dict, conv: str, agent_id: str) -> str:
    """Hosted query_log titles are cut at ~200 characters; read the whole memory when we can."""
    if r.get("s") == "knowledge_base":
        return r.get("text") or r.get("title") or ""
    if r.get("s") == "memory" and r.get("id"):
        try:
            m = meko.call("memory_get_by_id", memory_id=r["id"], conversation_id=conv, agent_id=agent_id)
            return (m.get("memory") or m.get("text") or r.get("title") or "") if isinstance(m, dict) else r.get("title", "")
        except Exception:
            pass
    return r.get("title") or r.get("text") or ""


def learn(meko, llm, dp: str, conv: str, agent_id: str, max_fixes: int = 10, last: str = "30d",
          exclude_agents: tuple = ()) -> dict:
    """One pass of Meko's self-learning loop on a datapack. Returns every fix with Meko's before/after band."""
    dpid = meko.dp(dp)
    seen, fixes, page = set(), [], 1
    while len(fixes) < max_fixes and page <= 6:
        log = meko.call("selflearning_query_log", datapack_id=dpid, band="low,mid", last=last, page=page, conversation_id=conv)
        for row in log.get("rows", []):
            q = row["query"].strip()
            # the probes' own searches are logged too: never fix those, or the after-check would be rigged
            if q in seen or row.get("agent_id") in exclude_agents or len(fixes) >= max_fixes:
                continue
            seen.add(q)
            detail = meko.call("selflearning_query_log", datapack_id=dpid, log_id=row["id"], conversation_id=conv)
            results = [{**r, "text": r.get("title", "")} for r in (detail.get("results") or [])][:6]
            # the search's own results rarely include knowledge-base content (hosted Meko drops it below its floor),
            # so candidates also come from the knowledge base directly; the model still only picks, never writes
            for k in meko.knowledge_search(q, conv, agent_id, dp, limit=5):
                results.append({"s": "knowledge_base", "id": k.get("id", ""), "text": _text(k), "title": _text(k)})
            pick = _resolve(llm, q, results)
            i = pick.get("answer")
            if i is None or not isinstance(i, int) or not 0 <= i < len(results):
                fixes.append({"query": q, "before": row["band"], "after": row["band"], "fixed": False, "why": "no result answers it"})
                continue
            answer = _full(meko, results[i], conv, agent_id)
            question = (pick.get("question") or q).strip()
            meko.memory_add(f"CONTEXT NOTE — Q: {question}\nA: {answer}", conv, agent_id, dp,
                            {"type": "context_note", "for_search": q[:300], "source_id": results[i].get("id", "")}, verify=False)
            time.sleep(1.0 if meko.mode == "cloud" else 0)
            v = meko.call("selflearning_verify", datapack_id=dpid, log_id=row["id"], conversation_id=conv)
            if meko.mode == "cloud":
                time.sleep(6.5)               # replays are limited to 10 a minute per datapack
            after = (v.get("after") or {}).get("band") or v.get("band_after") or row["band"]
            fixes.append({"query": q, "question": question, "before": row["band"], "after": after,
                          "before_score": row.get("best_score"), "after_score": (v.get("after") or {}).get("best_score"),
                          "fixed": after == "high", "verify": {k: v.get(k) for k in ("status", "test_prompt_id") if k in v}})
        if not log.get("has_more"):
            break
        page += 1
    return summarise(dp, fixes)


BANDS = {"low": 0, "mid": 1, "high": 2}


def summarise(dp: str, fixes: list[dict]) -> dict:
    noted = [f for f in fixes if f.get("question")]
    lifts = [f["after_score"] - (f["before_score"] or 0) for f in noted if f.get("after_score") is not None]
    return {"datapack": dp, "fixes": fixes, "tried": len(fixes), "noted": len(noted),
            "score_up": sum(1 for x in lifts if x > 0.01), "mean_lift": round(sum(lifts) / len(lifts), 3) if lifts else None,
            "band_up": sum(1 for f in noted if BANDS.get(f["after"], 0) > BANDS.get(f["before"], 0)),
            "fixed": sum(f["fixed"] for f in fixes)}


def report(app: str, before: dict, after: dict, loops: list[dict], quality_before: dict, quality_after: dict) -> str:
    lines = [f"# {app}: retrieval quality and Meko self-learning", ""]
    lines += ["| Probes (held out) | hit@1 | hit@3 | MRR |", "|---|---:|---:|---:|"]
    for label, res in (("Before · as agents ask today", before["summary"]["keywords"]), ("Before · as a plain question", before["summary"]["question"]),
                       ("After loop · as agents ask today", after["summary"]["keywords"]), ("After loop · as a plain question", after["summary"]["question"])):
        lines.append(f"| {label} | {res['hit@1']:.0%} | {res['hit@3']:.0%} | {res['mrr']:.2f} |")
    lines += ["", "| Datapack (Meko's replay of real agent searches) | Weak searches | Note added | Score up | Mean score gain | Band up | Reached high |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for lp in loops:
        lp = {**summarise(lp["datapack"], lp["fixes"]), **{k: v for k, v in lp.items() if k == "datapack"}}
        gain = f"+{lp['mean_lift']:.2f}" if lp["mean_lift"] is not None else "–"
        lines.append(f"| {lp['datapack']} | {lp['tried']} | {lp['noted']} | {lp['score_up']} | {gain} | {lp['band_up']} | {lp['fixed']} |")
    return "\n".join(lines) + "\n"


# -- runner: python -m mekokit.learning <app> ------------------------------------------------------
def main() -> None:
    import argparse
    import datetime
    import importlib
    import logging

    from .config import ROOT, Settings
    from .llm import LLM
    from .meko import Meko

    ap = argparse.ArgumentParser(description="Relevance probes before and after one pass of Meko's self-learning loop")
    ap.add_argument("app")
    ap.add_argument("--learn", nargs="*", default=None, help="datapacks to run the loop on (default: the app's LEARN_DPS)")
    ap.add_argument("--max-fixes", type=int, default=8)
    ap.add_argument("--seed", action="store_true", help="run the app's steps first (local stand-in starts empty)")
    ap.add_argument("--report", help="rewrite the .md from an earlier run's .json, then exit")
    a = ap.parse_args()
    if a.report:
        o = json.loads(open(a.report).read())
        md = report(o["app"], o["probes_before"], o["probes_after"], o["loops"], o["quality_before"], o["quality_after"])
        open(a.report.replace(".json", ".md"), "w").write(md)
        print(md)
        return
    logging.basicConfig(level=logging.WARNING)
    s = Settings()
    meko, llm = Meko(s), LLM(s)
    probes_mod = importlib.import_module(f"{a.app}.probes")
    probes, learn_dps = probes_mod.PROBES, a.learn if a.learn is not None else getattr(probes_mod, "LEARN_DPS", [probes_mod.DP])
    if a.seed:
        app = importlib.import_module(f"{a.app}.app").build(s)
        app.reset() if hasattr(app, "reset") else None
        for st in app.steps:
            app.run(st["id"])
    probe_agent, learn_agent = f"{a.app}:probe", f"{a.app}:learning"
    conv = meko.call("conversation_create", agent_id=probe_agent, datapack_id=meko.dp(probes[0].dp), title="relevance probes")["id"]
    lconv = meko.call("conversation_create", agent_id=learn_agent, datapack_id=meko.dp(learn_dps[0]), title="self-learning loop")["id"]
    q_before = {dp: quality(meko, dp, lconv) for dp in learn_dps}
    before = run_probes(meko, probes, conv, probe_agent)
    loops = [learn(meko, llm, dp, lconv, learn_agent, a.max_fixes, exclude_agents=(probe_agent,)) for dp in learn_dps]
    time.sleep(5 if meko.mode == "cloud" else 0)          # let new memories index before the after-probes
    after = run_probes(meko, probes, conv, probe_agent)
    q_after = {dp: quality(meko, dp, lconv) for dp in learn_dps}
    # never leave a datapack worse than we found it: if the held-out probes got worse, remove our notes
    worse = all(after["summary"][f]["mrr"] < before["summary"][f]["mrr"] - 0.05 for f in ("keywords", "question"))
    rolled_back = {dp: meko.delete_memories(dp, {learn_agent}) for dp in learn_dps} if worse else {}
    if worse:
        after = run_probes(meko, probes, conv, probe_agent)
    out = {"rolled_back": rolled_back, "app": a.app, "meko": meko.mode, "model": llm.label, "date": datetime.date.today().isoformat(),
           "probes_before": before, "probes_after": after, "loops": loops, "quality_before": q_before, "quality_after": q_after}
    d = ROOT / "docs" / "live"
    d.mkdir(parents=True, exist_ok=True)
    stem = f"selflearning-{meko.mode}-{out['date']}"
    (d / f"{stem}.json").write_text(json.dumps(out, indent=1, default=str))
    md = report(a.app, before, after, loops, q_before, q_after) + (
        f"\nThe held-out probes got worse, so the loop's notes were removed again: {rolled_back}.\n" if worse else "")
    (d / f"{stem}.md").write_text(md)
    print(md)


if __name__ == "__main__":
    main()
