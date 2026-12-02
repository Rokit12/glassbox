import pytest

from mekokit import AccessDenied, Ctx, Scope, Settings, trusted
from mekokit import kb, tokens


def local_settings(tmp_path) -> Settings:
    s = Settings()
    s.meko_mode, s.meko_api_key, s.anthropic_api_key = "local", "", ""
    s.data_dir = str(tmp_path)
    return s


@pytest.fixture
def ctx(tmp_path):
    return Ctx.build("coretest", local_settings(tmp_path))


def test_kb_seed_is_searchable_and_idempotent(ctx):
    docs = {"policy.md": "# Refund policy\n\nRefunds over $500 need a manager approval within 2 days."}
    assert kb.seed(ctx.meko, "core-kb", docs, "coretest:librarian")["added_docs"] == 1
    assert kb.seed(ctx.meko, "core-kb", docs, "coretest:librarian")["already_present"] == 1
    hits = ctx.meko.knowledge_search("refund manager approval", ctx.meko.read_id(), "coretest:a", "core-kb")
    assert hits and kb.source_of(hits[0]["chunk_text"]) == "policy.md §1"


def test_trace_roundtrip_and_isolation(ctx):
    case = ctx.tracer.case("k1", "test case")
    case.step("judge", "decide", {"x": 1}, {"decision": "ok"}, "because", tokens_in=10, tokens_out=2)
    case.step("judge", "second", {}, {"n": 2}, "more")
    case.close()
    ctx.meko.drain()
    assert ctx.meko.calls["conversation_add_message"] == 1  # one message per decision, all steps inside
    steps = ctx.tracer.from_meko(case.id)
    assert [x["label"] for x in steps] == ["decide", "second"]
    assert steps[0]["output"] == {"decision": "ok"} and steps[0]["agent"] == "coretest:judge"
    assert steps[0]["meko_input"].startswith("coretest trace")  # payload kept out of the input side
    # auto-extracted trace noise lands in the traces datapack, not in a working datapack
    assert not ctx.meko.memory_get_all("core-kb")


def test_scope_denies_and_records(ctx):
    case = ctx.tracer.case("k2", "scope")
    sc = Scope(ctx.meko, "coretest:billing", read={"billing"})
    with pytest.raises(AccessDenied):
        sc.memory_search("diagnosis", "clinical", case)
    assert ctx.tracer.steps(case.id)[0]["kind"] == "denied"


def test_trusted_filters_noise():
    noise = {"memory": "FIX: reset cache — user said", "agent_id": "x:orchestrator", "metadata": {}}
    ours = {"memory": "FIX: reset cache", "agent_id": "x:resolver", "metadata": {}}
    tagged = {"memory": "anything", "agent_id": "?", "metadata": {"kind": "fix"}}
    authors = {"x:resolver"}
    assert trusted(noise, {"fix"}, authors, {"fix": "FIX:"}) is None
    assert trusted(ours, {"fix"}, authors, {"fix": "FIX:"}) == "fix"
    assert trusted(tagged, {"fix"}, authors, {"fix": "FIX:"}) == "fix"


def test_token_estimator_reasonable():
    text = "The quick brown fox jumps over the lazy dog. " * 20
    assert 0.18 < tokens.count(text) / len(text) < 0.32


def test_delete_memories_by_agent(ctx):
    conv = ctx.meko.read_id()
    ctx.meko.memory_add("keep me", conv, "other:agent", "core-del")
    ctx.meko.memory_add("delete me", conv, "coretest:a", "core-del")
    assert ctx.meko.delete_memories("core-del", {"coretest:a"}) == 1
    assert [m["memory"] for m in ctx.meko.memory_get_all("core-del")] == ["keep me"]


def test_meko_side_roles_refuse_even_when_app_check_is_bypassed(tmp_path):
    from mekokit import Meko, MekoError, Scope, Settings
    from mekokit.access import provision, verify
    s = Settings()
    s.meko_mode, s.meko_api_key, s.data_dir = "local", "", str(tmp_path)
    m = Meko(s)
    scopes = {"billing": Scope(m, "t:billing", read={"bill"}), "clerk": Scope(m, "t:clerk", read=set(), write={"bill", "clin"})}
    plan = provision(m, scopes)
    assert {(p["agent"], p["datapack"], p["role"]) for p in plan} >= {("t:billing", "clin", "no access"), ("t:billing", "bill", "viewer")}
    rid = m.read_id()
    with pytest.raises(MekoError, match="PERMISSION_DENIED"):  # straight to the client, no Scope check
        scopes["billing"].client.memory_search("notes", rid, "t:billing", "clin", 1)
    with pytest.raises(MekoError, match="needs contributor"):   # a viewer cannot write
        scopes["billing"].client.memory_add("x", rid, "t:billing", "bill")
    assert all(r["ok"] for r in verify(scopes))
