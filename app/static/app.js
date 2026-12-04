/* Invoice Flow Builder: drag nodes, wire edges, edit each node's Python, run on an invoice. */
(function () {
  const { useState, useEffect, useRef, useCallback, useMemo, createContext, useContext } = React;
  const RF = window.ReactFlow;
  const html = htm.bind(React.createElement);

  const RunCtx = createContext({ nodes: {} });
  // Every function node has a handle on each side; any handle can start or end an edge.
  const SIDES = [["l", RF.Position.Left], ["r", RF.Position.Right], ["t", RF.Position.Top], ["b", RF.Position.Bottom]];

  // ------------------------------------------------------------------ nodes
  function FnNode({ id, data, selected }) {
    const st = useContext(RunCtx).nodes[id] || {};
    const cls = "fn-node " + (st.status || "") + (selected ? " selected" : "");
    const meta = [st.count > 1 ? "×" + st.count : null, st.ms != null ? st.ms + " ms" : null].filter(Boolean).join("  ");
    return html`
      <div class=${cls}>
        ${SIDES.map(([hid, pos]) => html`<${RF.Handle} key=${hid} id=${hid} type="source" position=${pos} />`)}
        <div class="fn-head">
          <span class="dot"></span>
          <span class="fn-title">${data.label || id}</span>
          <span class="fn-meta">${meta}</span>
        </div>
        ${data.description ? html`<div class="fn-desc">${data.description}</div>` : null}
      </div>`;
  }

  function TermNode({ id, data, type, selected }) {
    const st = useContext(RunCtx).nodes[id] || {};
    const cls = "term-node " + (st.status || "") + (selected ? " selected" : "");
    return html`
      <div class=${cls}>
        ${type === "end" ? html`<${RF.Handle} id="l" type="source" position=${RF.Position.Left} isConnectableStart=${false} />` : null}
        ${data.label}
        ${type === "start" ? html`<${RF.Handle} id="r" type="source" position=${RF.Position.Right} />` : null}
      </div>`;
  }

  const nodeTypes = { function: FnNode, start: TermNode, end: TermNode };

  const toFlowNode = (n) => ({ ...n, deletable: n.type === "function" });
  const toFlowEdge = (e) => ({ ...e, sourceHandle: e.sourceHandle || "r", targetHandle: e.targetHandle || "l", data: e.data || { condition: "" } });
  const serialize = (nodes, edges) => ({
    nodes: nodes.map((n) => ({ id: n.id, type: n.type, position: n.position, data: n.data })),
    edges: edges.map((e) => ({ id: e.id, source: e.source, target: e.target, sourceHandle: e.sourceHandle, targetHandle: e.targetHandle,
      data: e.data || { condition: "" } })),
  });

  // ------------------------------------------------------------------ code editor
  function CodeEditor({ value, onChange }) {
    const ref = useRef(null);
    const onKeyDown = (ev) => {
      if (ev.key !== "Tab") return;
      ev.preventDefault();
      const el = ev.target, start = el.selectionStart, end = el.selectionEnd;
      onChange(value.slice(0, start) + "    " + value.slice(end));
      requestAnimationFrame(() => { el.selectionStart = el.selectionEnd = start + 4; });
    };
    return html`<textarea ref=${ref} class="code" spellcheck=${false} value=${value}
      onChange=${(ev) => onChange(ev.target.value)} onKeyDown=${onKeyDown}></textarea>`;
  }

  // ------------------------------------------------------------------ inspector
  function Inspector({ node, edge, labels, patchNode, patchEdge, remove }) {
    if (node && node.type === "function") {
      return html`
        <div class="pane">
          <div class="field">
            <label>Name</label>
            <input type="text" value=${node.data.label || ""} onChange=${(e) => patchNode(node.id, { label: e.target.value })} />
          </div>
          <div class="field">
            <label>Description</label>
            <input type="text" value=${node.data.description || ""} onChange=${(e) => patchNode(node.id, { description: e.target.value })} />
          </div>
          <div class="field grow">
            <label>Python function. Define <code>run(state)</code> and return the keys to add or change.</label>
            <${CodeEditor} value=${node.data.code || ""} onChange=${(code) => patchNode(node.id, { code })} />
          </div>
          <div class="row">
            <span class="help">id: <code>${node.id}</code></span>
            <span class="spacer"></span>
            <button class="btn danger" onClick=${remove}>Delete node</button>
          </div>
        </div>`;
    }
    if (node) {
      return html`<div class="pane"><div class="empty">${node.type === "start"
        ? "Start. Drag from its handle to the first node to run."
        : "End. Connect any node here to finish the run."}</div></div>`;
    }
    if (edge) {
      return html`
        <div class="pane">
          <div class="help">Edge <b>${labels[edge.source]}</b> → <b>${labels[edge.target]}</b></div>
          <div class="field">
            <label>Condition (Python expression over the state). Leave empty for "always" / "else".</label>
            <input type="text" placeholder="e.g. approved and invoice['total'] < 10000" value=${(edge.data && edge.data.condition) || ""}
              onChange=${(e) => patchEdge(edge.id, { condition: e.target.value })} />
          </div>
          <div class="help">State keys are available as plain names, and the whole dict as <code>state</code>.
            Every true condition is followed. Edges with no condition are followed only when no condition on that node is true.</div>
          <div class="row"><span class="spacer"></span><button class="btn danger" onClick=${remove}>Delete edge</button></div>
        </div>`;
    }
    return html`<div class="pane"><div class="empty">
      Select a node to edit its function, or an edge to set its condition.<br /><br />
      Drag nodes to move them. Drag from any handle on a node to a handle on another node to connect them.
      Backspace deletes the selection.</div></div>`;
  }

  // ------------------------------------------------------------------ run log
  // Log lines that start with one of these words are agent steps and get a labelled chip.
  const STEP = {
    LLM: ["LLM call", "llm"], TOOL: ["Tool call", "tool"], MCP: ["MCP tool call", "tool"], OUTPUT: ["Structured output", "output"],
    RETRY: ["Self-correction", "warn"], LOOP: ["Review loop", "warn"], GUARDRAIL: ["Guardrail", "warn"],
    FLAG: ["Flag", "bad"], CHALLENGE: ["Challenge", "bad"],
  };
  function splitStep(line) {
    const space = line.indexOf(" "), word = space === -1 ? line : line.slice(0, space);
    return STEP[word] ? { step: STEP[word], word, text: space === -1 ? "" : line.slice(space + 1) } : { text: line };
  }
  function pretty(text) {
    try { return JSON.stringify(JSON.parse(text), null, 2); } catch (e) { return text; }
  }
  function LogLine({ line }) {
    const { step, word, text } = splitStep(line);
    if (!step) return html`<div class="line">${line}</div>`;
    return html`<div class=${"line step " + step[1]}>
      <span class="chip">${step[0]}</span>
      ${word === "OUTPUT" ? html`<pre class="json">${pretty(text)}</pre>` : html`<span class="step-text">${text}</span>`}
    </div>`;
  }
  function summarize(entries) {
    const count = (word) => entries.reduce((n, e) => n + (e.logs || []).filter((l) => l.startsWith(word + " ")).length, 0);
    return [[count("LLM"), "LLM call"], [count("TOOL"), "tool call"], [count("MCP"), "MCP call"], [count("OUTPUT"), "structured output"],
            [count("RETRY"), "self-correction"], [count("LOOP"), "review loop"]]
      .map(([n, label]) => html`<span class=${"pill" + (n ? " paid" : "")} key=${label}>${n} ${label}${n === 1 ? "" : "s"}</span>`);
  }

  function RunLog({ run, labels }) {
    if (!run.entries.length && !run.running && !run.result) {
      return html`<div class="pane"><div class="empty">Pick an invoice and press Run. Each node lights up as it executes.</div></div>`;
    }
    const result = run.result;
    const state = result && result.state ? { ...result.state } : null;
    if (state) delete state.raw_text;
    return html`
      <div class="pane">
        ${result ? html`<div class=${"banner " + (result.ok ? "ok" : "fail")}>
          <b>${result.ok ? "Run finished" + (state && state.status ? ": " + state.status : "") : "Run failed"}</b>
          ${result.ok ? (state && state.reasoning) || "" : result.error}
        </div>` : html`<div class="banner"><b>Running ${run.invoice}…</b></div>`}
        <div class="summary">${summarize(run.entries)}</div>
        ${run.entries.map((entry, i) => entry.kind === "route"
          ? html`<div class="route" key=${i}>↳ ${entry.targets.length ? entry.targets.map((t) => labels[t] || t).join(", ") : "end (no outgoing edge)"}</div>`
          : entry.kind === "warning"
          ? html`<div class="log" key=${i}>${entry.message}</div>`
          : html`<div class=${"log" + (entry.error ? " error" : "")} key=${i}>
              <div class="log-head"><b>${labels[entry.node] || entry.node}</b><span>${entry.ms != null ? entry.ms + " ms" : ""}</span></div>
              ${entry.logs && entry.logs.length ? html`<div class="lines">${entry.logs.map((line, j) => html`<${LogLine} key=${j} line=${line} />`)}</div>` : null}
              ${entry.error ? html`<pre class="err">${entry.traceback || entry.error}</pre>` : null}
              ${entry.update && Object.keys(entry.update).length ? html`<details>
                <summary>state changes: ${Object.keys(entry.update).join(", ")}</summary>
                <pre>${JSON.stringify(trim(entry.update), null, 2)}</pre></details>` : null}
            </div>`)}
        ${state ? html`<details open><summary>Final state</summary><pre class="state">${JSON.stringify(state, null, 2)}</pre></details>` : null}
      </div>`;
  }
  // ------------------------------------------------------------------ history (ledger)
  function History({ rows, clear }) {
    if (!rows.length) {
      return html`<div class="pane"><div class="empty">No invoices processed yet. Every payment and rejection is logged here,
        and an invoice number that was already paid is rejected as a duplicate.</div></div>`;
    }
    const paid = rows.filter((r) => r.status === "paid");
    return html`
      <div class="pane">
        <div class="row">
          <span class="help">${paid.length} paid ($${paid.reduce((sum, r) => sum + (r.amount || 0), 0).toLocaleString()}), ${rows.length - paid.length} rejected</span>
          <span class="spacer"></span>
          <button class="btn danger" onClick=${clear}>Clear history</button>
        </div>
        ${rows.map((r) => html`<div class="log" key=${r.id}>
          <div class="log-head"><b>${r.invoice_number || "(no number)"} · ${r.vendor || "unknown vendor"}</b>
            <span class=${"pill " + r.status}>${r.status}</span></div>
          <div class="help">${r.amount != null ? "$" + r.amount.toLocaleString() : "no amount"} · ${r.source_file} · ${(r.at || "").replace("T", " ")}</div>
          <pre>${r.reasoning}</pre>
        </div>`)}
      </div>`;
  }

  // ------------------------------------------------------------------ run all (batch)
  function Batch({ batch, runAll, busy, open }) {
    if (!batch) {
      return html`<div class="pane"><div class="empty">
        Process every sample invoice in one go and see the outcome of each.<br /><br />
        <button class="btn primary" disabled=${busy} onClick=${runAll}>▶▶ Run all</button></div></div>`;
    }
    const outcome = (row) => (!row.run.result || !row.run.result.ok) ? "failed" : ((row.run.result.state || {}).status || "done");
    const tally = { paid: 0, rejected: 0, failed: 0 };
    let paidTotal = 0, seconds = 0;
    batch.rows.forEach((row) => {
      const status = outcome(row), state = (row.run.result && row.run.result.state) || {};
      tally[status] = (tally[status] || 0) + 1;
      if (status === "paid") paidTotal += (state.invoice || {}).total || 0;
      seconds += row.run.seconds || 0;
    });
    const done = batch.rows.length;
    return html`
      <div class="pane">
        <div class=${"banner" + (batch.running ? "" : tally.failed ? " fail" : " ok")}>
          <b>${batch.running ? "Running " + (done + 1) + " of " + batch.total + "…"
            : (batch.stopped ? "Stopped after " : "Finished ") + done + " of " + batch.total + " invoices"}</b>
          <div class="progress"><div style=${{ width: (100 * done / batch.total) + "%" }}></div></div>
        </div>
        <div class="summary">
          <span class="pill paid">${tally.paid} paid · $${paidTotal.toLocaleString()}</span>
          <span class="pill rejected">${tally.rejected} rejected</span>
          ${tally.failed ? html`<span class="pill rejected">${tally.failed} failed</span>` : null}
          <span class="pill">${seconds.toFixed(1)} s</span>
        </div>
        ${batch.rows.map((row) => {
          const status = outcome(row), result = row.run.result || {}, state = result.state || {}, inv = state.invoice || {};
          return html`<div class="log clickable" key=${row.name} onClick=${() => open(row)} title="Open this run's log">
            <div class="log-head"><b>${row.name}</b><span class=${"pill " + (status === "paid" ? "paid" : "rejected")}>${status}</span></div>
            <div class="help">${inv.invoice_number || "no number"} · ${inv.vendor || "unknown vendor"} · ${inv.total != null ? "$" + inv.total.toLocaleString() : "no amount"}
              ${(state.issues || []).length ? " · " + state.issues.map((i) => i.code).join(", ") : ""}</div>
            <div class="reason">${result.ok ? state.reasoning : result.error}</div>
          </div>`;
        })}
      </div>`;
  }

  function trim(update) {
    const out = { ...update };
    if (typeof out.raw_text === "string" && out.raw_text.length > 300) out.raw_text = out.raw_text.slice(0, 300) + "…";
    return out;
  }

  // ------------------------------------------------------------------ app
  const EMPTY_RUN = { running: false, invoice: "", nodes: {}, edges: {}, entries: [], result: null };

  function App() {
    const [nodes, setNodes, onNodesChange] = RF.useNodesState([]);
    const [edges, setEdges, onEdgesChange] = RF.useEdgesState([]);
    const [loaded, setLoaded] = useState(false);
    const [invoices, setInvoices] = useState([]);
    const [invoice, setInvoice] = useState("");
    const [selection, setSelection] = useState({ node: null, edge: null });
    const [tab, setTab] = useState("inspector");
    const [run, setRun] = useState(EMPTY_RUN);
    const [saved, setSaved] = useState("");
    const [ledger, setLedger] = useState([]);
    const [busy, setBusy] = useState(false);
    const [batch, setBatch] = useState(null);
    const stopBatch = useRef(false);
    const [llm, setLlm] = useState(null);
    const refreshLedger = () => fetch("/api/ledger").then((r) => r.json()).then(setLedger);
    const clearLedger = () => {
      if (!window.confirm("Clear the payment and rejection history? Already-paid invoices can then be paid again.")) return;
      fetch("/api/ledger", { method: "DELETE" }).then(refreshLedger);
    };
    const newCode = useRef("def run(state):\n    return {}\n");
    const flow = RF.useReactFlow();

    const load = (graph) => { setNodes(graph.nodes.map(toFlowNode)); setEdges(graph.edges.map(toFlowEdge)); };

    useEffect(() => {
      fetch("/api/graph").then((r) => r.json()).then((d) => {
        newCode.current = d.new_node_code; load(d.graph); setLoaded(true);
        setTimeout(() => flow.fitView({ padding: 0.15 }), 50);
      });
      fetch("/api/invoices").then((r) => r.json()).then((list) => { setInvoices(list); setInvoice(list[0] || ""); });
      fetch("/api/status").then((r) => r.json()).then((d) => setLlm(d.llm));
      refreshLedger();
    }, []);

    // autosave (debounced)
    const graphJson = useMemo(() => JSON.stringify(serialize(nodes, edges)), [nodes, edges]);
    useEffect(() => {
      if (!loaded) return;
      setSaved("Saving…");
      const timer = setTimeout(() => {
        fetch("/api/graph", { method: "PUT", headers: { "Content-Type": "application/json" }, body: graphJson })
          .then((r) => setSaved(r.ok ? "Saved" : "Save failed")).catch(() => setSaved("Save failed"));
      }, 600);
      return () => clearTimeout(timer);
    }, [graphJson, loaded]);

    const labels = useMemo(() => Object.fromEntries(nodes.map((n) => [n.id, n.data.label || n.id])), [nodes]);
    const selectedNode = nodes.find((n) => n.id === selection.node) || null;
    const selectedEdge = edges.find((e) => e.id === selection.edge) || null;

    const patchNode = (id, patch) => setNodes((ns) => ns.map((n) => (n.id === id ? { ...n, data: { ...n.data, ...patch } } : n)));
    const patchEdge = (id, patch) => setEdges((es) => es.map((e) => (e.id === id ? { ...e, data: { ...e.data, ...patch } } : e)));

    const typeOf = (id) => (flow.getNode(id) || {}).type;
    const isValidConnection = useCallback((conn) =>
      conn.source !== conn.target && typeOf(conn.source) !== "end" && typeOf(conn.target) !== "start", []);
    const onConnect = useCallback((conn) => {
      if (!isValidConnection(conn)) return;
      setEdges((es) => es.some((e) => e.source === conn.source && e.target === conn.target) ? es
        : es.concat({ id: conn.source + "->" + conn.target, source: conn.source, target: conn.target,
            sourceHandle: conn.sourceHandle, targetHandle: conn.targetHandle, data: { condition: "" } }));
    }, []);

    const onSelectionChange = useCallback(({ nodes: ns, edges: es }) => {
      const next = { node: ns[0] ? ns[0].id : null, edge: !ns[0] && es[0] ? es[0].id : null };
      setSelection(next);
      if (next.node || next.edge) setTab("inspector");
    }, []);

    const addNode = () => {
      let i = 1;
      while (nodes.some((n) => n.id === "node_" + i)) i++;
      const id = "node_" + i;
      const pane = document.querySelector(".canvas").getBoundingClientRect();
      const position = flow.screenToFlowPosition({ x: pane.left + pane.width / 2 - 100, y: pane.top + pane.height / 2 - 40 });
      setNodes((ns) => ns.map((n) => ({ ...n, selected: false })).concat({
        id, type: "function", position, selected: true, deletable: true,
        data: { label: "New node " + i, description: "", code: newCode.current },
      }));
      setEdges((es) => es.map((e) => ({ ...e, selected: false })));
    };

    const removeSelected = () => {
      if (selectedNode) flow.deleteElements({ nodes: [{ id: selectedNode.id }] });
      else if (selectedEdge) flow.deleteElements({ edges: [{ id: selectedEdge.id }] });
    };

    const reset = () => {
      if (!window.confirm("Replace the current graph with the starter invoice pipeline?")) return;
      fetch("/api/graph/reset", { method: "POST" }).then((r) => r.json()).then((d) => {
        load(d.graph); setRun(EMPTY_RUN); setTimeout(() => flow.fitView({ padding: 0.15 }), 50);
      });
    };

    // ---- run: stream events and light up nodes / edges
    const apply = (prev, ev) => {
      const next = { ...prev, nodes: { ...prev.nodes }, edges: { ...prev.edges }, entries: prev.entries.slice() };
      const cur = next.nodes[ev.node] || {};
      if (ev.type === "node_start") next.nodes[ev.node] = { ...cur, status: "running", count: (cur.count || 0) + 1 };
      else if (ev.type === "node_end") {
        next.nodes[ev.node] = { ...cur, status: "done", ms: ev.ms };
        next.entries.push({ kind: "node", node: ev.node, ms: ev.ms, logs: ev.logs, update: ev.update });
      } else if (ev.type === "node_error") {
        next.nodes[ev.node] = { ...cur, status: "error" };
        next.entries.push({ kind: "node", node: ev.node, logs: ev.logs, error: ev.error, traceback: ev.traceback });
      } else if (ev.type === "route") {
        ev.edges.forEach((id) => { next.edges[id] = true; });
        ev.targets.forEach((id) => { if (endIds.current.has(id)) next.nodes[id] = { status: "done" }; });
        if (!startIds.current.has(ev.source)) next.entries.push({ kind: "route", targets: ev.targets });
      } else if (ev.type === "warning") next.entries.push({ kind: "warning", message: ev.message });
      else if (ev.type === "done") {
        next.running = false; next.result = ev;
        if (!ev.ok && ev.node && next.nodes[ev.node] === undefined) next.nodes[ev.node] = { status: "error" };
      }
      return next;
    };
    const endIds = useRef(new Set()), startIds = useRef(new Set());

    // Runs one invoice, streaming events onto the canvas. Resolves with the finished run.
    const runOne = async (name) => {
      endIds.current = new Set(nodes.filter((n) => n.type === "end").map((n) => n.id));
      startIds.current = new Set(nodes.filter((n) => n.type === "start").map((n) => n.id));
      const startNodes = Object.fromEntries([...startIds.current].map((id) => [id, { status: "done" }]));
      let acc = { ...EMPTY_RUN, running: true, invoice: name, nodes: startNodes };
      const began = performance.now();
      setRun(acc);
      const finish = (result) => { acc = { ...acc, running: false, result }; };
      try {
        const res = await fetch("/api/run", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ graph: serialize(nodes, edges), invoice: name }),
        });
        if (!res.ok) finish({ ok: false, error: "Server returned " + res.status });
        else {
          const reader = res.body.getReader(), decoder = new TextDecoder();
          let buffer = "";
          for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const parts = buffer.split("\n\n");
            buffer = parts.pop();
            for (const part of parts) {
              if (!part.startsWith("data: ")) continue;
              acc = apply(acc, JSON.parse(part.slice(6)));
              setRun(acc);
            }
          }
          if (acc.running) finish({ ok: false, error: "Connection closed before the run finished" });
        }
      } catch (err) { finish({ ok: false, error: String(err) }); }
      acc = { ...acc, seconds: (performance.now() - began) / 1000 };
      setRun(acc);
      return acc;
    };

    const afterRuns = () => {
      refreshLedger();
      fetch("/api/status").then((r) => r.json()).then((d) => setLlm(d.llm));
    };

    const start = async () => {
      if (!invoice || busy) return;
      setBusy(true);
      setTab("run");
      await runOne(invoice);
      setBusy(false);
      afterRuns();
    };

    // Run every sample invoice in order, starting from an empty history.
    const runAll = async () => {
      if (busy || !invoices.length) return;
      if (!window.confirm("Run all " + invoices.length + " invoices? The payment history is cleared first, "
        + "so duplicates are judged within this batch.")) return;
      setBusy(true);
      stopBatch.current = false;
      await fetch("/api/ledger", { method: "DELETE" });
      let rows = [];
      setBatch({ rows, total: invoices.length, running: true });
      setTab("batch");
      for (const name of invoices) {
        if (stopBatch.current) break;
        setInvoice(name);
        const finished = await runOne(name);
        rows = rows.concat({ name, run: finished });
        setBatch({ rows, total: invoices.length, running: true });
      }
      setBatch({ rows, total: invoices.length, running: false, stopped: stopBatch.current });
      setBusy(false);
      afterRuns();
    };
    const showBatchRun = (row) => { setRun(row.run); setInvoice(row.name); setTab("run"); };

    // ---- edges as displayed: condition labels + highlight of the path taken
    const shownEdges = useMemo(() => {
      const hasCondition = {};
      edges.forEach((e) => { if (e.data && (e.data.condition || "").trim()) hasCondition[e.source] = true; });
      return edges.map((e) => {
        const condition = ((e.data && e.data.condition) || "").trim();
        const taken = !!run.edges[e.id];
        return {
          ...e, label: condition || (hasCondition[e.source] ? "else" : undefined),
          className: taken ? "taken" : "", animated: taken && run.running,
          labelBgPadding: [6, 3], labelBgBorderRadius: 4,
          markerEnd: { type: RF.MarkerType.ArrowClosed, color: taken ? "#4cc38a" : "#4a5568" },
        };
      });
    }, [edges, run.edges, run.running]);

    return html`
      <div class="app">
        <div class="topbar">
          <div class="brand">Invoice Flow Builder<small>LangGraph</small></div>
          <button class="btn" onClick=${addNode}>+ Add node</button>
          <button class="btn" onClick=${reset}>Reset to starter</button>
          <span class="spacer"></span>
          <span class="saved">${saved}</span>
          ${llm ? html`<span class=${"pill " + (llm.enabled ? "paid" : "")} title=${llm.enabled ? "Tried in this order; rules are the last resort"
            : "Set XAI_API_KEY or ANTHROPIC_API_KEY (in .env or the environment) before starting to enable the LLM"}>
            ${llm.enabled ? "LLM: " + (llm.models.join(" → ") || "unavailable · rules only") : "LLM off · rules only"}</span>` : null}
          <select value=${invoice} disabled=${busy} onChange=${(e) => setInvoice(e.target.value)}>
            ${invoices.map((name) => html`<option key=${name} value=${name}>${name}</option>`)}
          </select>
          <button class="btn primary" disabled=${busy || !invoice} onClick=${start}>${busy && !(batch && batch.running) ? "Running…" : "▶ Run"}</button>
          ${batch && batch.running
            ? html`<button class="btn danger" onClick=${() => { stopBatch.current = true; }}>■ Stop</button>`
            : html`<button class="btn" disabled=${busy || !invoices.length} onClick=${runAll}>▶▶ Run all</button>`}
        </div>
        <div class="canvas">
          <${RunCtx.Provider} value=${run}>
            <${RF.ReactFlow} nodes=${nodes} edges=${shownEdges} nodeTypes=${nodeTypes}
              onNodesChange=${onNodesChange} onEdgesChange=${onEdgesChange} onConnect=${onConnect}
              onSelectionChange=${onSelectionChange} isValidConnection=${isValidConnection}
              connectionMode="loose" deleteKeyCode=${["Backspace", "Delete"]}
              colorMode="dark" minZoom=${0.2} snapToGrid=${true} snapGrid=${[10, 10]}
              proOptions=${{ hideAttribution: false }}>
              <${RF.Background} gap=${20} color="#2b3342" />
              <${RF.Controls} />
              <${RF.MiniMap} pannable=${true} zoomable=${true} nodeColor="#3a4352" maskColor="rgba(15,18,24,.7)" />
            <//>
          <//>
        </div>
        <div class="side">
          <div class="tabs">
            <button class=${"tab" + (tab === "inspector" ? " active" : "")} onClick=${() => setTab("inspector")}>Inspector</button>
            <button class=${"tab" + (tab === "run" ? " active" : "")} onClick=${() => setTab("run")}>Run log</button>
            <button class=${"tab" + (tab === "batch" ? " active" : "")} onClick=${() => setTab("batch")}>Run all</button>
            <button class=${"tab" + (tab === "history" ? " active" : "")} onClick=${() => setTab("history")}>History (${ledger.length})</button>
          </div>
          ${tab === "inspector"
            ? html`<${Inspector} node=${selectedNode} edge=${selectedEdge} labels=${labels}
                patchNode=${patchNode} patchEdge=${patchEdge} remove=${removeSelected} />`
            : tab === "history" ? html`<${History} rows=${ledger} clear=${clearLedger} />`
            : tab === "batch" ? html`<${Batch} batch=${batch} runAll=${runAll} busy=${busy} open=${showBatchRun} />`
            : html`<${RunLog} run=${run} labels=${labels} />`}
        </div>
      </div>`;
  }

  ReactDOM.createRoot(document.getElementById("root")).render(html`<${RF.ReactFlowProvider}><${App} /><//>`);
})();
