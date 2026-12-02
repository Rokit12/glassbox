"""Run the dashboard against the local Meko stand-in and capture docs/screenshots/<app>.png.

    python scripts/screenshots.py

Each app is started with uvicorn on a scratch data directory, every step is run
through the dashboard's own API, then the most telling item is opened and the
page is captured with headless Chromium (playwright).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "screenshots"


def first(pred):
    return lambda items: next((i["id"] for i in items if pred(i)), items[0]["id"] if items else None)


# app -> (steps to run, item to open, optional item action to click before the capture)
APPS = {
    "glassbox": (["policy", "run", "resume", "audit"], first(lambda i: i["id"] == "A-107"), None),
}


def call(url: str, method: str = "GET", body: dict | None = None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body or {"payload": {}}).encode() if method == "POST" else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


def run(app: str, port: int) -> Path:
    steps, pick, action = APPS[app]
    env = {**os.environ, "MEKO_MODE": "local", "MEKO_API_KEY": "", "ANTHROPIC_API_KEY": "",
           "DATA_DIR": tempfile.mkdtemp(prefix=f"shot-{app}-"), "PYTHONPATH": str(ROOT)}
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", f"{app}.server:app", "--port", str(port)],
                           cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                call(f"{base}/api/meta")
                break
            except OSError:
                time.sleep(0.5)
        for st in steps:
            call(f"{base}/api/action/{st}", "POST")
            while True:
                s = call(f"{base}/api/state")["status"]
                if s["state"] == "idle":
                    if s.get("error"):
                        raise RuntimeError(f"{app}.{st}: {s['error']}")
                    break
                time.sleep(0.5)
        item = pick(call(f"{base}/api/items"))
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch()
            page = b.new_page(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
            page.goto(base)
            page.wait_for_timeout(1500)
            if item:
                page.evaluate("id => openItem(id)", item)
                page.wait_for_timeout(1200)
                if action:
                    page.click(f'[data-ia="{action}"]')
                    page.wait_for_timeout(1500)
            out = OUT / f"{app}.png"
            page.screenshot(path=str(out), full_page=True)
            b.close()
        return out
    finally:
        srv.terminate()
        srv.wait(10)


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    names = sys.argv[1:] or list(APPS)
    for i, name in enumerate(names):
        t0 = time.time()
        print(f"{name}: {run(name, 8700 + i)} ({time.time() - t0:.0f}s)", flush=True)
