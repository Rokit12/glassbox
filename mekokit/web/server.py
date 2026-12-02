"""FastAPI factory: one dashboard for every app."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..app import App
from ..meko import MekoError
from ..observe import observe_url

STATIC = Path(__file__).parent / "static"


class Body(BaseModel):
    payload: dict = {}


def make_app(app: App) -> FastAPI:
    api = FastAPI(title=app.name)
    api.mount("/static", StaticFiles(directory=STATIC), name="static")

    @api.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @api.get("/api/meta")
    def meta():
        return app.meta()

    @api.get("/api/state")
    def state():
        return {"status": app.status, "meko": app.meko.stats(), "metrics": app.metrics()}

    @api.get("/api/items")
    def items():
        return app.items()

    @api.get("/api/item/{item_id}")
    def item(item_id: str):
        d = app.item(item_id)
        if not d:
            raise HTTPException(404)
        if d.get("case_id"):
            d["trace"] = app.tracer.steps(d["case_id"])
            d["artifacts"] = app.tracer.artifacts(d["case_id"])
            d["observe_url"] = observe_url(d["case_id"])
        return d

    @api.get("/api/item/{item_id}/trace")
    def raw_trace(item_id: str):
        d = app.item(item_id)
        if not d or not d.get("case_id"):
            raise HTTPException(404, "no trace for this item")
        try:
            app.tracer.flush_all()
            app.meko.drain(60)
            return {"case_id": d["case_id"], "steps": app.tracer.from_meko(d["case_id"])}
        except MekoError as e:
            raise HTTPException(502, str(e))

    @api.get("/api/item/{item_id}/replay")
    def replay(item_id: str):
        return app.replay(item_id)

    @api.get("/api/item/{item_id}/artifact/{filename}", response_class=PlainTextResponse)
    def artifact(item_id: str, filename: str):
        d = app.item(item_id)
        arts = [a for a in app.tracer.artifacts(d.get("case_id", "")) if a["filename"] == filename] if d else []
        if not arts:
            raise HTTPException(404)
        data = app.meko.artifact_get(arts[0]["hash"], d["case_id"], app.tracer.owner, app.tracer.dp)
        return data.decode(errors="replace")

    @api.post("/api/action/{name}")
    def action(name: str, body: Body):
        if not any(s["id"] == name for s in app.steps) and name != "reset":
            raise HTTPException(404)
        if not app.run_bg(name, body.payload):
            raise HTTPException(409, "busy")
        return {"started": name}

    @api.post("/api/item/{item_id}/action/{name}")
    def item_action(item_id: str, name: str, body: Body):
        try:
            out = app.item_action(item_id, name, body.payload)
            app.tracer.flush_all()
            return out
        except KeyError:
            raise HTTPException(404)
        except MekoError as e:
            raise HTTPException(502, str(e))

    @api.get("/api/memory")
    def memory():
        try:
            return app.memory_panels()
        except MekoError as e:
            return [{"title": "Meko unavailable", "datapack": "", "cards": [], "error": str(e)}]

    return api
