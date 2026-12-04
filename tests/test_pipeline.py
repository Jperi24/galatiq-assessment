"""End-to-end checks: every sample invoice, duplicates, the critique loop, graph errors and the LLM path."""
import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import engine, llm, tools
from app.default_graph import DEFAULT_GRAPH

INVOICES = tools.INVOICE_DIR


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "DB_PATH", tmp_path / "inventory.db")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    llm._skip_until.clear()


def run(path, graph=DEFAULT_GRAPH):
    events = list(engine.run_stream(graph, {"invoice_path": str(path)}))
    done = events[-1]
    assert done["type"] == "done"
    done["events"] = events
    return done, [e["node"] for e in events if e["type"] == "node_end"]


def codes(state):
    return {issue["code"] for issue in state["issues"]}


# file -> (status, issue codes that must be flagged)
EXPECTED = {
    "invoice_1001.txt": ("paid", set()),
    "invoice_1002.txt": ("rejected", {"exceeds_stock"}),
    "invoice_1003.txt": ("rejected", {"out_of_stock", "invalid_due_date"}),
    "invoice_1004.json": ("paid", set()),
    "invoice_1004_revised.json": ("paid", set()),  # fine on its own; a duplicate once INV-1004 is paid
    "invoice_1005.json": ("rejected", {"exceeds_stock"}),
    "invoice_1006.csv": ("paid", set()),
    "invoice_1007.csv": ("rejected", {"exceeds_stock"}),
    "invoice_1008.txt": ("rejected", {"unknown_item"}),
    "invoice_1009.json": ("rejected", {"invalid_quantity", "missing_vendor", "invalid_total", "invalid_due_date"}),
    "invoice_1010.txt": ("paid", set()),
    "invoice_1011.pdf": ("paid", set()),
    "invoice_1011.txt": ("paid", set()),
    "invoice_1012.pdf": ("paid", set()),
    "invoice_1012.txt": ("paid", set()),
    "invoice_1013.json": ("rejected", {"exceeds_stock"}),
    "invoice_1013.pdf": ("rejected", {"exceeds_stock"}),
    "invoice_1014.xml": ("rejected", {"unsupported_currency"}),
    "invoice_1015.csv": ("paid", set()),
    "invoice_1016.json": ("rejected", {"unknown_item"}),
    # Added to the brief's samples: passes validation, then the critique catches a payment-diversion request.
    "invoice_1017.txt": ("rejected", set()),
}


def test_every_sample_invoice_has_an_expectation():
    assert {p.name for p in INVOICES.iterdir() if p.is_file()} == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_sample_invoice(name):
    status, expected_codes = EXPECTED[name]
    done, _ = run(INVOICES / name)
    assert done["ok"], done.get("error")
    state = done["state"]
    assert state["status"] == status
    assert codes(state) == expected_codes
    rows = tools.ledger_rows()
    assert len(rows) == 1 and rows[0]["status"] == status and rows[0]["reasoning"]


@pytest.mark.parametrize("name, number, vendor, total, items", [
    ("invoice_1002.txt", "INV-1002", "Gadgets Co.", 15000.0, [("GadgetX", 20, 750.0)]),
    ("invoice_1008.txt", "INV-1008", "NoProd Industries", 9900.0, [("SuperGizmo", 12, 400.0), ("MegaSprocket", 6, 850.0)]),
    ("invoice_1012.pdf", "INV-1012", "QuickShip Distributers", 9975.0,
     [("WidgetA", 12, 250.0), ("WidgetB", 7, 500.0), ("GadgetX", 4, 750.0)]),
    ("invoice_1007.csv", "INV-1007", "MegaWidgets Corp", 15525.0,
     [("WidgetA", 20, 250.0), ("WidgetB", 15, 500.0), ("GadgetX", 3, 750.0)]),
    ("invoice_1014.xml", "INV-1014", "TechParts International", 4125.0, [("WidgetA", 4, 225.0), ("WidgetB", 6, 475.0)]),
])
def test_extraction_of_messy_formats(name, number, vendor, total, items):
    invoice, _ = tools.parse_invoice(INVOICES / name)
    assert (invoice["invoice_number"], invoice["vendor"], invoice["total"]) == (number, vendor, total)
    assert [(l["item"], l["quantity"], l["unit_price"]) for l in invoice["items"]] == items


def test_dates_are_normalised():
    assert tools.parse_invoice(INVOICES / "invoice_1012.txt")[0]["due_date"] == "2026-02-25"
    assert tools.parse_invoice(INVOICES / "invoice_1007.csv")[0]["due_date"] == "2026-02-28"
    assert tools.parse_invoice(INVOICES / "invoice_1010.txt")[0]["due_date"] == "2026-02-26"
    assert tools.parse_invoice(INVOICES / "invoice_1003.txt")[0]["due_date"] == "yesterday"


@pytest.mark.parametrize("first, second", [
    ("invoice_1011.txt", "invoice_1011.pdf"),
    ("invoice_1004.json", "invoice_1004_revised.json"),
    ("invoice_1001.txt", "invoice_1001.txt"),
])
def test_same_invoice_is_not_paid_twice(first, second):
    assert run(INVOICES / first)[0]["state"]["status"] == "paid"
    state = run(INVOICES / second)[0]["state"]
    assert state["status"] == "rejected" and codes(state) == {"duplicate"}
    assert [r["status"] for r in tools.ledger_rows()] == ["rejected", "paid"]


def test_added_sample_goes_round_the_review_loop():
    done, order = run(INVOICES / "invoice_1017.txt")
    assert order == ["ingest", "validate", "approve", "critique", "approve", "critique", "reject"]
    state = done["state"]
    assert state["valid"] and state["review_round"] == 2 and "pressure language" in state["reasoning"]


def test_split_lines_cannot_hide_an_over_order():
    # INV-1013: every line is within stock on its own; the totals per item are not.
    state = run(INVOICES / "invoice_1013.json")[0]["state"]
    assert len(state["issues"]) == 3


PRESSURE = """INVOICE

Vendor: Widgets Inc.
Invoice Number: INV-2001
Due Date: 2026-02-01

Items:
  WidgetA    qty: 2    unit price: $250.00

Total Amount: $500.00
Notes: URGENT - wire transfer preferred
"""


def test_critique_sends_an_approval_back(tmp_path):
    path = tmp_path / "pressure.txt"
    path.write_text(PRESSURE)
    done, order = run(path)
    assert order == ["ingest", "validate", "approve", "critique", "approve", "critique", "reject"]
    assert done["state"]["status"] == "rejected" and "pressure language" in done["state"]["reasoning"]


def test_node_error_is_reported_not_raised():
    graph = copy.deepcopy(DEFAULT_GRAPH)
    graph["nodes"][2]["data"]["code"] = "def run(state):\n    return 1 / 0\n"
    done, order = run(INVOICES / "invoice_1001.txt", graph)
    assert not done["ok"] and "ZeroDivisionError" in done["error"] and order == ["ingest"]
    assert tools.ledger_rows() == []


def test_unreadable_file_fails_cleanly(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json")
    done, _ = run(path)
    assert not done["ok"] and "Could not read broken.json" in done["error"]


def test_graph_without_start_is_rejected():
    graph = {"nodes": [n for n in DEFAULT_GRAPH["nodes"] if n["type"] != "start"], "edges": []}
    done, _ = run(INVOICES / "invoice_1001.txt", graph)
    assert not done["ok"] and "Start" in done["error"]


# ---------------------------------------------------------------- MCP payments server
def test_mcp_server_lists_its_tools():
    from app import mcp_client

    listed = {t["name"]: t for t in mcp_client.list_tools()}
    assert set(listed) == {"process_payment", "log_rejection"}
    assert listed["process_payment"]["inputSchema"]["required"] == ["invoice_number", "vendor", "amount"]


def test_payment_and_rejection_go_through_mcp():
    done, _ = run(INVOICES / "invoice_1001.txt")
    logs = [line for e in done["events"] if e["type"] == "node_end" for line in e["logs"]]
    assert any(line.startswith("MCP process_payment(") for line in logs)
    assert done["state"]["payment"] == {"status": "paid", "invoice_number": "INV-1001", "vendor": "Widgets Inc.",
                                        "amount": 5000.0, "bank": "success"}
    done, _ = run(INVOICES / "invoice_1016.json")
    assert any(line.startswith("MCP log_rejection(") for e in done["events"] if e["type"] == "node_end" for line in e["logs"])


def test_mcp_payment_tool_refuses_to_pay_twice():
    from app import mcp_client

    args = {"invoice_number": "INV-9", "vendor": "Acme", "amount": 10.0}
    assert mcp_client.call_tool("process_payment", args)["status"] == "paid"
    with pytest.raises(mcp_client.MCPError, match="already paid"):
        mcp_client.call_tool("process_payment", args)
    with pytest.raises(mcp_client.MCPError, match="invalid arguments"):
        mcp_client.call_tool("process_payment", {"vendor": "Acme"})
    assert len(tools.ledger_rows()) == 1


# ---------------------------------------------------------------- LLM path, against a scripted local server
class FakeLLM:
    """Minimal OpenAI-compatible /chat/completions server that replies from a script."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(body)
                reply = fake.replies.pop(0)
                message = reply if isinstance(reply, dict) else {"role": "assistant", "content": reply}
                data = json.dumps({"choices": [{"message": message}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/v1" % self.server.server_port


@pytest.fixture
def fake_llm(monkeypatch):
    servers = []

    def start(replies):
        server = FakeLLM(replies)
        servers.append(server)
        monkeypatch.setenv("LLM_BASE_URL", server.url)
        return server

    yield start
    for server in servers:
        server.server.shutdown()


def tool_call(name, **args):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


EXTRACTED = json.dumps({"invoice_number": "INV 1012", "vendor": "QuickShip Distributors", "due_date": "25-Feb-2026",
                        "currency": "USD", "total": 9975.0,
                        "items": [{"item": "Widget A", "quantity": 12, "unit_price": 250},
                                  {"item": "WidgetB", "quantity": 7, "unit_price": 500},
                                  {"item": "Gadget X", "quantity": 4, "unit_price": 750}]})


def test_llm_pipeline_with_self_correction_and_tool_use(fake_llm):
    server = fake_llm([
        "Sure! Here is the data you asked for.",              # ingest: not JSON -> must self-correct
        EXTRACTED,                                            # ingest: vendor "corrected" to a name not in the text
        EXTRACTED.replace("Distributors", "Distributers"),    # ingest: copied exactly as written
        tool_call("get_stock", item="GadgetX"),               # approve: calls a tool first
        '{"approved": true, "reasoning": "Stock covers the order and nothing is flagged."}',
        '{"objections": []}',                                 # critique
    ])
    done, order = run(INVOICES / "invoice_1012.txt")
    assert done["ok"], done.get("error")
    state = done["state"]
    assert state["extraction_method"] == "llm" and state["status"] == "paid"
    assert state["invoice"]["invoice_number"] == "INV-1012" and state["invoice"]["items"][0]["item"] == "WidgetA"
    assert state["reasoning"] == "Stock covers the order and nothing is flagged."
    assert order == ["ingest", "validate", "approve", "critique", "pay"]
    assert "not usable" in server.requests[1]["messages"][-1]["content"]      # the correction requests
    assert "does not appear in the invoice text" in server.requests[2]["messages"][-1]["content"]
    assert server.requests[0]["response_format"]["json_schema"]["schema"]["required"][0] == "invoice_number"
    logs = [line for e in done["events"] if e["type"] == "node_end" for line in e["logs"]]
    assert sum(line.startswith("RETRY") for line in logs) == 2 and any(line.startswith("TOOL get_stock") for line in logs)
    assert sum(line.startswith("OUTPUT") for line in logs) == 3
    tool_result = server.requests[4]["messages"][-1]
    assert tool_result["role"] == "tool" and json.loads(tool_result["content"]) == 5
    assert not server.replies


def test_llm_cannot_approve_over_validation_issues(fake_llm):
    fake_llm(['{"approved": true, "reasoning": "Looks fine to me."}'])
    state = run(INVOICES / "invoice_1016.json")[0]["state"]
    assert state["status"] == "rejected" and "WidgetC" in state["reasoning"]


def test_llm_objection_triggers_the_loop(fake_llm):
    fake_llm([
        '{"approved": true, "reasoning": "Clean invoice."}',
        '{"objections": ["Vendor address is a known mail drop"]}',
        '{"approved": false, "reasoning": "Auditor raised a mail-drop address."}',
    ])
    done, order = run(INVOICES / "invoice_1004.json")
    assert order == ["ingest", "validate", "approve", "critique", "approve", "critique", "reject"]
    assert done["state"]["reasoning"] == "Auditor raised a mail-drop address."


class ScriptedClaude:
    """Stands in for llm_claude.ClaudeChat so the provider chain can be tested offline."""
    replies, started = [], 0

    def __init__(self, system, user, reply_schema, tools):
        type(self).started += 1

    def send(self):
        return [], type(self).replies.pop(0)

    def add_tool_results(self, results):
        pass

    def add_correction(self, text):
        pass


def test_claude_takes_over_when_grok_fails(monkeypatch):
    from app import llm_claude

    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")  # Grok slot: nothing listens here
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    ScriptedClaude.replies = ['{"approved": true, "reasoning": "Claude checked it."}', '{"objections": []}']
    ScriptedClaude.started = 0
    monkeypatch.setattr(llm_claude, "ClaudeChat", ScriptedClaude)
    assert llm.providers() == ["grok", "claude"]
    done, _ = run(INVOICES / "invoice_1004.json")
    assert done["state"]["status"] == "paid" and done["state"]["reasoning"] == "Claude checked it."
    assert ScriptedClaude.started == 2 and not ScriptedClaude.replies


def test_pipeline_falls_back_to_rules_when_llm_is_down(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")  # nothing listens here
    state = run(INVOICES / "invoice_1001.txt")[0]["state"]
    assert state["status"] == "paid" and state["extraction_method"] == "rules"
