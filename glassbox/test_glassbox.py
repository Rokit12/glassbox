import json

import pytest

from mekokit import Settings

from .app import build


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    s = Settings()
    s.meko_mode, s.meko_api_key, s.anthropic_api_key, s.data_dir = "local", "", "", str(tmp_path_factory.mktemp("gb"))
    a = build(s)
    a.run("policy")
    a.run("run")
    return a


def test_failure_then_resume_from_trace(app):
    r = app.db.execute("SELECT * FROM apps WHERE id='A-107'").fetchone()
    assert r["status"] == "failed"
    app.run("resume")
    r = app.db.execute("SELECT * FROM apps WHERE id='A-107'").fetchone()
    assert r["status"] == "done" and r["resumed"] == 1
    steps = app.tracer.steps(r["case_id"])
    labels = [s["label"] for s in steps]
    assert "FAILED" in labels and "resume from Meko checkpoint" in labels
    assert labels.count("check documents") == 1  # finished stages were not redone


def test_ten_plus_traced_decisions_and_policy_cited(app):
    rows = app.db.execute("SELECT * FROM apps WHERE status='done'").fetchall()
    assert len(rows) >= 10
    for r in rows:
        d = json.loads(r["data"])["decision"]
        assert d["reasons"] and all(x["policy"].startswith("LP-") for x in d["reasons"])


def test_explain_is_plain_and_built_from_trace(app):
    text = app.explain("A-110")
    assert "DECLINE" in text and "sanctions" in text and "LP-5" in text
    assert "Meko conversation" in text


def test_audit_and_replay(app):
    app.run("audit")
    rep = json.loads(app.db.execute("SELECT data FROM reports WHERE id='audit'").fetchone()["data"])["report"]
    assert "Policy sections applied" in rep and "A-107" in rep
    for aid in ("A-101", "A-108", "A-110"):
        r = app.replay(aid)
        assert r["source"] == "meko" and r["reproduced"]


def test_resume_needs_only_meko(tmp_path):
    """Lose the app's own database and trace mirror after the failure: resume still works from Meko."""
    s = Settings()
    s.meko_mode, s.meko_api_key, s.anthropic_api_key, s.data_dir = "local", "", "", str(tmp_path)
    a = build(s)
    a.run("policy")
    a.run("run")
    a.db.execute("DELETE FROM apps WHERE id='A-107'")
    a.db.commit()
    a.tracer.db.execute("DELETE FROM steps")
    a.tracer.db.execute("DELETE FROM cases")
    a.tracer.db.commit()
    a._ckpt.clear()
    out = a.run("resume")
    assert out["resumed"] == 1
    r = a.db.execute("SELECT * FROM apps WHERE id='A-107'").fetchone()
    assert r["status"] == "done" and r["resumed"] == 1 and r["outcome"]
    ck = a.checkpoints(a.tracer.case("t", "t"))["A-107"]
    assert ck["status"] == "done" and ck["completed"][-1] == "notice"


def test_every_agent_turn_records_tokens(app):
    r = app.db.execute("SELECT case_id FROM apps WHERE id='A-101'").fetchone()
    turns = [s for s in app.tracer.steps(r["case_id"]) if s["kind"] == "checkpoint"]
    assert len(turns) == 7 and all(s["tokens_in"] > 0 and s["tokens_out"] > 0 for s in turns)


def test_decisions_exported_as_opentelemetry_spans(app):
    import json
    from mekokit import otel
    if not otel.available():
        pytest.skip("opentelemetry-sdk not installed")
    spans = [json.loads(l) for l in app.otel.path.read_text().splitlines()]
    roots = [s for s in spans if s["parent_span_id"] is None]
    assert len(roots) == 12 and all(s["attributes"]["meko.conversation_id"] for s in spans)
    assert any(s["status"] == "ERROR" for s in spans)  # A-107's bureau timeout
    assert any("gen_ai.usage.input_tokens" in s["attributes"] for s in spans)
