"""Glassbox — Theme 7, "Show Your Work": loan pre-screening you can explain in 2 minutes."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path

from mekokit import App, Ctx, Scope, kb, trusted
from mekokit.explain import walkthrough
from mekokit import otel
from mekokit.observe import observe_url

HERE = Path(__file__).parent
DP = "glassbox-lending"
PIPELINE = ["intake", "identity", "credit_bureau", "affordability", "policy", "decision", "notice"]
CKPT_RE = re.compile(r"^CHECKPOINT \[(A-\d+)\] status=(\w+) completed=([\w,]*) next=(\w*) trace=([0-9a-f-]+)")
# Each agent's turn: a model call with its own role prompt that writes the rationale recorded in the trace.
# Without a model key the deterministic agent writes it and tokens are estimated from the exact prompt.
ROLE = {
    "intake": "You are the intake agent in a personal-loan pre-screen. Check which documents arrived and how old the payslip is.",
    "identity": "You are the identity/KYC agent. Report identity verification, address match against the bureau file and sanctions screening.",
    "credit_bureau": "You are the credit-bureau agent. Summarise the bureau file: score and existing monthly debts.",
    "affordability": "You are the affordability agent. Compute the new payment and debt-to-income and say what they mean.",
    "policy": "You are the policy agent. List the lending-policy sections that apply to this application.",
    "decision": "You are the decision agent. Apply the lending policy to the facts and give approve/refer/decline with the policy codes.",
    "notice": "You are the notice agent. Confirm the plain-language notice was written to policy LP-7.",
}

APPLICANTS = [
    dict(id="A-101", name="Priya N.", income=96000, debts=900, amount=18000, term=36, score=752, months=40, payslip_days=12, address_ok=True, sanctions=False),
    dict(id="A-102", name="Marcus L.", income=54000, debts=1450, amount=15000, term=48, score=688, months=22, payslip_days=20, address_ok=True, sanctions=False),
    dict(id="A-103", name="Sofia R.", income=71000, debts=600, amount=12000, term=36, score=641, months=55, payslip_days=8, address_ok=True, sanctions=False),
    dict(id="A-104", name="Dev P.", income=48000, debts=1900, amount=9000, term=36, score=705, months=30, payslip_days=15, address_ok=True, sanctions=False),
    dict(id="A-105", name="Hannah K.", income=88000, debts=700, amount=42000, term=60, score=780, months=70, payslip_days=5, address_ok=True, sanctions=False),
    dict(id="A-106", name="Omar F.", income=63000, debts=500, amount=10000, term=36, score=715, months=3, payslip_days=10, address_ok=True, sanctions=False),
    dict(id="A-107", name="Grace T.", income=59000, debts=650, amount=11000, term=36, score=730, months=26, payslip_days=18, address_ok=True, sanctions=False, bureau_fails_once=True),
    dict(id="A-108", name="Ivan M.", income=77000, debts=800, amount=14000, term=36, score=721, months=48, payslip_days=95, address_ok=True, sanctions=False),
    dict(id="A-109", name="Lucia B.", income=66000, debts=700, amount=16000, term=48, score=698, months=36, payslip_days=21, address_ok=False, sanctions=False),
    dict(id="A-110", name="Kwame A.", income=82000, debts=1100, amount=20000, term=48, score=744, months=60, payslip_days=9, address_ok=True, sanctions=True),
    dict(id="A-111", name="Noor S.", income=45000, debts=300, amount=8000, term=24, score=605, months=18, payslip_days=14, address_ok=True, sanctions=False),
    dict(id="A-112", name="Elena V.", income=120000, debts=2200, amount=30000, term=60, score=801, months=96, payslip_days=3, address_ok=True, sanctions=False),
]


def payment(amount: float, term: int, apr: float = 0.11) -> float:
    r = apr / 12
    return amount * r / (1 - (1 + r) ** -term)


class BureauTimeout(RuntimeError):
    pass


class Glassbox(App):
    slug = "glassbox"
    name = "Glassbox"
    theme = "Theme 7 · Best auditability"
    tagline = "anyone can answer 'why did the agent do that?' in 2 minutes"
    feed_title = "Loan applications"
    steps = [
        {"id": "policy", "label": "Load lending policy", "sub": "knowledge base"},
        {"id": "run", "label": "Pre-screen 12 applications", "sub": "7 agents; one bureau call times out"},
        {"id": "resume", "label": "Resume failed workflow", "sub": "from its Meko checkpoint"},
        {"id": "audit", "label": "Audit report", "sub": "built from trace data"},
    ]
    metric_columns = ["Result"]

    def __init__(self, ctx: Ctx):
        super().__init__(ctx)
        self.scopes = {a: Scope(self.meko, f"glassbox:{a}", read={DP}, write={DP} if a in ("identity", "decision") else set())
                       for a in PIPELINE}
        self.scopes["orchestrator"] = Scope(self.meko, "glassbox:orchestrator", read={DP}, write={DP})
        self._ckpt: dict[str, str] = {}  # applicant -> checkpoint memory id
        # every finished decision is also exported as OpenTelemetry spans (OTLP endpoint, or a JSONL file)
        self.otel = otel.OtelExporter("glassbox", self.meko.s.data_dir) if otel.available() and os.getenv("GLASSBOX_OTEL", "1") != "0" else None
        self.db = sqlite3.connect(str(Path(ctx.s.data_dir) / "glassbox.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE IF NOT EXISTS apps(id TEXT PRIMARY KEY, status TEXT, outcome TEXT, data TEXT, case_id TEXT, resumed INTEGER)")
        self.db.execute("CREATE TABLE IF NOT EXISTS reports(id TEXT PRIMARY KEY, data TEXT, case_id TEXT)")
        self.apps = {a["id"]: a for a in APPLICANTS}
        self._bureau_failed: set[str] = set()

    def meta(self) -> dict:
        return {**super().meta(), "feed_title": self.feed_title}

    def reset(self) -> None:
        self.db.execute("DELETE FROM apps")
        self.db.execute("DELETE FROM reports")
        self.db.commit()
        self._bureau_failed = set()
        self._ckpt = {}
        self.meko.delete_memories(DP, {"glassbox:identity", "glassbox:decision", "glassbox:orchestrator"})

    def do_policy(self, _: dict) -> dict:
        return kb.seed(self.meko, DP, {"lending_policy.md": (HERE / "kb" / "lending_policy.md").read_text()}, "glassbox:librarian")

    def do_run(self, _: dict) -> None:
        for i, a in enumerate(APPLICANTS):
            self.progress(f"application {a['id']}", i, len(APPLICANTS))
            if not self.db.execute("SELECT 1 FROM apps WHERE id=?", (a["id"],)).fetchone():
                self.process(a)

    def do_resume(self, _: dict) -> dict:
        """Meko's resumability pattern: "retrieve your last checkpoint from Meko and resume from there".
        Failed workflows are found from their CHECKPOINT memories in Meko (not the app's own database),
        and finished stages are recovered from the trace conversation the checkpoint points to."""
        case = self.tracer.case("resume", "find failed workflows in Meko")
        ckpts = self.checkpoints(case)
        failed = [c for c in ckpts.values() if c["status"] == "failed"]
        case.step("orchestrator", "retrieve checkpoints from Meko", {"datapack": DP},
                  [{k: c[k] for k in ("applicant", "status", "completed", "next", "trace")} for c in failed],
                  f"{len(ckpts)} checkpoint memories; {len(failed)} workflow(s) stopped mid-way", kind="retrieval")
        case.close()
        out = [self.process(self.apps[c["applicant"]], checkpoint=c) for c in failed]
        return {"resumed": len(out), "from": "Meko checkpoint memories + trace conversations"}

    def checkpoints(self, case) -> dict[str, dict]:
        out = {}
        for m in self.scopes["orchestrator"].memory_get_all(DP, case):
            g = CKPT_RE.match(m["memory"])
            if g and trusted(m, {"checkpoint"}, {"glassbox:orchestrator"}, {"checkpoint": "CHECKPOINT ["}):
                out[g.group(1)] = {"applicant": g.group(1), "status": g.group(2), "completed": [x for x in g.group(3).split(",") if x],
                                   "next": g.group(4), "trace": g.group(5), "memory_id": m["id"]}
        return out

    def _checkpoint(self, a: dict, case, state: dict, status: str) -> None:
        done = [p for p in PIPELINE if p in state]
        nxt = next((p for p in PIPELINE if p not in state), "")
        text = f"CHECKPOINT [{a['id']}] status={status} completed={','.join(done)} next={nxt} trace={case.id}"
        sc = self.scopes["orchestrator"]
        if a["id"] not in self._ckpt:
            self._ckpt[a["id"]] = sc.remember(text, DP, case, {"kind": "checkpoint", "applicant": a["id"]})
        else:
            mid = self._ckpt[a["id"]]
            self.meko.submit(lambda: sc.update(mid, text, DP, case), f"checkpoint {a['id']}")

    # -- the pipeline --------------------------------------------------------------------------
    def process(self, a: dict, checkpoint: dict | None = None) -> dict:
        state: dict = {}
        resume_case = checkpoint["trace"] if checkpoint else None
        if checkpoint:
            case = self.tracer.resume(resume_case)
            self._ckpt[a["id"]] = checkpoint["memory_id"]
            # recover completed work from the Meko trace; hosted Meko stores messages asynchronously,
            # so wait until every stage the checkpoint lists is readable before deciding what to redo
            for attempt in range(20):
                steps = self.tracer.from_meko(resume_case)
                done = {s["input"]["stage"]: s["output"] for s in steps
                        if s.get("kind") == "checkpoint" and s["input"]["stage"] in checkpoint["completed"]}
                if set(checkpoint["completed"]) <= set(done) or self.meko.mode == "local":
                    break
                time.sleep(2)
            case.n = case.flushed = max((int(s.get("step", -1)) for s in steps), default=-1) + 1
            state.update(done)
            nxt = [p for p in PIPELINE if p not in done][0]
            case.step("orchestrator", "resume from Meko checkpoint",
                      {"checkpoint_memory": checkpoint["memory_id"], "completed": checkpoint["completed"], "trace": resume_case},
                      {"recovered_stages": sorted(done), "next": nxt},
                      f"read checkpoint {checkpoint['memory_id'][:8]} from Meko; recovered {len(done)} of {len(checkpoint['completed'])} "
                      f"completed stage(s) from the trace; continuing at {nxt}"
                      + (" without repeating finished work" if len(done) == len(checkpoint["completed"]) else
                         f" (trace not readable yet for {sorted(set(checkpoint['completed']) - set(done))}: redoing them)"), kind="tool")
        else:
            case = self.tracer.case(a["id"], f"{a['id']} pre-screen · {a['name']}")
        for stage in PIPELINE:
            if stage in state:
                continue
            t0 = time.perf_counter()
            try:
                out = getattr(self, f"_{stage}")(a, state, case)
            except BureauTimeout as e:
                case.step(stage, "FAILED", {"stage": stage}, {"error": str(e)}, f"{stage} failed: {e}; workflow paused, completed stages are checkpointed",
                          kind="error", ms=(time.perf_counter() - t0) * 1000)
                self._checkpoint(a, case, state, "failed")
                case.flush()
                self.db.execute("INSERT OR REPLACE INTO apps VALUES(?,?,?,?,?,?)", (a["id"], "failed", None, json.dumps(state), case.id, 0))
                self.db.commit()
                return {"id": a["id"], "status": "failed"}
            state[stage] = out
            turn = self.llm.complete(ROLE[stage], json.dumps({"applicant": {k: v for k, v in a.items() if k != "name"},
                                                                "earlier_stages": {k: v for k, v in state.items() if k != stage},
                                                                "this_stage_result": out}, default=str),
                                     lambda: self._rationale(stage, out))
            case.step(stage, "checkpoint", {"stage": stage}, out, turn.text, kind="checkpoint", ms=(time.perf_counter() - t0) * 1000,
                      tokens_in=turn.tokens_in, tokens_out=turn.tokens_out, model=turn.model)
            self._checkpoint(a, case, state, "running" if stage != PIPELINE[-1] else "done")
        d = state["decision"]
        case.close(d["outcome"])
        self.db.execute("INSERT OR REPLACE INTO apps VALUES(?,?,?,?,?,?)", (a["id"], "done", d["outcome"], json.dumps(state), case.id, int(bool(resume_case))))
        self.db.commit()
        if self.otel:
            case.flush()
            self.otel.export_case(case.id, f"loan pre-screen {a['id']}", self.tracer.steps(case.id), d["outcome"])
        return {"id": a["id"], "outcome": d["outcome"]}

    @staticmethod
    def _rationale(stage: str, out: dict) -> str:
        if stage == "decision":
            return f"{out['outcome'].upper()}: " + "; ".join(f"{r['why']} [{r['policy']}]" for r in out["reasons"])
        if stage == "policy":
            return "policy sections that apply: " + ", ".join(sorted(out["sections"]))
        if stage == "notice":
            return "plain-language notice written (LP-7)"
        return f"{stage} complete: " + ", ".join(f"{k}={v}" for k, v in out.items())

    def _intake(self, a, st, case):
        docs = {"id_document": True, "payslip_age_days": a["payslip_days"], "application_form": True}
        case.step("intake", "check documents", {"applicant": a["id"]}, docs,
                  f"ID and form received; payslip is {a['payslip_days']} days old", kind="tool")
        return docs

    def _identity(self, a, st, case):
        res = {"verified": True, "address_match": a["address_ok"], "sanctions_hit": a["sanctions"]}
        case.step("identity", "identity + sanctions check (KYC API)", {"applicant": a["id"]}, res,
                  ("identity verified" + ("" if a["address_ok"] else "; ADDRESS MISMATCH with bureau file")
                   + ("; SANCTIONS LIST MATCH" if a["sanctions"] else "")), kind="tool")
        if not a["address_ok"] or a["sanctions"]:
            mid = self.scopes["identity"].remember(
                f"APPLICANT NOTE [{a['id']}] " + ("sanctions-list match; escalate to compliance" if a["sanctions"] else "address on application differs from bureau file; verify manually"),
                DP, case, {"kind": "applicant_note", "applicant": a["id"]})
            case.step("identity", "share note with the team", {"datapack": DP}, {"memory_id": mid}, "flag saved to shared memory for the decision agent", kind="memory_write")
        return res

    def _credit_bureau(self, a, st, case):
        if a.get("bureau_fails_once") and a["id"] not in self._bureau_failed:
            self._bureau_failed.add(a["id"])
            raise BureauTimeout("credit bureau API timed out after 30s")
        res = {"score": a["score"], "bureau_monthly_debts": a["debts"]}
        case.step("credit_bureau", "pull credit file (bureau API)", {"applicant": a["id"]}, res, f"score {a['score']}; existing debts ${a['debts']:,}/month", kind="tool")
        return res

    def _affordability(self, a, st, case):
        pay = payment(a["amount"], a["term"])
        dti = (st["credit_bureau"]["bureau_monthly_debts"] + pay) / (a["income"] / 12)
        res = {"new_payment": round(pay, 2), "dti": round(dti, 3), "loan_to_income": round(a["amount"] / a["income"], 3)}
        case.step("affordability", "compute DTI", {"income": a["income"], "existing_debts": st["credit_bureau"]["bureau_monthly_debts"], "loan": a["amount"], "term": a["term"]},
                  res, f"new payment ${pay:,.0f}/month; DTI {dti:.0%}; loan is {a['amount'] / a['income']:.0%} of income")
        return res

    def _policy(self, a, st, case):
        # through context_search so Meko's self-learning sees (and can score) the search
        hits = self.scopes["policy"].context_search("Which lending policy sections cover credit score, debt-to-income, employment, "
                                                    "loan size, identity and sanctions, and payslips?", DP, case, limit=8)["knowledge"]
        sections = {}
        for h in hits:
            for line in kb.strip_marker(h["chunk_text"]).split("## ")[1:] if "## " in kb.strip_marker(h["chunk_text"]) else [kb.strip_marker(h["chunk_text"])]:
                code = line.split(" ", 1)[0].strip("[]")
                if code.startswith("LP-"):
                    sections[code] = line.strip()[:240]
        for h in hits:
            t = kb.strip_marker(h["chunk_text"])
            for code in ("LP-1", "LP-2", "LP-3", "LP-4", "LP-5", "LP-6", "LP-7"):
                if code in t and code not in sections:
                    sections[code] = t[t.find(code):][:240]
        case.step("policy", "retrieve lending policy", {"datapack": DP}, {"sections": sorted(sections)},
                  f"retrieved {len(sections)} policy sections from the knowledge base", kind="retrieval")
        return {"sections": sections}

    def _decision(self, a, st, case):
        notes = [m for m in self.scopes["decision"].memory_search(f"APPLICANT NOTE [{a['id']}]", DP, case, limit=5)
                 if trusted(m, {"applicant_note"}, {"glassbox:identity"}, {"applicant_note": "APPLICANT NOTE ["}) and a["id"] in m["memory"]]
        case.step("decision", "read shared notes", {"applicant": a["id"]}, [n["memory"] for n in notes],
                  f"{len(notes)} note(s) from other agents" if notes else "no flags from other agents", kind="retrieval")
        aff, cr, idn, docs = st["affordability"], st["credit_bureau"], st["identity"], st["intake"]
        reasons, outcome = [], "approve"

        def hit(o, code, why):
            nonlocal outcome
            reasons.append({"policy": code, "outcome": o, "why": why})
            rank = {"approve": 0, "refer": 1, "decline": 2}
            if rank[o] > rank[outcome]:
                outcome = o
        if idn["sanctions_hit"]:
            hit("decline", "LP-5", "sanctions-list match (escalated to compliance)")
        if not idn["address_match"]:
            hit("refer", "LP-5", "address on the application differs from the credit file")
        if cr["score"] < 620:
            hit("decline", "LP-1", f"credit score {cr['score']} is below 620")
        elif cr["score"] < 680 and aff["dti"] >= 0.30:
            hit("refer", "LP-1", f"credit score {cr['score']} with DTI {aff['dti']:.0%} (30% or more)")
        if aff["dti"] > 0.50:
            hit("decline", "LP-2", f"DTI {aff['dti']:.0%} is above 50%")
        elif aff["dti"] > 0.43:
            hit("refer", "LP-2", f"DTI {aff['dti']:.0%} is between 43% and 50%")
        if a["months"] < 6:
            hit("refer", "LP-3", f"{a['months']} months with current employer (under 6)")
        if aff["loan_to_income"] > 0.40:
            hit("decline", "LP-4", f"loan is {aff['loan_to_income']:.0%} of income (max 40%); max eligible ${a['income'] * 0.4:,.0f}")
        if docs["payslip_age_days"] > 60:
            hit("refer", "LP-6", f"payslip is {docs['payslip_age_days']} days old (max 60)")
        if not reasons:
            reasons.append({"policy": "LP-1..6", "outcome": "approve", "why": f"score {cr['score']}, DTI {aff['dti']:.0%}, all checks passed"})
        cited = {r["policy"]: st["policy"]["sections"].get(r["policy"], "") for r in reasons}
        res = {"outcome": outcome, "reasons": reasons, "policy_text": cited}
        if outcome != "approve":
            self.scopes["decision"].remember(f"APPLICANT NOTE [{a['id']}] pre-screen outcome {outcome.upper()}: "
                                             + "; ".join(r["why"] for r in reasons), DP, case, {"kind": "applicant_note", "applicant": a["id"]})
        case.step("decision", f"decide: {outcome.upper()}", {"facts": {"score": cr["score"], "dti": aff["dti"], "lti": aff["loan_to_income"],
                                                                       "months": a["months"], "payslip_days": docs["payslip_age_days"],
                                                                       "address_match": idn["address_match"], "sanctions": idn["sanctions_hit"]}},
                  res, f"{outcome.upper()}: " + "; ".join(f"{r['why']} [{r['policy']}]" for r in reasons))
        return res

    def _notice(self, a, st, case):
        d = st["decision"]
        verb = {"approve": "is pre-approved", "refer": "needs a closer look by one of our underwriters", "decline": "can't be approved right now"}[d["outcome"]]
        prompt = f"Write a plain-language notice. Outcome {d['outcome']}. Reasons: {d['reasons']}"
        text = self.llm.complete("You write clear, kind lending notices (LP-7).", prompt, lambda: (
            f"Dear {a['name'].split()[0]}, your application for ${a['amount']:,} {verb}. "
            + " ".join(f"Reason: {r['why']} (policy {r['policy']})." for r in d["reasons"] if d["outcome"] != "approve")
            + " You can ask for a review by replying to this message.")).text
        case.artifact(f"notice_{a['id']}.txt", text.encode(), "text/plain")
        case.step("notice", "plain-language notice", {"policy": "LP-7"}, {"notice": text}, "notice written and stored as an artifact")
        return {"notice": text}

    # -- explain + audit -------------------------------------------------------------------------
    def explain(self, app_id: str) -> str:
        r = self.db.execute("SELECT * FROM apps WHERE id=?", (app_id,)).fetchone()
        st = json.loads(r["data"])
        a = self.apps[app_id]
        d = st["decision"]
        plain = [f"# Why was {a['name']}'s application {d['outcome'].upper()}?", "",
                 f"**In one sentence:** the system {'approved' if d['outcome'] == 'approve' else 'referred' if d['outcome'] == 'refer' else 'declined'} "
                 f"this ${a['amount']:,} loan because " + "; ".join(x["why"] for x in d["reasons"]) + ".", "",
                 "**The rules it applied** (quoted from the lending policy in the knowledge base):"]
        for code, txt in d["policy_text"].items():
            if txt:
                head, _, body = txt.partition("\n")
                plain.append(f"- **{head.strip()}**: {' '.join(body.split())}")
        plain.append("")
        plain.append("**The facts it used, and where each came from:**")
        plain += [f"- credit score {st['credit_bureau']['score']}: credit bureau agent (bureau API)",
                  f"- debt-to-income {st['affordability']['dti']:.0%} including the new ${st['affordability']['new_payment']:,.0f} payment: affordability agent",
                  f"- identity verified, address match {st['identity']['address_match']}, sanctions match {st['identity']['sanctions_hit']}: identity agent (KYC API)",
                  f"- payslip {st['intake']['payslip_age_days']} days old: intake agent", ""]
        link = observe_url(r["case_id"])
        plain.append(f"**Meko's own view of this trace:** {link}" if link else
                     f"**Meko's own view of this trace:** Meko portal → Observe, session `{r['case_id']}`")
        plain.append("")
        return "\n".join(plain) + "\n" + walkthrough(self.tracer, r["case_id"], "Full trace", d["outcome"].upper())

    def do_audit(self, _: dict) -> dict:
        rows = self.db.execute("SELECT * FROM apps").fetchall()
        outcomes = Counter(r["outcome"] for r in rows if r["outcome"])
        policies, per_agent, steps_total, toks, failures = Counter(), {}, 0, 0, []
        for r in rows:
            steps = self.tracer.from_meko(r["case_id"])
            steps_total += len(steps)
            for s in steps:
                ag = (s.get("agent") or "?").split(":")[-1]
                per_agent.setdefault(ag, []).append(float(s.get("ms") or 0))
                toks += int(s.get("tokens_in") or 0) + int(s.get("tokens_out") or 0)
                if s.get("kind") == "error":
                    failures.append((r["id"], s["output"].get("error")))
                if (s.get("label") or "").startswith("decide:"):
                    for rr in s["output"]["reasons"]:
                        policies[rr["policy"]] += 1
        per_agent_tok: Counter = Counter()
        for r in rows:
            for s in self.tracer.steps(r["case_id"]):
                per_agent_tok[(s.get("agent") or "?").split(":")[-1]] += int(s.get("tokens_in") or 0) + int(s.get("tokens_out") or 0)
        lines = ["# Glassbox audit report", "", f"_Built from {len(rows)} Meko decision traces ({steps_total} steps)._", "",
                 "## Outcomes"] + [f"- {k}: {v}" for k, v in outcomes.items()] + ["", "## Policy sections applied"] + \
                [f"- {k}: {v} decision(s)" for k, v in policies.most_common()] + ["", "## Agent timing (avg ms per step)"] + \
                [f"- {k}: {sum(v) / len(v):.1f} ms over {len(v)} steps" for k, v in sorted(per_agent.items())] + \
                ["", "## Failures and recovery"] + [f"- {a}: {e}; resumed from trace: "
                                                    f"{'yes' if self.db.execute('SELECT resumed FROM apps WHERE id=?', (a,)).fetchone()['resumed'] else 'no'}" for a, e in failures] + \
                ["", "## Tokens per agent turn", ""] + [f"- {k}: {v:,} tokens" for k, v in per_agent_tok.most_common()] + \
                ["", f"LLM tokens recorded: {toks:,} ({'Claude usage' if self.llm.enabled else 'estimated from the exact prompts; deterministic agents, no LLM key'})."] + \
                ["", (f"OpenTelemetry: {self.otel.spans} spans exported to {self.otel.target} (GenAI semantic conventions; each "
                      "span carries meko.conversation_id)." if self.otel else "OpenTelemetry export off.")]
        report = "\n".join(lines)
        case = self.tracer.case("audit", "audit report from traces")
        case.artifact("audit_report.md", report.encode())
        case.step("auditor", "compile audit report", {"traces": len(rows)}, {"outcomes": dict(outcomes), "policies": dict(policies)}, "audit report built from trace data", kind="tool")
        self.db.execute("INSERT OR REPLACE INTO reports VALUES(?,?,?)", ("audit", json.dumps({"report": report}), case.id))
        self.db.commit()
        return {"outcomes": dict(outcomes)}

    # -- UI -----------------------------------------------------------------------------------
    def metrics(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM apps").fetchall()
        n = lambda q: sum(1 for r in rows if q(r))  # noqa: E731
        steps = sum(len(self.tracer.steps(r["case_id"])) for r in rows)
        v = lambda x: {"Result": x}  # noqa: E731
        return [{"label": "Decisions traced", "values": v(n(lambda r: r["status"] == "done"))},
                {"label": "Approve / refer / decline", "values": v(f"{n(lambda r: r['outcome'] == 'approve')} / {n(lambda r: r['outcome'] == 'refer')} / {n(lambda r: r['outcome'] == 'decline')}" if rows else None)},
                {"label": "Trace steps", "values": v(steps)},
                {"label": "Failed → resumed from Meko checkpoint", "values": v(f"{n(lambda r: r['status'] == 'failed')} failed · {n(lambda r: r['resumed'])} resumed")},
                {"label": "Tokens per decision", "values": v(round(sum(int(s.get("tokens_in") or 0) + int(s.get("tokens_out") or 0)
                                                                       for r in rows for s in self.tracer.steps(r["case_id"])) / max(1, len(rows))))},
                {"note": "Open a decision and press 'Explain this decision': a plain-English account built only from its Meko trace."}]

    def items(self) -> list[dict]:
        tone = {"approve": "good", "refer": "warn", "decline": "bad", None: "bad"}
        out = [{"id": r["id"], "title": f"{r['id']} · {self.apps[r['id']]['name']}", "subtitle": f"${self.apps[r['id']]['amount']:,}",
                "group": "resumed" if r["resumed"] else "", "badge": r["outcome"] or "FAILED", "tone": tone[r["outcome"]]}
               for r in self.db.execute("SELECT * FROM apps ORDER BY id")]
        if self.db.execute("SELECT 1 FROM reports WHERE id='audit'").fetchone():
            out.insert(0, {"id": "audit", "title": "Audit report", "badge": "report", "tone": "info"})
        return out

    def item(self, item_id: str) -> dict:
        if item_id == "audit":
            r = self.db.execute("SELECT * FROM reports WHERE id='audit'").fetchone()
            return {"title": "Audit report", "case_id": r["case_id"], "sections": [{"title": "Report", "kind": "code", "data": json.loads(r["data"])["report"]}]}
        r = self.db.execute("SELECT * FROM apps WHERE id=?", (item_id,)).fetchone()
        if not r:
            return {}
        a, st = self.apps[item_id], json.loads(r["data"])
        d = st.get("decision")
        return {"title": f"{item_id} · {a['name']} · ${a['amount']:,} over {a['term']} months",
                "subtitle": f"income ${a['income']:,} · {'resumed after failure' if r['resumed'] else ''}",
                "badge": r["outcome"] or "failed", "tone": {"approve": "good", "refer": "warn", "decline": "bad"}.get(r["outcome"], "bad"),
                "summary": "; ".join(f"{x['why']} [{x['policy']}]" for x in d["reasons"]) if d else "Workflow failed; resume it from its trace.",
                "case_id": r["case_id"], "actions": [{"id": "explain", "label": "Explain this decision"}] if d else [],
                "sections": [{"title": "Notice sent to applicant", "kind": "text", "data": st["notice"]["notice"]}] if st.get("notice") else []}

    def item_action(self, item_id: str, name: str, payload: dict):
        if name != "explain":
            raise KeyError(name)
        return self.explain(item_id)

    def replay(self, item_id: str) -> dict:
        r = self.db.execute("SELECT * FROM apps WHERE id=?", (item_id,)).fetchone()
        if not r or r["status"] != "done":
            return {"error": "no completed decision"}
        steps = self.tracer.from_meko(r["case_id"])
        st = {s["input"]["stage"]: s["output"] for s in steps if s.get("kind") == "checkpoint"}
        replayed = self._decision(self.apps[item_id], st, _NullCase())["outcome"]
        return {"source": "meko", "original": r["outcome"], "replayed": replayed, "reproduced": replayed == r["outcome"],
                "note": "re-ran the decision agent on the stage outputs checkpointed in the Meko trace"}

    def memory_panels(self) -> list[dict]:
        allm = self.meko.memory_get_all(DP)
        notes = [m for m in allm if trusted(m, {"applicant_note"}, {"glassbox:identity", "glassbox:decision"}, {"applicant_note": "APPLICANT NOTE ["})]
        ck = sorted((m for m in allm if CKPT_RE.match(m["memory"]) and trusted(m, {"checkpoint"}, {"glassbox:orchestrator"}, {"checkpoint": "CHECKPOINT ["})),
                    key=lambda m: ("status=done" in m["memory"], m["memory"]))
        tone = lambda t: "bad" if "status=failed" in t else "info" if "status=running" in t else "good"  # noqa: E731
        return [{"title": "Workflow checkpoints (resume from here)", "datapack": DP,
                 "cards": [{"kind": "checkpoint", "text": m["memory"].replace(",", ", ").replace(" trace=", " · trace "), "by": "orchestrator",
                            "tone": tone(m["memory"])} for m in ck],
                 "empty": "No workflows yet."},
                {"title": "Shared applicant notes", "datapack": DP, "cards": [{"kind": "note", "text": m["memory"], "by": m["agent_id"].split(":")[-1], "tone": "warn"} for m in notes],
                 "empty": "No flags yet."}]


class _NullCase:
    """Replay re-runs the decision without writing a new trace; reads still need a valid id."""

    def __init__(self):
        import uuid
        self.id = uuid.uuid4().hex

    def step(self, *a, **k):
        return 0


def build(settings=None) -> Glassbox:
    return Glassbox(Ctx.build("glassbox", settings))
