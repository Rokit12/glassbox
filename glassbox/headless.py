"""python -m glassbox.headless"""
from .app import build

if __name__ == "__main__":
    app = build()
    app.reset(); app.tracer.reset()
    for s in ("policy", "run", "resume", "audit"):
        print(s, app.run(s) or "ok", flush=True)
    for m in app.metrics():
        print(m.get("label") or m["note"], m.get("values", ""))
    print(app.explain("A-109")[:1400])
