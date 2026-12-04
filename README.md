# Invoice Flow Builder

A multi-agent invoice processing system for the Galatiq case ([original brief](CASE_BRIEF.md)).
It reads an invoice in any of the sample formats, validates it against inventory, has a "VP" agent
approve or reject it with a critique loop, and pays or logs the rejection. The whole pipeline is a
LangGraph graph you can see, run and edit in a web UI.

![Demo: running one invoice through the review loop, reading the run log, editing an agent, and running every sample invoice](docs/demo.gif)

*One-minute walkthrough, recorded from the running app with Claude as the LLM. The batch run is time-lapsed.*

## Quick start

Requires Python 3.9 or newer.

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

`python main.py` starts the app and opens it in your browser (http://127.0.0.1:8000). No API key
is needed: without one the pipeline runs on its built-in rules. To switch the LLM agents on, copy
`.env.example` to `.env` and add a key (see [LLM setup](#llm-setup)).

## Using the UI

![The app after a run: the pipeline on the left with the path taken in green, the run log on the right](docs/screenshot.png)

- **Run** processes the invoice selected in the dropdown. Each agent lights up as it executes and
  the path taken through the graph turns green.
- **Run all** processes every sample invoice in order and lists the outcome of each. Click a row
  to open that invoice's run.
- **Run log** shows what each agent did, step by step: LLM calls, tool calls, structured outputs,
  self-corrections, validation flags, and MCP calls to the payment tools.
- **History** is the ledger of every payment and rejection, with the reasoning. An invoice number
  that was already paid is rejected as a duplicate, so use **Clear history** before re-running one.
- **Edit the pipeline**: drag nodes to move them, drag between handles to connect them, click a
  node to edit its Python, click an edge to give it a condition. **+ Add node** adds a new step and
  **Reset to starter** restores the original pipeline. Changes save automatically.

## Command line

```bash
python main.py --invoice_path=data/invoices/invoice_1001.txt   # one invoice
python main.py --invoice_path=data/invoices                    # every invoice, with a summary table
python main.py --reset-ledger --invoice_path=data/invoices     # same, starting from an empty history
```

Output is one timestamped log line per agent step, then the final state as JSON:

```
2026-12-04T10:59:31.756 WARN  [Validate] FLAG FakeItem has zero stock (suspicious)
2026-12-04T10:59:31.756 INFO  [Approve] Round 1: REJECT. Rejected: ...
```

## How it works

| Agent | What it does |
|---|---|
| **Ingest** | Extracts vendor, invoice number, due date, line items and total. JSON, CSV and XML are parsed exactly; free text and PDFs go to the LLM, with a rule-based parser as fallback. |
| **Validate** | Checks data integrity, currency, duplicates and stock levels against the SQLite inventory. Quantities are summed per item, so an order split across lines cannot hide an over-order. |
| **Approve** | The VP decision. Rules decide first; the LLM then reasons over the invoice, the flags and any objections, and can call tools to look up stock and the vendor's payment history. |
| **Critique** | Challenges an approval (arithmetic that does not add up, pressure language, anything the LLM auditor finds). An objection sends the invoice back to Approve for another round. |
| **Pay / Reject** | Execute the decision by calling `process_payment` or `log_rejection` on the payments MCP server, which writes the ledger. |

Agent capabilities, all visible in the Run log:

- **Tool use**: the Approve agent calls `get_stock` and `vendor_history` through the model's native
  function-calling interface.
- **Structured outputs**: every LLM reply is constrained to a JSON schema by the provider's API.
- **Self-correction**: a reply that fails a check (for example, a vendor name that does not appear
  in the document) is sent back to the model with the reason; and the Critique agent can return an
  approval to Approve.
- **Guardrails**: the LLM can reject what the rules would approve, but can never approve an invoice
  that has a validation issue. Paying is done by the graph, not by a tool the model can call.

### Results on the sample data

Starting from an empty history and processing the files in order:

| Outcome | Invoices |
|---|---|
| Paid | 1001, 1004, 1006, 1010, 1011, 1012, 1015 |
| Rejected: quantity exceeds stock | 1002, 1005, 1007, 1013 |
| Rejected: zero-stock item, invalid due date | 1003 |
| Rejected: item not in inventory | 1008, 1016 |
| Rejected: invalid data (negative quantity, no vendor) | 1009 |
| Rejected: invoice in EUR | 1014 |
| Rejected: duplicate of an invoice already paid | 1004 revised, and the second copies of 1011 and 1012 |
| Rejected after the review loop | 1017 |

`invoice_1017.txt` is not from the brief. I added it to show the review loop on real input: it
passes validation and is approved in round 1, the Critique agent then flags its "urgent, wire to
our new bank account" wording, and Approve rejects it in round 2.

## LLM setup

Put keys in `.env` (git-ignored) or the environment. Providers are tried in this order, and the
rules take over if none answers:

| Variable | Effect |
|---|---|
| `XAI_API_KEY` | Use xAI Grok (`grok-3`; change with `LLM_MODEL`). |
| `LLM_BASE_URL` | Use any OpenAI-compatible server instead, such as a local Ollama at `http://localhost:11434/v1`, to run LLM agents with no internet. |
| `ANTHROPIC_API_KEY` | Use Claude (`claude-sonnet-5-5`; change with `CLAUDE_MODEL`) when Grok is not configured or its call fails. |

## Business impact

The brief describes three problems: a 30% error rate, five-day delays, and frustrated stakeholders.

- **Errors**: extraction and validation are automatic and consistent, and the checks go beyond the
  brief's table. Duplicate invoices, a foreign-currency invoice and split-line over-orders are in
  the sample data and would each have caused a wrong payment.
- **Delays**: an invoice is decided in seconds (rules) or a few seconds per agent (LLM), with no
  email chain. Only rejections need a person, and each comes with its reason.
- **Trust**: every decision is logged with its reasoning, the Run log shows exactly what each agent
  did, and money only moves through one audited tool that refuses to pay the same invoice twice.

## Design decisions

- **Rules first, LLM on top.** The system must work with no internet, so every agent has a
  deterministic path. The LLM adds judgement where rules are weak (messy text, reasoning, audit).
- **LLM audit objections are advisory.** In testing, a strict auditor rejected clean invoices over
  trivia. Its objections now go to the approver to weigh; only validation issues and the rule-based
  critique are hard blocks.
- **Every failure ends in rejection.** There is no "hold for human review" queue; a rejection with
  its reasoning is the hand-off to a person.
- **The pipeline is data.** The graph and each node's code are editable in the UI and compiled to
  LangGraph on every run, so changing a rule or adding a step needs no redeploy.

## Tests

```bash
python -m pytest tests
```

The suite covers every sample invoice, duplicate handling, the critique loop, error handling, the
MCP payment tools, and the LLM path (tool calls, self-correction, provider fallback) against a
scripted local server, so it needs no API key or network.

## Known limitations

- The Grok path has only been tested against a scripted stand-in, not the live xAI API. The Claude
  path has been run live on all sample invoices.
- LLM decisions can vary between runs on borderline invoices.
- Node code edited in the UI runs as ordinary, unsandboxed Python on your machine.
- The MCP server and client are a small hand-written implementation of the protocol (stdio,
  tools only), because the official MCP SDK requires Python 3.10+ and this project supports 3.9.
- LangGraph is pinned to 0.6.x for the same reason.

## Project layout

```
main.py                 entry point (UI and command line)
app/default_graph.py    the starter pipeline: each agent's code and prompts
app/engine.py           compiles the UI graph to LangGraph and streams run events
app/tools.py            invoice parsing, inventory and ledger (SQLite), mock bank call
app/llm.py              LLM layer: providers, tool calling, structured output, self-correction
app/llm_claude.py       Claude provider (Anthropic SDK)
app/mcp_server.py       payments MCP server (process_payment, log_rejection)
app/mcp_client.py       MCP client used by the Pay and Reject nodes
app/server.py           web API for the UI
app/static/             the UI (no build step; libraries are vendored)
tests/                  test suite
data/invoices/          sample invoices from the brief, plus invoice_1017.txt (review-loop example)
```
