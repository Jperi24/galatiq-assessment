"""Turns the graph drawn in the UI (JSON) into a LangGraph StateGraph and runs it.

Graph JSON:
  nodes: [{id, type: "start" | "end" | "function", position, data: {label, description, code}}]
  edges: [{id, source, target, data: {condition}}]

Each function node holds Python source defining `run(state) -> dict`. The returned dict is
merged into the shared state. An edge with a condition (a Python expression over the state)
is followed when it is true; edges without a condition are the "else" branch when the node
also has conditional edges, and are always followed otherwise.
"""
import json
import queue
import threading
import time
import traceback
import warnings
from typing import Annotated, TypedDict

import langchain_core.messages  # noqa: F401  (installs langchain's own warning filters first)

with warnings.catch_warnings():  # then silence the deprecation notice langgraph triggers on import
    warnings.simplefilter("ignore")
    from langgraph.graph import END, START, StateGraph

RECURSION_LIMIT = 50


def _merge(left, right):
    return {**left, **right}


class FlowState(TypedDict):
    data: Annotated[dict, _merge]


class GraphError(Exception):
    def __init__(self, message, node=None):
        super().__init__(message)
        self.node = node


_local = threading.local()


def _node_print(*args, **kwargs):
    sink = getattr(_local, "logs", None)
    text = kwargs.get("sep", " ").join(str(a) for a in args)
    if sink is not None:
        sink.append(text)
    else:
        print(text)


def _jsonable(value):
    return json.loads(json.dumps(value, default=str))


def _compile_function(node):
    code = (node.get("data") or {}).get("code") or ""
    namespace = {"__name__": "node_" + node["id"], "print": _node_print}
    try:
        exec(compile(code, "<node %s>" % node["id"], "exec"), namespace)
    except Exception as exc:
        raise GraphError("%s: %s" % (type(exc).__name__, exc), node["id"])
    fn = namespace.get("run")
    if not callable(fn):
        raise GraphError("Node code must define a function `run(state)`.", node["id"])
    return fn


def build(spec, emit=lambda event: None):
    """Compile the UI graph into a LangGraph runnable. Returns (compiled, warnings)."""
    nodes = {n["id"]: n for n in spec.get("nodes", [])}
    edges = [e for e in spec.get("edges", []) if e.get("source") in nodes and e.get("target") in nodes]
    starts = [n for n in nodes.values() if n.get("type") == "start"]
    if len(starts) != 1:
        raise GraphError("The graph needs exactly one Start node.")
    start_id = starts[0]["id"]

    outgoing = {}
    for edge in edges:
        outgoing.setdefault(edge["source"], []).append(edge)

    reachable, frontier = set(), [start_id]
    while frontier:
        current = frontier.pop()
        if current in reachable:
            continue
        reachable.add(current)
        frontier.extend(e["target"] for e in outgoing.get(current, []))

    functions = [n for n in nodes.values() if n.get("type") == "function"]
    active = [n for n in functions if n["id"] in reachable]
    warnings = ["Node '%s' is not connected to Start and was skipped." % (n.get("data") or {}).get("label", n["id"])
                for n in functions if n["id"] not in reachable]
    if not active:
        raise GraphError("Connect Start to at least one function node.")

    def name_of(node_id):
        return END if nodes[node_id].get("type") == "end" else node_id

    graph = StateGraph(FlowState)

    def make_node(node):
        fn = _compile_function(node)
        node_id = node["id"]

        def wrapped(state):
            emit({"type": "node_start", "node": node_id})
            logs = []
            _local.logs = logs
            began = time.perf_counter()
            try:
                update = fn(dict(state["data"]))
                if update is None:
                    update = {}
                if not isinstance(update, dict):
                    raise TypeError("run(state) must return a dict, got %s" % type(update).__name__)
                update = _jsonable(update)
            except Exception as exc:
                emit({"type": "node_error", "node": node_id, "logs": logs,
                      "error": "%s: %s" % (type(exc).__name__, exc),
                      "traceback": traceback.format_exc(limit=-3)})
                raise
            finally:
                _local.logs = None
            emit({"type": "node_end", "node": node_id, "update": update, "logs": logs,
                  "ms": round((time.perf_counter() - began) * 1000, 1)})
            return {"data": update}

        return wrapped

    def make_router(source_id):
        outs = outgoing.get(source_id, [])
        conditional = [e for e in outs if ((e.get("data") or {}).get("condition") or "").strip()]
        plain = [e for e in outs if e not in conditional]

        def router(state):
            data = state["data"]
            taken = []
            for edge in conditional:
                expression = edge["data"]["condition"].strip()
                try:
                    result = eval(expression, {"state": data}, dict(data))
                except Exception as exc:
                    message = "Edge condition `%s` failed: %s: %s" % (expression, type(exc).__name__, exc)
                    emit({"type": "node_error", "node": source_id, "error": message, "logs": []})
                    raise GraphError(message, source_id)
                if result:
                    taken.append(edge)
            if not taken:
                taken = plain
            emit({"type": "route", "source": source_id, "edges": [e["id"] for e in taken],
                  "targets": [e["target"] for e in taken]})
            targets = [name_of(e["target"]) for e in taken]
            return targets or END

        destinations = sorted({name_of(e["target"]) for e in outs} | {END})
        return router, destinations

    for node in active:
        graph.add_node(node["id"], make_node(node))
    for source in [START] + [n["id"] for n in active]:
        router, destinations = make_router(start_id if source == START else source)
        graph.add_conditional_edges(source, router, destinations)

    return graph.compile(), warnings


def run_stream(spec, initial_state):
    """Run the graph in a worker thread, yielding events as they happen."""
    events = queue.Queue()
    counter = {"seq": 0}

    def emit(event):
        counter["seq"] += 1
        event["seq"] = counter["seq"]
        events.put(event)

    def worker():
        try:
            compiled, warnings = build(spec, emit)
            for warning in warnings:
                emit({"type": "warning", "message": warning})
            result = compiled.invoke({"data": dict(initial_state)}, {"recursion_limit": RECURSION_LIMIT})
            emit({"type": "done", "ok": True, "state": _jsonable(result["data"])})
        except Exception as exc:
            emit({"type": "done", "ok": False, "node": getattr(exc, "node", None),
                  "error": "%s: %s" % (type(exc).__name__, exc)})
        finally:
            events.put(None)

    threading.Thread(target=worker, daemon=True).start()
    while True:
        event = events.get()
        if event is None:
            return
        yield event
