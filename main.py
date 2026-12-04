"""Invoice pipeline entry point.

    python main.py                                                 # open the web UI in your browser
    python main.py --invoice_path=data/invoices/invoice_1001.txt   # process one invoice in the terminal
    python main.py --invoice_path=data/invoices                    # process a whole folder
    python main.py --invoice_path=... --ui                         # process, then open the web UI
    python main.py --reset-ledger ...                              # forget earlier payments first
"""
import argparse
import json
import socket
import sys
import threading
import warnings
import webbrowser
from datetime import datetime
from pathlib import Path

warnings.filterwarnings("ignore")  # dependency deprecation notices would drown the logs


def log(level, node, message):
    print("%s %-5s [%s] %s" % (datetime.now().isoformat(timespec="milliseconds"), level, node, message))


def process(graph, path):
    """Run the graph on one invoice, printing structured log lines. Returns the final state or None."""
    from app import engine

    labels = {n["id"]: (n.get("data") or {}).get("label", n["id"]) for n in graph["nodes"]}
    log("INFO", "run", "processing %s" % path.name)
    state = None
    for event in engine.run_stream(graph, {"invoice_path": str(path)}):
        kind = event["type"]
        if kind == "node_end":
            for line in event["logs"]:
                log("WARN" if line.startswith(("FLAG", "CHALLENGE", "RETRY", "GUARDRAIL")) else "INFO", labels[event["node"]], line)
            log("DEBUG", labels[event["node"]], "finished in %s ms, set %s" % (event["ms"], ", ".join(event["update"]) or "nothing"))
        elif kind == "node_error":
            log("ERROR", labels.get(event["node"], event["node"]), event["error"])
        elif kind == "warning":
            log("WARN", "graph", event["message"])
        elif kind == "done":
            if event["ok"]:
                state = event["state"]
                state.pop("raw_text", None)
            else:
                log("ERROR", "run", event["error"])
    return state


def run_headless(invoice_path):
    from app import llm, tools
    from app.server import load_graph

    target = Path(invoice_path).resolve()
    if target.is_dir():
        paths = sorted(p for p in target.iterdir() if p.is_file() and not p.name.startswith("."))
    elif target.is_file():
        paths = [target]
    else:
        sys.exit("Invoice not found: %s" % invoice_path)
    tools.ensure_db()
    info = llm.describe()
    log("INFO", "run", "LLM: %s" % (" then ".join(info["models"]) if info["enabled"]
                                    else "off (rules only; set XAI_API_KEY or ANTHROPIC_API_KEY to enable)"))
    graph = load_graph()
    results = [(path, process(graph, path)) for path in paths]

    if len(results) == 1:
        state = results[0][1]
        if state:
            print("\nResult:\n" + json.dumps(state, indent=2))
    else:
        print("\n%-28s %-10s %-10s %s" % ("file", "invoice", "status", "reasoning"))
        for path, state in results:
            invoice = (state or {}).get("invoice", {})
            print("%-28s %-10s %-10s %s" % (path.name, invoice.get("invoice_number") or "-",
                                            (state or {}).get("status", "ERROR"), (state or {}).get("reasoning", "")))
    return all(state for _, state in results)


def free_port(preferred):
    """The preferred port, or the next free one after it."""
    for port in range(preferred, preferred + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return port
    sys.exit("No free port between %d and %d" % (preferred, preferred + 19))


def run_ui(port, open_browser):
    import uvicorn

    port = free_port(port)
    url = "http://127.0.0.1:%d" % port
    print("Invoice Flow Builder is running at %s  (Ctrl+C to stop)" % url, flush=True)
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run("app.server:app", host="127.0.0.1", port=port, log_level="warning")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--invoice_path", help="Invoice file, or a folder of invoices, to process with the saved graph")
    parser.add_argument("--ui", action="store_true", help="Open the web UI (the default when no invoice is given)")
    parser.add_argument("--port", type=int, default=8000, help="Port for the web UI; the next free one is used if taken")
    parser.add_argument("--no-browser", action="store_true", help="Start the web UI without opening a browser tab")
    parser.add_argument("--reset-ledger", action="store_true", help="Clear the payment / rejection history first")
    args = parser.parse_args()
    if args.reset_ledger:
        from app import tools

        tools.clear_ledger()
    ok = True
    if args.invoice_path:
        ok = run_headless(args.invoice_path)
        if not args.ui:
            print("\nTo explore this in the web UI, run: python main.py")
            sys.exit(0 if ok else 1)
    run_ui(args.port, not args.no_browser)


if __name__ == "__main__":
    main()
