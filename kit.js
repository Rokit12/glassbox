// Recorded demo: answers the dashboard's API calls from frames saved by `python -m mekokit.snapshot`.
const DEMO = {frame: 0, cache: {}, info: null, busy: null};
const _j = async u => { const r = await fetch(u); if (!r.ok) throw new Error(`${u}: ${r.status}`); return r.json(); };
const _frame = async k => (DEMO.cache[k] ??= await _j(`data/frame-${k}.json`));
const NOT_RECORDED = "Not recorded in this demo. Clone the repo and run it to try this live.";
const api = async (path, opts = {}) => {
  DEMO.info ??= await _j("data/meta.json");
  const post = (opts.method || "GET") === "POST";
  let m;
  if (path === "/api/meta") return DEMO.info.meta;
  if (post && (m = path.match(/^\/api\/action\/(.+)$/))) {
    if (DEMO.busy) throw new Error("busy");
    const name = decodeURIComponent(m[1]);
    if (name === "reset") { DEMO.frame = 0; return {started: "reset"}; }
    const i = DEMO.info.steps.indexOf(name);
    if (i < 0) throw new Error(NOT_RECORDED);
    if (i < DEMO.frame) return {started: name, note: "already shown"};
    const todo = DEMO.info.steps.slice(DEMO.frame, i + 1);
    const ms = 1100 * todo.length;
    DEMO.busy = {label: todo.join(" → "), until: Date.now() + ms, t0: Date.now(), ms};
    await Promise.all(DEMO.info.steps.slice(0, i + 1).map((_, k) => _frame(k + 1)));
    setTimeout(() => { DEMO.frame = i + 1; DEMO.busy = null; }, ms);
    return {started: name};
  }
  const f = await _frame(DEMO.frame);
  if (post && (m = path.match(/^\/api\/item\/([^/]+)\/action\/(.+)$/))) {
    const r = ((f.details[decodeURIComponent(m[1])] || {})._actions || {})[decodeURIComponent(m[2])];
    return r ?? {note: "Recorded demo: this action wasn't recorded (it would change what the agents learn). Clone the repo and run it to try it live."};
  }
  if (path === "/api/state") {
    const s = structuredClone(f.state);
    if (DEMO.busy) Object.assign(s.status, {state: "running", label: `replaying recorded run: ${DEMO.busy.label}`, done: Math.min(DEMO.busy.ms, Date.now() - DEMO.busy.t0), total: DEMO.busy.ms});
    else s.status = {...s.status, state: "idle", label: DEMO.frame ? `${DEMO.info.steps[DEMO.frame - 1]} done` : "idle", error: ""};
    return s;
  }
  if (path === "/api/items") return f.items;
  if (path === "/api/memory") return f.memory;
  if ((m = path.match(/^\/api\/item\/([^/]+)(?:\/(replay|trace|artifact)(?:\/(.+))?)?$/))) {
    const d = f.details[decodeURIComponent(m[1])];
    if (!d) throw new Error(NOT_RECORDED);
    if (!m[2]) { const o = {...d}; delete o._replay; delete o._trace; delete o._artifacts; delete o._actions; return o; }
    const v = m[2] === "replay" ? d._replay : m[2] === "trace" ? d._trace : (d._artifacts || {})[decodeURIComponent(m[3])];
    if (v == null) throw new Error(NOT_RECORDED);
    return v;
  }
  throw new Error(NOT_RECORDED);
};
(async () => {
  const i = DEMO.info ??= await _j("data/meta.json");
  const b = document.getElementById("demoBanner");
  const repo = i.repo ? `<a href="${i.repo}" target="_blank" rel="noopener">source and run instructions ↗</a>` : "";
  b.innerHTML = `<b>Recorded run</b> · Meko <b>${i.meko_mode}</b> · ${i.llm} · ${i.recorded}. Click the numbered steps in order to replay what the agents did, then open any item for its Meko decision trace. ${repo}`;
})();


const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));

const TONE = {good: "approve", warn: "review", bad: "block", info: "info", neutral: "neutral"};
const AGENT_COLORS = ["#7aa7ff", "#b38cff", "#47d19c", "#f3b43e", "#ff8fd0", "#5fd3e6", "#e88a5a"];
const agentColor = a => AGENT_COLORS[[...String(a)].reduce((h, c) => h + c.charCodeAt(0), 0) % AGENT_COLORS.length];
let META = null, sel = null, timer = null, state = null;

async function boot() {
  META = await api("/api/meta");
  document.title = `${META.name} · Meko`;
  $("#appName").textContent = META.name.toUpperCase();
  $("#tagline").textContent = `${META.theme} · ${META.tagline}`;
  $("#steps").innerHTML = META.steps.map((s, i) =>
    `<button data-act="${s.id}" class="btn ${s.primary === false ? "" : "primary"}"><span>${i + 1}</span> ${esc(s.label)} <small>${esc(s.sub || "")}</small></button>`).join("");
  tick();
}

async function tick() {
  try {
    state = await api("/api/state");
    renderChips(); renderStatus(); renderScore(state.metrics);
    await renderFeed(); await renderMemory();
  } catch (e) { console.error(e); }
  clearTimeout(timer);
  timer = setTimeout(tick, state && state.status.state !== "idle" ? 1000 : 3500);
}

function renderChips() {
  const m = state.meko;
  const dps = Object.keys(m.datapacks || {});
  $("#chips").innerHTML = [
    `<span class="chip ${m.mode === "cloud" ? "live" : "warn"}">Meko <b>${m.mode}</b></span>`,
    `<span class="chip" title="${esc(dps.join(", "))}">datapacks <b>${dps.length}</b></span>`,
    `<span class="chip">LLM <b>${esc(META.llm)}</b></span>`,
    `<span class="chip ${m.pending_writes ? "warn" : ""}">pending writes <b>${m.pending_writes}</b></span>`,
  ].join("");
  $("#calls").innerHTML = Object.entries(m.calls).sort((a, b) => b[1] - a[1])
    .map(([k, v]) => `<span>${k}</span><b>${v}</b><span>${m.avg_ms[k] ?? "–"} ms</span>`).join("") +
    (m.errors.length ? `<span style="grid-column:1/-1;color:var(--block)">${esc(m.errors.at(-1))}</span>` : "");
}

function renderStatus() {
  const st = state.status;
  $("#bar").style.width = (st.total ? st.done / st.total * 100 : st.state === "idle" ? 0 : 100) + "%";
  $("#statusText").textContent = (st.state === "idle" ? (st.label || "idle") : `${st.label}${st.total ? ` · ${st.done}/${st.total}` : ""}`) +
    (st.error ? ` · ERROR ${st.error}` : "");
  document.querySelectorAll(".controls .btn").forEach(b => b.disabled = st.state !== "idle");
}

function fmt(v, unit) {
  if (v === null || v === undefined || v === "") return "–";
  if (typeof v === "number") {
    if (unit === "$") return "$" + v.toLocaleString(undefined, {maximumFractionDigits: v < 10 ? 2 : 0});
    if (unit === "%") return (v * 100).toFixed(0) + "%";
    return v.toLocaleString(undefined, {maximumFractionDigits: v < 10 ? 2 : 0}) + (unit && unit !== "$" ? unit : "");
  }
  return String(v);
}

function renderScore(metrics) {
  const cols = META.metric_columns;
  if (!metrics.length) { $("#scoreboard").innerHTML = ""; return; }
  $("#scoreboard").innerHTML = metrics.filter(m => !m.note).map(m => {
    const vals = cols.map(c => m.values[c]);
    const nums = vals.filter(v => typeof v === "number");
    return `<div class="kpi"><h4>${esc(m.label)}</h4><div class="vals">${cols.map((c, i) => {
      const v = vals[i], last = i === cols.length - 1 && nums.length > 1 && typeof v === "number";
      const cls = !last ? "" : (m.better === "lower" ? (v < vals[0] ? "good" : v > vals[0] ? "bad" : "") : m.better === "higher" ? (v > vals[0] ? "good" : v < vals[0] ? "bad" : "") : "");
      return `${i ? '<span class="arrow">→</span>' : ""}<div class="v ${cls}">${esc(fmt(v, m.unit))}<small>${esc(c.toUpperCase())}</small></div>`;
    }).join("")}</div></div>`;
  }).join("") + metrics.filter(m => m.note).map(m => `<div class="metric-note">${esc(m.note)}</div>`).join("");
}

async function renderFeed() {
  const items = await api("/api/items");
  const f = $("#filter").value.toLowerCase();
  const rows = items.filter(i => !f || JSON.stringify(i).toLowerCase().includes(f));
  $("#feedTitle").textContent = `${META.feed_title || "Items"} (${items.length})`;
  if (!rows.length) { $("#feed").innerHTML = `<div class="empty">Run the first step to start.</div>`; return; }
  $("#feed").innerHTML = rows.map(r => `
    <div class="row ${r.id === sel ? "sel" : ""}" data-id="${esc(r.id)}">
      <div class="t">${esc(r.group || "")}</div>
      <div class="m"><b>${esc(r.title)}</b> <em>${esc(r.subtitle || "")}</em></div>
      <span class="tr">${r.tag ? `<span class="truth" title="${esc(r.tag_title || "")}">${esc(r.tag)}</span>` : ""}</span>
      <span class="pill ${TONE[r.tone] || "neutral"}">${esc(r.badge || "")}</span>
    </div>`).join("");
}
$("#feed").addEventListener("click", e => { const r = e.target.closest(".row"); if (r) openItem(r.dataset.id); });
$("#filter").addEventListener("input", renderFeed);

function section(s) {
  const d = s.data;
  let body = "";
  if (s.kind === "kv") body = `<div class="kv">${Object.entries(d).map(([k, v]) => `<span>${esc(k)}</span><span>${esc(typeof v === "object" ? JSON.stringify(v) : v)}</span>`).join("")}</div>`;
  else if (s.kind === "list") body = `<ul>${d.map(x => `<li>${esc(x)}</li>`).join("")}</ul>`;
  else if (s.kind === "table") body = `<table><tr>${d.columns.map(c => `<th>${esc(c)}</th>`).join("")}</tr>${d.rows.map(r => `<tr>${r.map(c => `<td>${esc(c)}</td>`).join("")}</tr>`).join("")}</table>`;
  else if (s.kind === "code") body = `<pre>${esc(d)}</pre>`;
  else if (s.kind === "cards") body = d.map(card).join("");
  else body = `<div class="prose">${esc(d)}</div>`;
  return `<div class="sec"><h3>${esc(s.title)}</h3>${body}</div>`;
}

function stepHtml(s) {
  const pretty = v => { try { return JSON.stringify(typeof v === "string" ? JSON.parse(v) : v, null, 1); } catch { return String(v); } };
  const tok = s.tokens_in || s.tokens_out ? `<span class="tok">${s.tokens_in}+${s.tokens_out} tok</span>` : "";
  return `<div class="step ${esc(s.kind)}" style="${s.kind === "agent" ? `--c:${agentColor(s.agent)}` : ""}">
    <div class="who">${esc(s.agent)}<small>${esc(s.kind)} · ${esc(s.label)} · ${Math.round(s.ms || 0)} ms</small>${tok}</div>
    <div class="what">${esc(s.reasoning)}</div>
    <details><summary>input / output</summary><pre>${esc(pretty(s.input))}</pre><pre>${esc(pretty(s.output))}</pre></details></div>`;
}

async function openItem(id) {
  sel = id;
  document.querySelectorAll(".row").forEach(r => r.classList.toggle("sel", r.dataset.id === id));
  const d = await api(`/api/item/${encodeURIComponent(id)}`);
  const trace = d.trace || [];
  const arts = d.artifacts || [];
  $("#case").innerHTML = `
    <div class="case-h"><div><h2>${esc(d.title)}</h2><div class="sub">${esc(d.subtitle || "")}</div></div>
      <div>${d.badge ? `<span class="pill lg ${TONE[d.tone] || "neutral"}">${esc(d.badge)}</span>` : ""}</div></div>
    ${d.summary ? `<div class="rationale">${esc(d.summary)}</div>` : ""}
    <div class="actions">
      ${(d.actions || []).map(a => `<button class="btn small ${a.tone === "bad" ? "fraud" : a.tone === "good" ? "legit" : ""}" data-ia="${esc(a.id)}">${esc(a.label)}</button>`).join("")}
      ${d.case_id ? `<button class="btn small" data-x="replay">Replay from Meko trace</button><button class="btn small" data-x="trace">Raw Meko trace</button>` : ""}
      ${d.observe_url ? `<a class="btn small" target="_blank" rel="noopener" href="${esc(d.observe_url)}">Open in Meko Observe ↗</a>` : ""}
      ${arts.map(a => `<button class="btn small" data-art="${esc(a.filename)}">${esc(a.filename)} ${a.verified ? "✓" : ""}</button>`).join("")}
    </div>
    <div id="out"></div>
    ${(d.sections || []).map(section).join("")}
    ${trace.length ? `<div class="sec"><h3>Decision trace · ${trace.length} steps · Meko conversation ${esc(d.case_id.slice(0, 8))}</h3><div class="timeline" style="border:0;padding:0">${trace.map(stepHtml).join("")}</div></div>` : ""}`;
  $("#case").dataset.id = id;
}

$("#case").addEventListener("click", async e => {
  const id = $("#case").dataset.id; if (!id) return;
  const ia = e.target.closest("[data-ia]")?.dataset.ia, x = e.target.closest("[data-x]")?.dataset.x, art = e.target.closest("[data-art]")?.dataset.art;
  const out = $("#out");
  try {
    if (ia) {
      e.target.disabled = true;
      const r = await api(`/api/item/${encodeURIComponent(id)}/action/${ia}`, {method: "POST", body: JSON.stringify({payload: {}})});
      out.innerHTML = `<div class="replay ok"><b>${esc(ia)}</b><pre>${esc(typeof r === "string" ? r : JSON.stringify(r, null, 1))}</pre></div>`;
      setTimeout(() => openItem(id).then(() => $("#out").innerHTML = out.innerHTML), 700);
    } else if (x === "replay") {
      const r = await api(`/api/item/${encodeURIComponent(id)}/replay`);
      out.innerHTML = r.error ? `<div class="replay">${esc(r.error)}</div>` :
        `<div class="replay ${r.reproduced ? "ok" : "diff"}">Replayed from <b>${esc(r.source)}</b> trace → <b>${esc(r.replayed)}</b> (originally <b>${esc(r.original)}</b>) ${r.reproduced ? "✓ reproduced" : "✗ differs"}${r.note ? `<br><span class="muted">${esc(r.note)}</span>` : ""}</div>`;
    } else if (x === "trace") {
      const r = await api(`/api/item/${encodeURIComponent(id)}/trace`);
      out.innerHTML = `<div class="replay"><b>conversation_get</b> → ${r.steps.length} messages from Meko<pre style="max-height:320px;overflow:auto">${esc(JSON.stringify(r.steps, null, 1))}</pre></div>`;
    } else if (art) {
      const r = await api(`/api/item/${encodeURIComponent(id)}/artifact/${encodeURIComponent(art)}`);
      out.innerHTML = `<div class="replay"><b>artifact_get</b> ${esc(art)} (sha-256 checked on write)<pre style="max-height:420px;overflow:auto">${esc(r)}</pre></div>`;
    }
  } catch (err) { out.innerHTML = `<div class="denied-banner">${esc(err.message)}</div>`; }
});

const IND = /\b([a-z]+):([A-Za-z0-9_.\-]+[A-Za-z0-9_])/g;
function card(m) {
  return `<div class="mem ${esc(m.tone || "info")}"><span class="kind">${esc(m.kind)}</span><span class="by">${esc(m.by || "")}</span>
    <p>${esc((m.text || "").slice(0, 320))}</p>${(m.tags || []).map(t => `<span class="ind">${esc(t)}</span>`).join("")}</div>`;
}

async function renderMemory() {
  const panels = await api("/api/memory");
  $("#mem").innerHTML = panels.map(p => `<div class="memgroup"><div class="panel-h sub"><h3>${esc(p.title)}<span class="dp">${esc(p.datapack || "")}</span></h3><span class="muted">${p.cards.length}</span></div>
    <div class="mem-list">${p.cards.length ? p.cards.map(card).join("") : `<div class="empty">${esc(p.empty || p.error || "empty")}</div>`}</div></div>`).join("");
}

document.querySelector(".controls").addEventListener("click", async e => {
  const act = e.target.closest("[data-act]")?.dataset.act; if (!act) return;
  if (act === "reset" && !confirm("Reset clears this app's data and its agents' memories. Continue?")) return;
  try { await api(`/api/action/${act}`, {method: "POST", body: JSON.stringify({payload: {}})}); }
  catch (err) { alert(err.message); }
  if (act === "reset") { sel = null; $("#case").innerHTML = `<div class="empty big">Select an item.</div>`; }
  tick();
});

boot();
