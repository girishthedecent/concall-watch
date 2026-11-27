// Concall desk: company list + summary reader + live feed, driven by the REST API and /ws.
"use strict";

const state = { companies: [], selected: null, lastEventId: 0, view: "summary" };
const $ = (sel) => document.querySelector(sel);

// Only http(s) links reach an href: filing metadata is third-party data.
function safeUrl(url) {
  return /^https?:\/\//i.test(url || "") ? url : "";
}

function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

async function api(path) {
  const res = await fetch(path);
  const body = await res.json();
  if (!body.success) throw new Error(body.message || res.statusText);
  return body.data;
}

const STATUS_LABEL = {
  ready: "summary", awaiting_transcript: "audio only", link_only: "link only", queued: "queued",
  extracting: "extracting", summarizing: "summarizing", failed: "failed",
};


async function loadCompanies() {
  state.companies = await api("/api/v1/companies");
  const list = $("#companies");
  list.innerHTML = "";
  const tpl = $("#tpl-company");
  for (const c of state.companies) {
    const node = tpl.content.cloneNode(true);
    const btn = node.querySelector("button");
    btn.dataset.symbol = c.nse_symbol;
    node.querySelector(".c-name").textContent = c.name.replace(/ Limited$/, "");
    node.querySelector(".c-sym").textContent = c.nse_symbol;
    node.querySelector(".c-q").textContent = c.latest?.quarter ? `${c.latest.quarter}` : c.sector || "";
    const status = node.querySelector(".status");
    status.textContent = c.latest ? STATUS_LABEL[c.latest.status] || c.latest.status : "—";
    status.classList.add(c.latest?.status || "none");
    btn.classList.toggle("active", c.nse_symbol === state.selected);
    btn.addEventListener("click", () => select(c.nse_symbol));
    list.appendChild(node);
  }
}

async function select(symbol) {
  state.selected = symbol;
  history.replaceState(null, "", `#${encodeURIComponent(symbol)}`);
  document.querySelectorAll(".company").forEach((b) => b.classList.toggle("active", b.dataset.symbol === symbol));
  const company = state.companies.find((c) => c.nse_symbol === symbol);
  if (!company?.latest) {
    $("#reader").innerHTML = `<div class="r-head"><h1>${esc(company?.name)}</h1></div>
      <p class="empty">No concall filing seen yet. The watcher will pick it up when it's filed.</p>`;
    return;
  }
  const call = await api(`/api/v1/calls/${company.latest.id}`);
  renderCall(call);
}


let evidenceId = 0;
function evidence(list) {
  if (!list?.length) return "";
  return list.map((ev) => {
    const id = `ev${++evidenceId}`;
    const page = ev.page ? `, p. ${ev.page}` : "";
    return `<button class="ev" data-target="${id}" title="Show the transcript quote">[quote]</button>` +
      `<span class="quote" id="${id}">“${esc(ev.quote)}”<cite>— ${esc(ev.speaker)} (${esc(ev.role)}${page})</cite></span>`;
  }).join("");
}

function points(items) {
  if (!items?.length) return `<p class="empty">Nothing reported on the call.</p>`;
  return `<ul class="points">${items.map((p) => `<li>${esc(p.text)} ${evidence(p.evidence)}</li>`).join("")}</ul>`;
}

function renderSummary(s) {
  const tone = s.tone
    ? `<div class="tone"><span>Management tone</span><span class="score">${s.tone.score > 0 ? "+" : ""}${s.tone.score}</span>
       <span>${esc(s.tone.label)}: ${esc(s.tone.rationale)} ${evidence(s.tone.evidence)}</span></div>`
    : "";
  const metrics = s.key_metrics?.length
    ? `<table><thead><tr><th>Metric</th><th>Value</th><th>Period</th><th>Context</th></tr></thead><tbody>${s.key_metrics
        .map((m) => `<tr><td>${esc(m.metric)}</td><td class="v">${esc(m.value)}</td><td>${esc(m.period || "")}</td>
          <td>${esc(m.context)} ${evidence(m.evidence)}</td></tr>`).join("")}</tbody></table>`
    : `<p class="empty">No specific figures were called out.</p>`;
  const segments = s.segment_performance?.length
    ? `<ul class="points">${s.segment_performance.map((g) => `<li class="seg"><b>${esc(g.segment)}:</b> ${esc(g.notes)} ${evidence(g.evidence)}</li>`).join("")}</ul>`
    : `<p class="empty">No segment-level discussion.</p>`;
  const qa = s.notable_qa?.length
    ? s.notable_qa.map((q) => `<div class="qa"><div class="q">${esc(q.question)}</div>
        <div class="who">${esc(q.asked_by)}${q.firm ? `, ${esc(q.firm)}` : ""} → ${esc(q.answered_by.join(", "))} ${evidence(q.evidence)}</div>
        <p class="a">${esc(q.answer)}</p></div>`).join("")
    : `<p class="empty">No Q&amp;A captured.</p>`;
  const p = s.provenance;
  return `
    <div class="tldr"><b>TL;DR</b><ul>${s.tldr.map((t) => `<li>${esc(t.text)} ${evidence(t.evidence)}</li>`).join("")}</ul>${tone}</div>
    <h2>Key numbers</h2>${metrics}
    <h2>Management commentary</h2>${points(s.management_commentary)}
    <h2>Guidance &amp; outlook</h2>${points(s.guidance)}
    <h2>Segment performance</h2>${segments}
    <h2>Notable Q&amp;A</h2>${qa}
    <h2>Risks &amp; concerns</h2>${points(s.risks)}
    <p class="foot">Every point links to the verbatim transcript quote behind it. ${p.notes_grounded} grounded notes from ${p.chunks} chunks;
      ${p.notes_dropped} model notes and ${p.items_dropped} summary points were dropped by verification. Models: ${esc(p.models_used.join(", "))}.
      Transcript: ${s.transcript.pages} pages, ${s.transcript.words.toLocaleString()} words.</p>`;
}

async function renderCall(call) {
  const links = [
    ...call.filings.filter((f) => f.kind === "transcript" && safeUrl(f.url)).map((f) => `<a href="${esc(safeUrl(f.url))}" target="_blank" rel="noopener">${esc(f.exchange)} filing</a>`),
    call.summary ? `<a href="/api/v1/calls/${call.id}/summary.json" target="_blank">JSON</a>` : "",
    call.summary ? `<a href="/api/v1/calls/${call.id}/summary.md" target="_blank">Markdown</a>` : "",
  ].filter(Boolean).join("");
  const head = `<div class="r-head"><h1>${esc(call.company)}</h1>
    <div class="r-sub"><span class="mono">${esc(call.nse_symbol)}${call.bse_code ? " · BSE " + esc(call.bse_code) : ""}</span>
      <span>${esc(call.quarter || "")}</span><span>${call.call_date ? "Call " + esc(call.call_date) : ""}</span>
      <span>${esc(call.sector || "")}</span>${links}</div></div>`;

  let body;
  if (call.status === "ready" && call.summary) {
    body = `<div class="tabs"><button data-view="summary" class="${state.view === "summary" ? "on" : ""}">Summary</button>
      <button data-view="markdown" class="${state.view === "markdown" ? "on" : ""}">Markdown</button>
      <button data-view="json" class="${state.view === "json" ? "on" : ""}">JSON</button></div><div id="view"></div>`;
  } else if (call.status === "awaiting_transcript") {
    body = `<div class="notice">The call has happened (audio recording filed) but the transcript isn't out yet. It will be processed the moment it's filed.</div>`;
  } else if (call.status === "link_only") {
    body = `<div class="notice">The exchange filing only links to the company's website instead of attaching the transcript:
      <a href="${esc(safeUrl(call.link_only_url))}" target="_blank" rel="noopener">${esc(call.link_only_url)}</a></div>`;
  } else if (call.status === "failed") {
    body = `<div class="notice bad">Processing failed: ${esc(call.error)}</div>`;
  } else {
    body = `<div class="notice">Transcript found; ${esc(STATUS_LABEL[call.status] || call.status)}…</div>`;
  }
  $("#reader").innerHTML = head + body;
  if (call.status === "ready" && call.summary) {
    const show = async (view) => {
      state.view = view;
      document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.view === view));
      const el = $("#view");
      if (view === "summary") el.innerHTML = renderSummary(call.summary);
      if (view === "json") el.innerHTML = `<pre class="json">${esc(JSON.stringify(call.summary, null, 2))}</pre>`;
      if (view === "markdown") el.innerHTML = `<pre class="md">${esc(await (await fetch(`/api/v1/calls/${call.id}/summary.md`)).text())}</pre>`;
    };
    document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));
    show(state.view);
  }
}

document.addEventListener("click", (e) => {
  const btn = e.target.closest(".ev");
  if (btn) document.getElementById(btn.dataset.target)?.classList.toggle("open");
});


function describe(ev) {
  const d = ev.data || {};
  const who = d.nse_symbol || d.company || "";
  switch (ev.type) {
    case "filing.detected": return `${who}: ${d.exchange} ${d.kind} filed`;
    case "call.awaiting_transcript": return `${who}: call held, waiting for transcript`;
    case "call.processing": return `${who}: ${d.stage || "processing"}`;
    case "summary.ready": return `${who}: summary ready (${d.quarter || ""})`;
    case "call.link_only": return `${who}: transcript only on company site`;
    case "call.failed": return `${who}: failed`;
    default: return ev.type;
  }
}

function addFeed(ev) {
  const li = document.createElement("li");
  const time = new Date(ev.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const cls = ev.type === "summary.ready" ? "summary" : ev.type === "call.failed" ? "failed" : "";
  li.innerHTML = `<span class="t">${esc(time)}</span> <span class="k ${cls}">${esc(describe(ev))}</span>`;
  const feed = $("#feed");
  feed.prepend(li);
  while (feed.children.length > 60) feed.lastChild.remove();
}

let refreshTimer;
function onEvent(ev) {
  if (!ev.id) return;
  state.lastEventId = Math.max(state.lastEventId, ev.id);
  addFeed(ev);
  // Several events often arrive together; refresh once.
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(async () => {
    await loadCompanies();
    const sym = ev.data?.nse_symbol;
    if (sym && sym === state.selected) select(sym);
  }, 400);
}

function connect(retry = 0) {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws?since=${state.lastEventId}`);
  const conn = $("#conn");
  ws.onopen = () => { conn.textContent = "live"; conn.className = "conn on"; retry = 0; };
  ws.onmessage = (msg) => {
    const ev = JSON.parse(msg.data);
    if (ev.type === "hello") state.lastEventId = Math.max(state.lastEventId, ev.last_event_id || 0);
    else onEvent(ev);
  };
  ws.onclose = () => {
    conn.textContent = "reconnecting"; conn.className = "conn off";
    setTimeout(() => connect(retry + 1), Math.min(15000, 1000 * 2 ** retry));
  };
}

async function boot() {
  const recent = await api("/api/v1/events?latest=true&limit=30");
  recent.forEach(addFeed);
  state.lastEventId = recent.length ? recent[recent.length - 1].id : 0;
  await loadCompanies();
  const fromHash = decodeURIComponent(location.hash.slice(1));
  const first = state.companies.find((c) => c.nse_symbol === fromHash) || state.companies.find((c) => c.latest?.status === "ready");
  if (first) select(first.nse_symbol);
  connect();
}

// Links and back/forward change only the #symbol: follow them without a reload.
window.addEventListener("hashchange", () => {
  const sym = decodeURIComponent(location.hash.slice(1));
  if (sym && sym !== state.selected) select(sym);
});

boot();
