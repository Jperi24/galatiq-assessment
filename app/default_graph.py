"""The starter invoice pipeline shown the first time the UI opens (and after Reset).

Each constant below is the Python source of one node, editable in the UI. Every node works on
rules alone; when an LLM is configured (see app/llm.py) the Ingest, Approve and Critique agents
also use it, with the rules kept as guardrails and as the fallback if the LLM call fails.
"""

INGEST = r'''from app import llm
from app.tools import normalize_invoice, parse_invoice

SYSTEM = """You extract data from a supplier invoice.
"total" is the final amount due and "currency" is USD unless the invoice says otherwise.
Read through OCR typos in numbers and labels (letter O for zero, misspelt field names), but copy
names exactly as written. Never invent a value: use null when the invoice does not state it.
If a field is present but malformed (for example a due date of "yesterday"), copy it as written."""

NULLABLE_TEXT = {"type": ["string", "null"]}
SCHEMA = llm.schema(
    invoice_number=NULLABLE_TEXT, vendor=NULLABLE_TEXT, due_date=NULLABLE_TEXT,
    currency={"type": "string"}, total={"type": ["number", "null"]},
    items={"type": "array", "items": llm.schema(
        item={"type": "string"}, quantity={"type": "integer"}, unit_price={"type": "number"})})


def squash(text):
    return "".join(str(text).lower().split())


def grounded_in(raw_text):
    """Self-correction check: every name the model returns must literally appear in the document."""
    document = squash(raw_text)

    def check(answer):
        names = [("vendor", answer["vendor"])] + [("item", line["item"]) for line in answer["items"]]
        for field, value in names:
            if value and squash(value) not in document:
                return "%s %r does not appear in the invoice text; copy names exactly as written" % (field, value)
        return None

    return check


def run(state):
    invoice, raw_text = parse_invoice(state["invoice_path"])
    method = "rules"
    # Structured files (JSON, CSV, XML) parse exactly; the LLM is for free text and PDFs.
    if llm.available() and invoice["format"] in ("txt", "pdf"):
        try:
            answer = llm.ask(SYSTEM, raw_text, SCHEMA, check=grounded_in(raw_text), log=print)
            invoice = normalize_invoice(answer, invoice["source_file"], invoice["format"])
            method = "llm"
        except llm.LLMError as exc:
            print("LLM extraction failed (%s); using the rule-based parse" % exc)
    print("Parsed %s from %s by %s: %d line item(s), total %s %s" % (
        invoice["invoice_number"], invoice["vendor"], method, len(invoice["items"]),
        invoice["total"], invoice["currency"]))
    return {"invoice": invoice, "raw_text": raw_text, "extraction_method": method}
'''

VALIDATE = r'''from app.tools import get_stock, parse_date, previous_payment


def run(state):
    invoice = state["invoice"]
    issues = []

    def flag(code, message):
        issues.append({"code": code, "message": message})
        print("FLAG " + message)

    # Data integrity
    if not invoice.get("invoice_number"):
        flag("missing_invoice_number", "Invoice number is missing")
    if not invoice.get("vendor"):
        flag("missing_vendor", "Vendor name is missing")
    if not invoice["items"]:
        flag("no_items", "No line items could be read")
    if parse_date(invoice.get("due_date")) is None:
        flag("invalid_due_date", "Due date %r is missing or not a date" % invoice.get("due_date"))
    if invoice.get("total") is None or invoice["total"] <= 0:
        flag("invalid_total", "Total %r is missing or not positive" % invoice.get("total"))
    if invoice.get("currency") != "USD":
        flag("unsupported_currency", "Invoice is in %s; payments are made in USD only" % invoice.get("currency"))

    # Duplicate: the same invoice number has already been paid (e.g. a PDF copy or a revision)
    earlier = previous_payment(invoice.get("invoice_number"))
    if earlier:
        flag("duplicate", "%s was already paid (%.2f on %s, file %s)%s" % (
            invoice["invoice_number"], earlier["amount"], earlier["at"][:10], earlier["source_file"],
            "; this is revision %s, handle the difference manually" % invoice["revision"] if invoice.get("revision") else ""))

    # Inventory: quantities are added up per item so split lines cannot hide an over-order
    requested = {}
    for line in invoice["items"]:
        quantity = line["quantity"]
        if quantity is None or quantity <= 0:
            flag("invalid_quantity", "%s has invalid quantity %r" % (line["item"], quantity))
            continue
        requested[line["item"]] = requested.get(line["item"], 0) + quantity
    for item, quantity in requested.items():
        stock = get_stock(item)
        if stock is None:
            flag("unknown_item", "%s is not in the inventory database" % item)
        elif stock == 0:
            flag("out_of_stock", "%s has zero stock (suspicious)" % item)
        elif quantity > stock:
            flag("exceeds_stock", "%s: %d requested, only %d in stock" % (item, quantity, stock))

    if not issues:
        print("All checks passed")
    return {"issues": issues, "valid": not issues}
'''

APPROVE = r'''import json

from app import llm
from app.tools import get_stock, vendor_history

THRESHOLD = 10000

SYSTEM = """You are the VP of Finance approving supplier invoices for payment.
You receive the extracted invoice, its raw text, the validation issues, and any objections from
a reviewer. Policy: reject when there is any validation issue. Weigh each reviewer objection and
reject only if it is material: evidence of fraud, or an error that changes what should be paid.
The total normally exceeds the sum of the line items by tax and shipping; check the raw text for
those lines before treating a difference as a discrepancy.
Your review covers the validation result, the arithmetic and the vendor's record. Screening the
wording of the invoice for fraud signals is the auditor's job, done after you: do not reject for
it yourself unless the auditor has raised it as an objection.
Before deciding, look up the vendor's payment history with the tool. Invoices over $10,000 need
extra scrutiny: also re-check the stock level of every item on them.
Keep "reasoning" to two sentences."""

SCHEMA = llm.schema(approved={"type": "boolean"}, reasoning={"type": "string"})

TOOLS = [
    llm.tool(get_stock, "Units in stock for an item; null means the item is unknown.", {"item": {"type": "string"}}),
    llm.tool(vendor_history, "Count of paid and rejected invoices for a vendor.", {"vendor": {"type": "string"}}),
]


def run(state):
    invoice = state["invoice"]
    round_no = state.get("review_round", 0) + 1
    # Hard blocks: validation issues and the rule-based critique findings. Objections raised by
    # the LLM auditor are advisory; the LLM approver weighs them below.
    objections = [i["message"] for i in state.get("issues", [])] + state.get("critique_blocking", [])
    total = invoice.get("total") or 0

    # Rule-based decision: always computed, and the guardrail for the LLM
    approved = not objections
    if approved:
        reasoning = "No validation issues."
        if total > THRESHOLD:
            reasoning += " Over $%d, so the critique must pass before payment." % THRESHOLD
    else:
        reasoning = "Rejected: " + "; ".join(objections)

    if llm.available():
        try:
            verdict = llm.ask(SYSTEM, json.dumps({"invoice": invoice, "issues": state.get("issues", []),
                                                  "reviewer_objections": state.get("critique", []),
                                                  "raw_text": state.get("raw_text", "")[:4000]}),
                              SCHEMA, tools=TOOLS, log=print)
            if verdict["approved"] and objections:
                print("GUARDRAIL the LLM approved despite open issues; the rules overrule it")
            else:
                approved, reasoning = verdict["approved"], verdict["reasoning"]
        except llm.LLMError as exc:
            print("LLM unavailable (%s); using the rule-based decision" % exc)

    print("Round %d: %s. %s" % (round_no, "APPROVE" if approved else "REJECT", reasoning))
    return {"approved": approved, "reasoning": reasoning, "review_round": round_no}
'''

CRITIQUE = r'''import json
import re

from app import llm

SYSTEM = """You are an internal auditor challenging a decision to PAY a supplier invoice.
Raise an objection only if it should block payment: a fraud signal in the invoice itself, or
arithmetic that is materially wrong. Tax and shipping lines legitimately add to the line-item sum.
Do not object to things this system cannot see or that are routine: missing purchase orders,
receipts or tax certificates, vendor master data (addresses, bank details), a new vendor, small
differences between payment terms and the due date, a low tax rate, or typos and OCR artifacts
that the extraction already corrected. Most invoices deserve no objection; an empty list is the
usual answer."""

SCHEMA = llm.schema(objections={"type": "array", "items": {"type": "string"}})


def run(state):
    """Second look at an approval. New findings send the invoice back to Approve."""
    if not state["approved"]:
        print("Already rejected, nothing to challenge")
        return {"needs_revision": False}

    invoice = state["invoice"]
    findings = []
    line_sum = sum((l["quantity"] or 0) * (l["unit_price"] or 0) for l in invoice["items"])
    total = invoice.get("total") or 0
    if line_sum and abs(total - line_sum) / line_sum > 0.15:
        findings.append("Total %.2f is more than 15%% away from the line items (%.2f)" % (total, line_sum))
    if re.search(r"urgent|wire transfer|pay immediately", state.get("raw_text", ""), re.I):
        findings.append("Invoice uses pressure language (urgent / wire transfer)")

    blocking = list(findings)  # rule findings always block; LLM findings below are advisory
    earlier = state.get("critique", [])
    if llm.available() and not earlier:  # one LLM audit per invoice, so the loop always terminates
        try:
            answer = llm.ask(SYSTEM, json.dumps({"invoice": invoice, "decision": state["reasoning"],
                                                 "raw_text": state.get("raw_text", "")[:4000]}),
                             SCHEMA, log=print)
            findings += [str(o) for o in answer["objections"]]
        except llm.LLMError as exc:
            print("LLM unavailable (%s); rule-based critique only" % exc)

    new = [f for f in findings if f not in earlier]
    for finding in new:
        print("CHALLENGE " + finding)
    if new:
        print("LOOP sending the invoice back to Approve for another round")
    else:
        print("Approval stands")
    return {"critique": earlier + new, "critique_blocking": blocking, "needs_revision": bool(new)}
'''

PAY = r'''from app.mcp_client import call_tool


def run(state):
    # The decision was made upstream; this node only executes it, through the payments MCP server.
    invoice = state["invoice"]
    result = call_tool("process_payment", {
        "invoice_number": invoice["invoice_number"], "vendor": invoice["vendor"], "amount": invoice["total"],
        "reasoning": state["reasoning"], "source_file": invoice["source_file"]}, log=print)
    print("Paid %.2f to %s" % (result["amount"], result["vendor"]))
    return {"status": "paid", "payment": result}
'''

REJECT = r'''from app.mcp_client import call_tool


def run(state):
    invoice = state["invoice"]
    call_tool("log_rejection", {
        "invoice_number": invoice["invoice_number"], "vendor": invoice["vendor"], "amount": invoice["total"],
        "reasoning": state["reasoning"], "source_file": invoice["source_file"]}, log=print)
    print("Rejected %s: %s" % (invoice["invoice_number"], state["reasoning"]))
    return {"status": "rejected"}
'''

NEW_NODE = '''def run(state):
    # `state` is a dict shared by every node. Return the keys you want to add or change.
    print("state keys:", sorted(state))
    return {}
'''


def _fn(node_id, label, description, code, x, y):
    return {"id": node_id, "type": "function", "position": {"x": x, "y": y},
            "data": {"label": label, "description": description, "code": code}}


def _edge(source, target, condition="", handles="rl"):
    return {"id": "%s->%s" % (source, target), "source": source, "target": target,
            "sourceHandle": handles[0], "targetHandle": handles[1], "data": {"condition": condition}}


DEFAULT_GRAPH = {
    "nodes": [
        {"id": "start", "type": "start", "position": {"x": 0, "y": 172}, "data": {"label": "Start"}},
        _fn("ingest", "Ingest", "Extract vendor, items, due date, total", INGEST, 130, 150),
        _fn("validate", "Validate", "Check data, duplicates and inventory", VALIDATE, 390, 150),
        _fn("approve", "Approve", "VP decision: rules plus LLM reasoning", APPROVE, 650, 150),
        _fn("critique", "Critique", "Challenge the approval; loop back if needed", CRITIQUE, 910, 150),
        _fn("pay", "Pay", "MCP tool: process_payment", PAY, 1190, 40),
        _fn("reject", "Reject", "MCP tool: log_rejection", REJECT, 1190, 260),
        {"id": "end", "type": "end", "position": {"x": 1450, "y": 172}, "data": {"label": "End"}},
    ],
    "edges": [
        _edge("start", "ingest"),
        _edge("ingest", "validate"),
        _edge("validate", "approve"),
        _edge("approve", "critique"),
        _edge("critique", "approve", "needs_revision and review_round < 3", "bb"),
        _edge("critique", "pay", "approved and not needs_revision"),
        _edge("critique", "reject"),
        _edge("pay", "end"),
        _edge("reject", "end"),
    ],
}
