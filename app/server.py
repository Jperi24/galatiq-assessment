"""Local web server for the graph builder UI."""
import copy
import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import engine, llm, tools
from app.default_graph import DEFAULT_GRAPH, NEW_NODE

STATIC = Path(__file__).resolve().parent / "static"
GRAPH_FILE = tools.ROOT / "graph.json"

app = FastAPI(title="Invoice Flow Builder")


def load_graph():
    if GRAPH_FILE.exists():
        return json.loads(GRAPH_FILE.read_text())
    return copy.deepcopy(DEFAULT_GRAPH)


def save_graph(graph):
    GRAPH_FILE.write_text(json.dumps(graph, indent=2))


class Graph(BaseModel):
    nodes: list
    edges: list


class RunRequest(BaseModel):
    graph: Graph
    invoice: str


@app.get("/api/graph")
def get_graph():
    return {"graph": load_graph(), "new_node_code": NEW_NODE}


@app.put("/api/graph")
def put_graph(graph: Graph):
    save_graph(graph.model_dump())
    return {"ok": True}


@app.post("/api/graph/reset")
def reset_graph():
    graph = copy.deepcopy(DEFAULT_GRAPH)
    save_graph(graph)
    return {"graph": graph}


@app.get("/api/invoices")
def list_invoices():
    return sorted(p.name for p in tools.INVOICE_DIR.iterdir() if p.is_file())


@app.post("/api/run")
def run(request: RunRequest):
    path = (tools.INVOICE_DIR / request.invoice).resolve()
    if path.parent != tools.INVOICE_DIR.resolve() or not path.is_file():
        raise HTTPException(404, "Unknown invoice")
    tools.ensure_db()
    initial = {"invoice_path": str(path.relative_to(tools.ROOT))}

    def stream():
        for event in engine.run_stream(request.graph.model_dump(), initial):
            yield "data: %s\n\n" % json.dumps(event)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/status")
def status():
    return {"llm": llm.describe()}


@app.get("/api/ledger")
def get_ledger():
    return tools.ledger_rows()


@app.delete("/api/ledger")
def delete_ledger():
    tools.clear_ledger()
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(str(STATIC / "index.html"), headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
