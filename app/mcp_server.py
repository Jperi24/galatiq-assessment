"""MCP server exposing the payment-side actions as tools.

Speaks the Model Context Protocol over stdio (newline-delimited JSON-RPC 2.0), so any MCP client
can connect:  python -m app.mcp_server

Tools:
    process_payment   Pay an approved invoice through the (mock) banking API and record it.
    log_rejection     Record a rejected invoice with the reasoning.

Hand-written rather than built on the official `mcp` SDK because that SDK needs Python 3.10+.
It implements the parts of the protocol a tools-only server needs: initialize, ping,
tools/list and tools/call.
"""
import json
import sys

from app import tools

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_INFO = {"name": "invoice-payments", "version": "1.0.0"}

INVOICE_FIELDS = {
    "invoice_number": {"type": "string", "description": "e.g. INV-1001"},
    "vendor": {"type": "string"},
    "amount": {"type": "number", "description": "Invoice total in USD"},
    "reasoning": {"type": "string", "description": "Why the invoice was approved or rejected"},
    "source_file": {"type": "string", "description": "File the invoice was read from"},
}


def _schema(required):
    return {"type": "object", "properties": INVOICE_FIELDS, "required": required, "additionalProperties": False}


def _invoice(args):
    return {"invoice_number": args.get("invoice_number"), "vendor": args.get("vendor"),
            "total": args.get("amount"), "source_file": args.get("source_file")}


def process_payment(args):
    earlier = tools.previous_payment(args["invoice_number"])
    if earlier:  # the payment API itself refuses to pay an invoice twice
        raise ValueError("%s was already paid on %s" % (args["invoice_number"], earlier["at"]))
    if args["amount"] <= 0:
        raise ValueError("amount must be positive")
    result = tools.mock_payment(args["vendor"], args["amount"])
    if result.get("status") != "success":
        raise RuntimeError("bank declined the payment: %r" % result)
    tools.record_decision(_invoice(args), "paid", args.get("reasoning", ""))
    return {"status": "paid", "invoice_number": args["invoice_number"], "vendor": args["vendor"],
            "amount": args["amount"], "bank": result["status"]}


def log_rejection(args):
    tools.record_decision(_invoice(args), "rejected", args["reasoning"])
    return {"status": "rejected", "invoice_number": args.get("invoice_number"), "logged": True}


TOOLS = {
    "process_payment": {
        "fn": process_payment,
        "description": "Pay an approved invoice through the banking API and record it in the ledger. "
                       "Refuses an invoice number that has already been paid.",
        "inputSchema": _schema(["invoice_number", "vendor", "amount"]),
    },
    "log_rejection": {
        "fn": log_rejection,
        "description": "Record a rejected invoice and the reasoning in the ledger.",
        "inputSchema": _schema(["reasoning"]),
    },
}


def _check_arguments(schema, args):
    missing = [key for key in schema["required"] if args.get(key) is None]
    unknown = [key for key in args if key not in schema["properties"]]
    if missing or unknown:
        raise ValueError("invalid arguments (missing: %s; unknown: %s)" % (missing or "none", unknown or "none"))


def call_tool(params):
    name, args = params.get("name"), params.get("arguments") or {}
    if name not in TOOLS:
        raise KeyError(name)
    try:
        _check_arguments(TOOLS[name]["inputSchema"], args)
        result = TOOLS[name]["fn"](args)
        return {"content": [{"type": "text", "text": json.dumps(result)}], "structuredContent": result, "isError": False}
    except Exception as exc:  # tool failures are results the caller can read, not protocol errors
        return {"content": [{"type": "text", "text": "%s: %s" % (type(exc).__name__, exc)}], "isError": True}


def handle(message):
    """Returns the JSON-RPC response for a request, or None for a notification."""
    method, request_id = message.get("method"), message.get("id")
    if request_id is None:
        return None
    try:
        if method == "initialize":
            wanted = (message.get("params") or {}).get("protocolVersion")
            result = {"protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                      "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{"name": name, "description": spec["description"], "inputSchema": spec["inputSchema"]}
                                for name, spec in TOOLS.items()]}
        elif method == "tools/call":
            result = call_tool(message.get("params") or {})
        else:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found: %s" % method}}
    except KeyError as exc:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Unknown tool: %s" % exc}}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main():
    out = sys.stdout
    sys.stdout = sys.stderr  # stdout carries protocol messages only; stray prints go to stderr
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            response = handle(json.loads(line))
        except ValueError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if response is not None:
            out.write(json.dumps(response) + "\n")
            out.flush()


if __name__ == "__main__":
    main()
