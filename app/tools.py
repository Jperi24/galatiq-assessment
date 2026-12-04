"""Tools that node functions can import: invoice parsing, inventory lookup, ledger, mock payment.

Everything here is local and deterministic (no network).
"""
import csv
import io
import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("INVOICE_DB") or ROOT / "inventory.db")
INVOICE_DIR = ROOT / "data" / "invoices"

SEED = [("WidgetA", 15), ("WidgetB", 10), ("GadgetX", 5), ("FakeItem", 0)]


# ---------------------------------------------------------------- database
def _connect():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE IF NOT EXISTS inventory (item TEXT PRIMARY KEY, stock INTEGER)")
    conn.executemany("INSERT OR IGNORE INTO inventory VALUES (?, ?)", SEED)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, invoice_number TEXT,"
        " vendor TEXT, amount REAL, status TEXT, reasoning TEXT, source_file TEXT)")
    conn.commit()
    return conn


def ensure_db():
    _connect().close()


def get_stock(item):
    """Return the stock level for an item, or None if the item is unknown."""
    conn = _connect()
    row = conn.execute("SELECT stock FROM inventory WHERE item = ?", (item,)).fetchone()
    conn.close()
    return row["stock"] if row else None


# ---------------------------------------------------------------- ledger
def record_decision(invoice, status, reasoning=""):
    """Log the outcome of an invoice ("paid" or "rejected") with its reasoning."""
    conn = _connect()
    conn.execute(
        "INSERT INTO ledger (at, invoice_number, vendor, amount, status, reasoning, source_file) VALUES (?,?,?,?,?,?,?)",
        (datetime.now().isoformat(timespec="seconds"), invoice.get("invoice_number"), invoice.get("vendor"),
         invoice.get("total"), status, reasoning, invoice.get("source_file")))
    conn.commit()
    conn.close()


def previous_payment(invoice_number):
    """The earlier payment for this invoice number, or None if it has never been paid."""
    if not invoice_number:
        return None
    conn = _connect()
    row = conn.execute("SELECT * FROM ledger WHERE invoice_number = ? AND status = 'paid' ORDER BY id LIMIT 1",
                       (invoice_number,)).fetchone()
    conn.close()
    return dict(row) if row else None


def vendor_history(vendor):
    """How many invoices from this vendor have been paid or rejected so far."""
    conn = _connect()
    rows = conn.execute("SELECT status, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS amount FROM ledger"
                        " WHERE vendor = ? GROUP BY status", (vendor,)).fetchall()
    conn.close()
    history = {"paid": 0, "rejected": 0, "total_paid": 0.0}
    for row in rows:
        history[row["status"]] = row["n"]
        if row["status"] == "paid":
            history["total_paid"] = row["amount"]
    return history


def ledger_rows(limit=200):
    conn = _connect()
    rows = [dict(r) for r in conn.execute("SELECT * FROM ledger ORDER BY id DESC LIMIT ?", (limit,))]
    conn.close()
    return rows


def clear_ledger():
    conn = _connect()
    conn.execute("DELETE FROM ledger")
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- payment
def mock_payment(vendor, amount):
    """Stand-in for the banking API."""
    return {"status": "success", "vendor": vendor, "amount": amount}


# ---------------------------------------------------------------- normalising
def _fix_ocr(value):
    """Letter O typed (or scanned) in place of zero next to a digit: '2O26' -> '2026'."""
    return re.sub(r"(?<=\d)[Oo]|[Oo](?=\d)", "0", str(value))


def _money(value):
    """'$3,500.O0' -> 3500.0"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^\d.\-]", "", _fix_ocr(value))
    try:
        return float(cleaned)
    except ValueError:
        return None


def _int(value):
    try:
        return int(float(_fix_ocr(value).strip()))
    except (TypeError, ValueError):
        return None


def _item_name(name):
    """'Widget A' / 'WidgetA (rush order)' -> 'WidgetA'."""
    return re.sub(r"\s+", "", re.sub(r"\(.*?\)", "", str(name or "")))


def parse_date(value):
    """Best-effort date parse; returns a date or None."""
    if not value:
        return None
    value = _fix_ocr(str(value).strip())
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y", "%B %d, %Y", "%b %d %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def normalize_invoice(raw, source_file=None, fmt=None):
    """Coerce an extracted invoice (from rules or from the LLM) into one canonical shape."""
    number = raw.get("invoice_number")
    if number:
        digits = re.search(r"\d{3,}", str(number))
        number = "INV-" + digits.group(0) if digits else str(number).strip()
    vendor = raw.get("vendor")
    if isinstance(vendor, dict):
        vendor = vendor.get("name")
    vendor = str(vendor).strip() if vendor else None
    due = raw.get("due_date")
    due = str(due).strip() if due else None
    parsed = parse_date(due)
    items = []
    for line in raw.get("items") or []:
        if not isinstance(line, dict):
            continue
        items.append({"item": _item_name(line.get("item")), "quantity": _int(line.get("quantity")),
                      "unit_price": _money(line.get("unit_price"))})
    return {"invoice_number": number or None, "vendor": vendor or None,
            "due_date": parsed.isoformat() if parsed else due, "items": items,
            "total": _money(raw.get("total")), "currency": str(raw.get("currency") or "USD").upper(),
            "revision": raw.get("revision") or None, "source_file": source_file, "format": fmt}


# ---------------------------------------------------------------- parsing
def read_text(path):
    """Raw text of an invoice file (PDFs are read with pdfplumber)."""
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        import pdfplumber

        with pdfplumber.open(str(path)) as pdf:
            return "\n".join((page.extract_text() or "") for page in pdf.pages)
    return path.read_text(errors="replace")


def _from_json(text):
    doc = json.loads(text)
    return {"invoice_number": doc.get("invoice_number"), "vendor": doc.get("vendor"),
            "due_date": doc.get("due_date"), "items": doc.get("line_items") or [],
            "total": doc.get("total"), "currency": doc.get("currency"), "revision": doc.get("revision")}


def _from_csv(text):
    rows = list(csv.reader(io.StringIO(text)))
    out = {"items": []}
    if not rows:
        return out
    header = [h.strip().lower() for h in rows[0]]
    if header[:2] == ["field", "value"]:  # key/value layout
        current = None
        for key, value in (r[:2] for r in rows[1:] if len(r) >= 2):
            key = key.strip().lower()
            if key == "item":
                current = {"item": value}
                out["items"].append(current)
            elif key in ("quantity", "unit_price") and current:
                current[key] = value
            elif key in ("invoice_number", "vendor", "due_date", "total", "currency"):
                out[key] = value
        return out
    col = {name: i for i, name in enumerate(header)}  # one row per line item
    for row in rows[1:]:
        if len(row) < len(header):
            continue
        if row[col["invoice number"]].strip():
            out["invoice_number"] = row[col["invoice number"]]
            out["vendor"] = row[col["vendor"]]
            out["due_date"] = row[col["due date"]]
            out["items"].append({"item": row[col["item"]], "quantity": row[col["qty"]],
                                 "unit_price": row[col["unit price"]]})
        elif row[-2].strip().lower().startswith("total"):
            out["total"] = row[-1]
    return out


def _from_xml(text):
    root = ET.fromstring(text)

    def find(tag):
        el = root.find(".//" + tag)
        return el.text.strip() if el is not None and el.text else None

    items = [{"item": el.findtext("name"), "quantity": el.findtext("quantity"),
              "unit_price": el.findtext("unit_price")} for el in root.findall(".//line_items/item")]
    return {"invoice_number": find("invoice_number"), "vendor": find("vendor"), "due_date": find("due_date"),
            "items": items, "total": find("total"), "currency": find("currency")}


_ITEM_PATTERNS = [
    re.compile(r"^\s*([A-Za-z][\w ]*?)\s+qty:?\s*(-?\d+)\s+(?:unit price:|@)\s*\$?([\d,.O]+)", re.I | re.M),
    re.compile(r"^\s*-\s*([A-Za-z]\w*)\s+x(\d+)\s+\$?([\d,.O]+)", re.M),
    re.compile(r"^\s*([A-Za-z][A-Za-z ]*?(?:\s*\([^)]*\))?)\s+(-?\d+)\s+\$([\d,.O]+)\s+\$[\d,.O]+", re.M),
]


def _from_text(text):
    def first(pattern):
        m = re.search(pattern, text, re.I | re.M)
        return m.group(1).strip() if m else None

    number = re.search(r"INV(?:OICE)?\s*(?:#|NO|NUMBER)?\s*:?\s*#?(?:INV)?[- ]?(\d{3,})", text, re.I)
    items = []
    for pattern in _ITEM_PATTERNS:
        items = [{"item": name, "quantity": qty, "unit_price": price} for name, qty, price in pattern.findall(text)]
        if items:
            break
    totals = (re.findall(r"(?<!sub)total[^:\n]*:\s*\$?([\d,.O]+)", text, re.I)
              or re.findall(r"^\s*(?:Amt|Amount)[^:\n]*:\s*\$?([\d,.O]+)", text, re.I | re.M))
    return {"invoice_number": number.group(1) if number else None,
            "vendor": (first(r"^\s*(?:Vendor|Vndr):\s*(.+?)(?:\s+Due:.*)?$")
                       or first(r"^\s*FROM:\s*(?!\S+@)(.+?)\s*$")),
            "due_date": first(r"\bDue(?: Date| Dt)?:\s*(.+?)\s*$"),
            "items": items, "total": totals[-1] if totals else None,
            "currency": "EUR" if re.search(r"€|\bEUR\b", text) else "USD"}


def parse_invoice(path):
    """Rule-based extraction from any sample format. Returns (invoice, raw_text)."""
    path = Path(path)
    if not path.is_absolute():
        path = ROOT / path
    text = read_text(path)
    fmt = path.suffix.lower().lstrip(".")
    parser = {"json": _from_json, "csv": _from_csv, "xml": _from_xml}.get(fmt, _from_text)
    try:
        raw = parser(text)
    except (ValueError, KeyError, ET.ParseError) as exc:
        raise ValueError("Could not read %s as %s: %s" % (path.name, fmt or "text", exc))
    return normalize_invoice(raw, source_file=path.name, fmt=fmt), text
