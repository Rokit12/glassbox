"""Record a full run of an app as a static, clickable demo (for GitHub Pages).

    MEKO_MODE=cloud python -m mekokit.snapshot <app> step1 step2 ... [--sleep-before stepN] [--out demo-site]

Runs the steps in order through the real app, and after each step saves exactly what
the dashboard's API returned (state, items, memory panels, item details with their
Meko traces). The static page replays those frames: clicking a step shows what that
step produced. Nothing in the frames is edited by hand.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import re
import shutil
import time
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from .web.server import STATIC, make_app

SECRET = re.compile(r"(sk-ant-[A-Za-z0-9_-]+|mko_tkn_[A-Za-z0-9]+)")
DEMO_STATIC = Path(__file__).parent / "web" / "demo"
SKIP_ACTIONS = {"approve", "reject", "label_fraud", "label_legit"}   # actions that change what the agents learn are never replayed


def _clean(obj):
    s = json.dumps(obj, default=str)
    if SECRET.search(s):
        s = SECRET.sub("***", s)
        obj = json.loads(s)
    return obj


def _get(c: TestClient, path: str):
    r = c.get(path)
    if r.status_code != 200:
        return None
    return r.json() if "json" in r.headers.get("content-type", "") else r.text


def frame(c: TestClient, max_items: int, deep: bool, record_actions=frozenset(), deep_n: int = 40) -> dict:
    items = _get(c, "/api/items") or []
    f = {"state": _get(c, "/api/state"), "items": items, "memory": _get(c, "/api/memory") or [], "details": {}}
    for n, it in enumerate(items[:max_items]):
        deep_item = deep and n < deep_n
        iid = it["id"]; q = quote(iid, safe="")
        d = _get(c, f"/api/item/{q}")
        if d is None:
            continue
        if deep_item and d.get("case_id"):
            d["_replay"] = _get(c, f"/api/item/{q}/replay")
            d["_trace"] = _get(c, f"/api/item/{q}/trace")
            d["_actions"] = {}
            for act in d.get("actions", []):
                if act["id"] in record_actions or ("*" in record_actions and act["id"] not in SKIP_ACTIONS):
                    r = c.post(f"/api/item/{q}/action/{quote(act['id'], safe='')}", json={"payload": {}})
                    if r.status_code == 200:
                        d["_actions"][act["id"]] = r.json() if "json" in r.headers.get("content-type", "") else r.text
            d["_artifacts"] = {a["filename"]: _get(c, f"/api/item/{q}/artifact/{quote(a['filename'], safe='')}")
                               for a in d.get("artifacts", [])}
        f["details"][iid] = d
    return _clean(f)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("app")
    ap.add_argument("steps", nargs="+")
    ap.add_argument("--sleep-before", action="append", default=[], help="pause 15 s before this step on hosted Meko (search index lag)")
    ap.add_argument("--max-items", type=int, default=120)
    ap.add_argument("--deep-items", type=int, default=40, help="items whose raw trace, replay and artifacts are saved")
    ap.add_argument("--out", default="demo-site")
    ap.add_argument("--record-action", action="append", default=["*"],
                    help="item actions to run and save on the last frame ('*' = every action that doesn't teach the agents)")
    ap.add_argument("--repo", default="")
    a = ap.parse_args()

    mod = importlib.import_module(f"{a.app}.app")
    core = mod.build()
    core.reset(); core.tracer.reset()
    c = TestClient(make_app(core))
    out = Path(a.out); data = out / "data"
    if out.exists():
        if any(out.iterdir()) and not (data / "meta.json").exists():
            raise SystemExit(f"{out} exists and is not an earlier recording; pick another --out")
        shutil.rmtree(out)
    data.mkdir(parents=True)

    meta = _get(c, "/api/meta")
    frames = [frame(c, a.max_items, False)]
    log = []
    for i, s in enumerate(a.steps):
        if s in a.sleep_before and core.meko.mode == "cloud":
            time.sleep(15)
        t0 = time.time()
        res = core.run(s)
        secs = round(time.time() - t0, 1)
        core.status.update(state="idle", label=f"{s} done", done=0, total=0, error="")
        last = i == len(a.steps) - 1
        frames.append(frame(c, a.max_items, last, set(a.record_action), a.deep_items))
        log.append({"step": s, "seconds": secs, "result": _clean(res) if isinstance(res, (dict, list, str, int, float)) else None})
        print(f"{s}: {secs}s, {len(frames[-1]['items'])} items", flush=True)

    # deep details (raw trace, replay, artifacts) were taken on the last frame only; share them backwards
    deep = {k: {x: v[x] for x in ("_replay", "_trace", "_artifacts", "_actions") if x in v} for k, v in frames[-1]["details"].items()}
    for f in frames:
        for k, d in f["details"].items():
            d.update(deep.get(k, {}))
    for k, f in enumerate(frames):
        (data / f"frame-{k}.json").write_text(json.dumps(f, separators=(",", ":")))
    info = {"meta": meta, "steps": a.steps, "frames": len(frames), "log": log, "repo": a.repo,
            "recorded": time.strftime("%Y-%m-%d"), "meko_mode": core.meko.mode, "llm": core.llm.label}
    (data / "meta.json").write_text(json.dumps(_clean(info), indent=1))
    for f in ("base.css", "kit.css"):
        shutil.copy(STATIC / f, out / f)
    shutil.copy(DEMO_STATIC / "index.html", out / "index.html")
    kit = (STATIC / "kit.js").read_text()
    i = kit.index("const api = async"); j = kit.index("};", i) + 2   # the live fetch() helper is replaced by the frame player
    (out / "kit.js").write_text((DEMO_STATIC / "shim.js").read_text() + "\n" + kit[:i] + kit[j:])
    (out / ".nojekyll").write_text("")
    size = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    print(f"wrote {out} ({size / 1e6:.1f} MB, {len(frames)} frames)")


if __name__ == "__main__":
    main()
