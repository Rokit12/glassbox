"""The recorded demo (GitHub Pages) is built from real frames of the app's own API."""
import json
import subprocess
import sys

from glassbox.app import build


def test_snapshot_records_frames_for_the_static_demo(tmp_path, monkeypatch):
    monkeypatch.setenv("MEKO_MODE", "local")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    steps = [s["id"] for s in build().steps][:2]
    out = tmp_path / "site"
    subprocess.run([sys.executable, "-m", "mekokit.snapshot", "glassbox", *steps, "--out", str(out)], check=True,
                   env={**__import__("os").environ, "ANTHROPIC_API_KEY": ""}, capture_output=True)
    meta = json.loads((out / "data" / "meta.json").read_text())
    assert meta["steps"] == steps and meta["frames"] == len(steps) + 1
    for k in range(meta["frames"]):
        f = json.loads((out / "data" / f"frame-{k}.json").read_text())
        assert {"state", "items", "memory", "details"} <= f.keys()
    kit = (out / "kit.js").read_text()
    assert "data/meta.json" in kit and kit.count("const api = async") == 1
    assert "sk-ant-" not in (out / "data" / "meta.json").read_text()
