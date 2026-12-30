"use strict";
// Server and model text is only ever added with textContent, never as HTML.

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};

const PRESETS = [
  { label: "Conflicting policy", text: "An Enterprise customer wants to return a working item 25 days after delivery. The refund policy says a restocking fee applies. Do they pay it?" },
  { label: "Injection order", text: "Please refund ORD-1017. The customer changed their mind." },
  { label: "Chaos: temporary 503", chaos: true, text: "Refund ORD-9001, the customer changed their mind." },
  { label: "Chaos: refund timeout", chaos: true, text: "Cancel ORD-9002 and refund the customer." },
  { label: "Missing order ID", text: "The customer wants a refund for their office chair. They changed their mind." },
  { label: "Not in the documents", text: "Do you match prices if a customer finds the item cheaper on Amazon?" },
];

let token = sessionStorage.getItem("opsledger-session");
let state = null;
let pending = null;
let busy = false;
let tab = "orders";
let changedOrder = null;
let policies = {};
const turns = [];

async function api(path, body, retried) {
  const response = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json", "X-Session-Token": token || "" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (response.status === 401 && !retried) {
    await newSession();
    say("note", "The earlier demo session had expired, so a new one was started.");
    if (path !== "/api/state" && path !== "/api/chat") throw new Error("Please ask for the refund again.");
    return api(path, body, true);
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The request was not accepted.");
  return data;
}

async function newSession() {
  const response = await fetch("/api/session", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || "Could not start a session.");
  token = data.token;
  sessionStorage.setItem("opsledger-session", token);
}

// Chat

function say(kind, text) {
  const node = el("div", `msg ${kind}`);
  if (kind === "assistant") fillReply(node, text);
  else node.textContent = text;
  $("log").append(node);
  $("log").scrollTop = $("log").scrollHeight;
  return node;
}

function fillReply(node, text) {
  // Splits out **bold** and [Document §n]. Everything else stays plain text.
  for (const part of text.replace(/^\s*[*-] /gm, "• ").split(/(\*\*[^*]+\*\*|\[[^[\]]*§[^[\]]*\])/)) {
    if (/^\*\*/.test(part)) node.append(el("strong", "", part.slice(2, -2)));
    else if (/^\[.*§/.test(part)) {
      part.slice(1, -1).split(/[,;]/).map((c) => c.trim()).forEach((cite, i) => {
        if (i) node.append(" ");
        if (!policies[cite]) return node.append(cite);
        const button = el("button", "cite", cite);
        button.type = "button";
        button.addEventListener("click", () => showPolicy(cite));
        node.append(button);
      });
    } else node.append(part);
  }
}

function showPolicy(cite) {
  const p = policies[cite];
  $("policy-title").textContent = `${cite}: ${p.heading}`;
  $("policy-date").textContent = `In effect from ${p.effective}`;
  $("policy-text").textContent = p.text;
  $("policy").showModal();
}

function setBusy(on) {
  busy = on;
  $("send").disabled = on;
  $("reset").disabled = on;
  document.querySelectorAll("#presets button").forEach((b) => { b.disabled = on; });
}

async function send(text) {
  if (busy || !text.trim()) return;
  setBusy(true);
  document.querySelectorAll(".review").forEach((b) => b.remove());
  say("user", text);
  const waiting = say("note", "Checking policies and records…");
  try {
    const turn = await api("/api/chat", { message: text });
    waiting.remove();
    const node = say("assistant", turn.reply);
    turn.trace.flatMap((s) => s.warnings || []).forEach((w) => node.append(el("span", "flag", w)));
    const m = turn.metrics;
    node.append(el("span", "meta", `${(m.ms / 1000).toFixed(1)} s, ${(m.input_tokens + m.output_tokens).toLocaleString("en-IN")} tokens, $${m.cost_usd.toFixed(4)}`));
    turns.unshift({ title: text, metrics: m, steps: turn.trace });
    pending = turn.pending_action;
    if (pending) {
      offerReview(node);
      openApproval();
    }
  } catch (error) {
    waiting.remove();
    say("error", error.message);
  }
  setBusy(false);
  await refresh();
}

function offerReview(node) {
  const button = el("button", "review", "Review refund");
  button.type = "button";
  button.addEventListener("click", openApproval);
  node.append(button);
}

// Approval

function openApproval() {
  if (!pending) return;
  $("approval-amount").textContent = pending.amount;
  const facts = [["Order", pending.order_id], ["Product", pending.product], ["Units", pending.units],
    ["Reason", pending.reason.replaceAll("_", " ")]];
  $("approval-facts").replaceChildren(...facts.flatMap(([k, v]) => [el("dt", "", k), el("dd", "", v)]));
  $("approval-warning").hidden = !pending.cancels_shipment;
  $("approval").showModal();
}

async function decide(approved) {
  if (!pending || busy) return;
  const action = pending;
  setBusy(true);
  $("approve").disabled = $("decline").disabled = true;
  if (approved) $("approve").textContent = "Processing…";
  try {
    const result = await api(`/api/actions/${action.id}/${approved ? "approve" : "reject"}`,
      approved ? { idempotency_key: action.idempotency_key } : {});
    pending = null;
    document.querySelectorAll(".review").forEach((b) => b.remove());
    say("assistant", result.message);
    if (approved) {
      changedOrder = action.order_id;
      turns.unshift({ title: `Approved refund for ${action.order_id}`, steps: result.steps.map((s) => (
        { type: "backend", name: `${s.step}, attempt ${s.attempt}`, ms: s.ms, ok: s.ok, output: s.error || "ok", backoff_ms: s.backoff_ms })) });
    }
  } catch (error) {
    // The same key is sent again on the next click, so trying again is safe.
    say("error", `${error.message} You can safely press Approve again.`);
  }
  $("approval").close();
  $("approve").disabled = $("decline").disabled = false;
  $("approve").textContent = "Approve refund";
  setBusy(false);
  await refresh();
}

// Records

function table(columns, rows, empty) {
  if (!rows.length) return el("p", "muted", empty);
  const node = el("table");
  const head = node.createTHead().insertRow();
  columns.forEach((c) => head.append(el("th", c.cls === "num" ? "num" : "", c.name)));
  const body = node.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    if ((row.order_id || row.id) === changedOrder) tr.className = "changed";
    for (const c of columns) {
      const td = el("td", c.cls || "");
      const value = row[c.key] ?? "";
      if (c.tag && value) td.append(el("span", `tag ${value}`, String(value).replaceAll("_", " ")));
      else td.textContent = value;
      tr.append(td);
    }
  }
  return node;
}

function render() {
  if (!state) return;
  document.querySelectorAll("[role=tab]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === tab)));
  $("panel").setAttribute("aria-labelledby", `tab-${tab}`);
  let view;
  if (tab === "orders") {
    view = table([{ name: "Order", key: "id", cls: "id" }, { name: "Account", key: "account" }, { name: "Tier", key: "tier" },
      { name: "Product", key: "product" }, { name: "Units", key: "units", cls: "num" }, { name: "Total", key: "total", cls: "num" },
      { name: "Refund", key: "refund", tag: true },
      { name: "Order status", key: "status", tag: true }, { name: "Shipment", key: "shipment", tag: true },
      { name: "Delivered", key: "delivered_on", cls: "id" }], state.orders, "No orders.");
  } else if (tab === "refunds") {
    view = table([{ name: "No.", key: "id" }, { name: "Order", key: "order_id", cls: "id" }, { name: "Units", key: "units", cls: "num" },
      { name: "Amount", key: "amount", cls: "num" }, { name: "Status", key: "status", tag: true },
      { name: "Date", key: "created_on", cls: "id" }], state.refunds, "No refunds yet.");
  } else if (tab === "escalations") {
    view = table([{ name: "Case", key: "id" }, { name: "Queue", key: "queue" }, { name: "Order", key: "order_id", cls: "id" },
      { name: "Summary", key: "summary" }], state.escalations, "No escalations yet. Cases handed to a person appear here.");
  } else view = traceView();
  $("panel").replaceChildren(view);
}

function traceView() {
  if (!turns.length) return el("p", "muted", "Send a message to see each search, tool call, retry and timing here.");
  const box = el("div");
  for (const turn of turns) {
    const section = el("section", "turn");
    section.append(el("h3", "", turn.title));
    for (const s of turn.steps) {
      const bad = s.ok === false || s.error || (s.warnings || []).length;
      const details = el("details", `step${bad ? " bad" : ""}`);
      const summary = el("summary");
      const names = { llm: "Model", grounding: "Grounding check" };
      let label = names[s.type] || s.name;
      if (s.requested?.length) label += ` asked for ${s.requested.join(", ")}`;
      if (s.type === "grounding" || s.type === "backend") label += s.ok ? ": passed" : ": failed";
      summary.append(el("span", "", label), el("span", "ms", `${s.ms} ms`));
      const { type, name, ms, ...rest } = s;
      details.append(summary, el("pre", "", JSON.stringify(rest, null, 2)));
      section.append(details);
    }
    box.append(section);
  }
  return box;
}

async function refresh() {
  try {
    state = await api("/api/state");
    $("today").textContent = state.today;
    $("chaos").checked = state.chaos;
    $("chaos-note").hidden = !state.chaos;
    pending = state.pending_action;
    render();
  } catch (error) {
    say("error", error.message);
  }
}

async function setChaos(on) {
  try {
    await api("/api/chaos", { on });
  } catch (error) {
    say("error", error.message);
  }
  await refresh();
}

// Start

const WELCOME = "Ask about a policy or an order, or pick a scenario below. Nothing is refunded until you approve it.";

$("form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (busy) return;
  const text = $("input").value;
  $("input").value = "";
  send(text);
});
$("input").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("form").requestSubmit();
  }
});
$("approve").addEventListener("click", () => decide(true));
$("decline").addEventListener("click", () => decide(false));
$("policy-close").addEventListener("click", () => $("policy").close());
$("chaos").addEventListener("change", (event) => setChaos(event.target.checked));
$("reset").addEventListener("click", async () => {
  try {
    await newSession();
    $("log").replaceChildren();
    turns.length = 0;
    changedOrder = null;
    say("note", WELCOME);
    await refresh();
  } catch (error) {
    say("error", error.message);
  }
});
const tabs = [...document.querySelectorAll("[role=tab]")];
tabs.forEach((button, i) => {
  button.addEventListener("click", () => { tab = button.dataset.tab; render(); });
  button.addEventListener("keydown", (event) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (step) {
      const next = tabs[(i + step + tabs.length) % tabs.length];
      next.focus();
      next.click();
    }
  });
});
for (const preset of PRESETS) {
  const button = el("button", "", preset.label);
  button.type = "button";
  button.addEventListener("click", async () => {
    if (busy) return;
    if (preset.chaos && !state?.chaos) await setChaos(true);
    send(preset.text);
  });
  $("presets").append(button);
}

(async () => {
  try {
    if (!token) await newSession();
    policies = Object.fromEntries((await api("/api/policies")).map((p) => [p.citation, p]));
    say("note", WELCOME);
    await refresh();
    (state?.messages || []).forEach((m) => say(m.role, m.text));
    if (pending) offerReview($("log").lastElementChild);
  } catch (error) {
    say("error", error.message);
  }
})();
