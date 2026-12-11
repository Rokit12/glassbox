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

