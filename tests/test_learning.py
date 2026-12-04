"""The self-learning loop and relevance probes (mekokit/learning.py), on the local Meko stand-in."""
from mekokit import Meko, Settings
from mekokit.learning import Probe, learn, run_probes


def _meko(tmp_path):
    s = Settings()
    s.meko_mode, s.meko_api_key, s.anthropic_api_key, s.data_dir = "local", "", "", str(tmp_path)
    return Meko(s)


def test_probes_score_rank_of_the_right_answer(tmp_path):
    m = _meko(tmp_path)
    conv = m.call("conversation_create", agent_id="t:probe", datapack_id=m.dp("p"), title="t")["id"]
    m.memory_add("ADR-001: money is Decimal, never float", conv, "t:probe", "p", {}, verify=False)
    m.memory_add("STYLE: logging uses structlog, never print", conv, "t:probe", "p", {}, verify=False)
    res = run_probes(m, [Probe("How do we store money?", "money Decimal float", "p", r"ADR-001"),
                         Probe("Which logging library?", "logging structlog print", "p", r"structlog"),
                         Probe("What is our zebra policy?", "zebra", "p", r"zebra")], conv, "t:probe")
    kw = res["summary"]["keywords"]
    assert kw["n"] == 3 and kw["hit@1"] == round(2 / 3, 3) and kw["mrr"] == round(2 / 3, 3)


def test_loop_adds_a_verbatim_note_and_meko_verifies_it(tmp_path):
    m = _meko(tmp_path)
    conv = m.call("conversation_create", agent_id="t:agent", datapack_id=m.dp("p"), title="t")["id"]
    fact = "Refunds over 500 EUR need a second approver (finance policy FP-7)."
    m.memory_add(fact, conv, "t:agent", "p", {}, verify=False)
    m.call("context_search", query="who signs off big refunds", conversation_id=conv, agent_id="t:agent",
           datapack_id=m.dp("p"))                      # an agent's weak search
    m.call("context_search", query="probe question", conversation_id=conv, agent_id="t:probe", datapack_id=m.dp("p"))
    class Model:  # stands in for Claude: picks the first result and rewrites the search as a question
        enabled = True

        def complete(self, system, prompt, fallback, want_json=False, max_tokens=0):
            from types import SimpleNamespace
            return SimpleNamespace(data={"answer": 0, "question": "Who signs off big refunds?"})
    out = learn(m, Model(), "p", conv, "t:learning", max_fixes=5, exclude_agents=("t:probe",))
    assert all(f["query"] != "probe question" for f in out["fixes"])        # probes are never fixed
    fixed = [f for f in out["fixes"] if f["query"].startswith("who signs")]
    assert fixed and fixed[0]["after"] in ("mid", "high") and fixed[0]["before"] != "high"
    notes = [x["memory"] for x in m.memory_get_all("p", conv=conv) if x["memory"].startswith("CONTEXT NOTE")]
    assert notes and fact in notes[0]                                       # the answer is copied verbatim
