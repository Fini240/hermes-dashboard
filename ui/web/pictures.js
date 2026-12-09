// The Pictures tab: make pictures with the stable-diffusion.cpp models on the PC (pc-setup/picgen through
// /api/pic), and the picture benchmark's results (/api/bench) underneath. The tab shows itself only when the
// server has either one set up. Pictures stay on the PC; the grid loads small JPEGs, a click opens the PNG.
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const fmt = (n, d = 0) => (n == null ? "–" : Number(n).toLocaleString(undefined, {maximumFractionDigits: d, minimumFractionDigits: d}));
  const store = { get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : v; } catch (e) { return d; } },
                  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private window */ } } };
  const say = (kind, title, text) => (typeof toast === "function" ? toast(kind, title, text) : null);
  const secs = (s) => (s == null ? "–" : s < 60 ? `${fmt(s, s < 10 ? 1 : 0)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`);

  const css = `
.view--pictures{overflow-y:auto}
.pic{max-width:1240px;width:100%;margin:0 auto;padding:var(--st-s-6);display:flex;flex-direction:column;gap:var(--st-s-6)}
.pic-top{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,7fr);gap:var(--st-s-4);align-items:start}
.pic .st-card{display:flex;flex-direction:column;gap:var(--st-s-3);min-width:0}
.pic p{margin:0}
.pic-field{display:flex;flex-direction:column;gap:6px}
.pic-label{font-size:var(--st-fs-sm);font-weight:500;color:var(--st-ink-soft)}
.pic textarea{min-height:110px;resize:vertical;padding:10px 14px;border-radius:var(--st-r-md);border:1.5px solid var(--st-line);background:var(--st-surface);color:var(--st-ink);font:400 var(--st-fs-md)/1.5 var(--st-font)}
.pic input[type=text]{height:38px;padding:0 12px;border-radius:var(--st-r-md);border:1.5px solid var(--st-line);background:var(--st-surface);color:var(--st-ink);font:400 var(--st-fs-sm)/1 var(--st-font)}
.pic textarea:focus,.pic input:focus{outline:0;border-color:var(--st-focus);box-shadow:0 0 0 3px color-mix(in srgb,var(--st-focus) 20%,transparent)}
.pic-models{display:flex;flex-direction:column;gap:6px}
.pic-model{display:flex;flex-direction:column;align-items:flex-start;gap:2px;text-align:left;padding:10px 12px;border-radius:var(--st-r-md);border:1.5px solid var(--st-line);background:var(--st-surface);color:var(--st-ink);cursor:pointer;font:500 var(--st-fs-sm)/1.3 var(--st-font)}
.pic-model small{font-weight:400;color:var(--st-ink-muted);font-size:var(--st-fs-xs)}
.pic-model[aria-pressed="true"]{border-color:var(--st-accent);background:var(--st-accent-tint)}
.pic-seg{display:flex;gap:4px;padding:4px;background:var(--st-surface-2);border:1px solid var(--st-line);border-radius:var(--st-r-md)}
.pic-seg button{flex:1;height:32px;border:0;border-radius:10px;background:transparent;color:var(--st-ink-muted);font:500 var(--st-fs-sm)/1 var(--st-font);cursor:pointer}
.pic-seg button[aria-pressed="true"]{background:var(--st-surface);color:var(--st-ink);font-weight:700;box-shadow:var(--st-sh-card)}
.pic-ref{display:flex;gap:10px;align-items:center;font-size:var(--st-fs-sm);color:var(--st-ink-muted)}
.pic-ref img{width:56px;height:56px;object-fit:cover;border-radius:var(--st-r-sm);border:1px solid var(--st-line)}
.pic-note{font-size:var(--st-fs-sm);color:var(--st-warn-text);background:var(--st-warn-tint);border-radius:var(--st-r-md);padding:8px 12px}
.pic-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:var(--st-s-3)}
.pic-item{display:flex;flex-direction:column;gap:6px;min-width:0}
.pic-thumb{position:relative;display:block;aspect-ratio:1;border-radius:var(--st-r-md);overflow:hidden;background:var(--st-surface-2);border:1px solid var(--st-line-soft)}
.pic-pair{display:grid;grid-template-columns:1fr 1fr;gap:4px;aspect-ratio:1;align-content:center}
.pic-thumb img{width:100%;height:100%;object-fit:cover;display:block}
.pic-thumb--wait{display:flex;flex-direction:column;justify-content:center;gap:10px;padding:var(--st-s-4)}
.pic-cap{font-size:var(--st-fs-xs);color:var(--st-ink-muted);font-variant-numeric:tabular-nums;line-height:1.45}
.pic-cap b{color:var(--st-ink);font-weight:600}
.pic-cap .err{color:var(--st-danger-text);white-space:pre-wrap;word-break:break-word}
.pic-acts{display:flex;gap:6px;flex-wrap:wrap}
.pic-acts button{height:28px;padding:0 10px;font-size:var(--st-fs-xs)}
.pic-h{display:flex;align-items:baseline;justify-content:space-between;gap:var(--st-s-3);flex-wrap:wrap}
.pic-table{width:100%;border-collapse:collapse;font-size:var(--st-fs-sm);font-variant-numeric:tabular-nums}
.pic-table th,.pic-table td{padding:8px 10px;border-bottom:1px solid var(--st-line-soft);text-align:right;white-space:nowrap}
.pic-table th:first-child,.pic-table td:first-child{text-align:left}
.pic-table th{font-weight:600;color:var(--st-ink-soft);font-size:var(--st-fs-xs)}
.pic-table td.best{color:var(--st-accent-text);font-weight:700}
.pic-scroll{overflow-x:auto}
.pic-badge{display:inline-block;padding:1px 7px;border-radius:var(--st-r-pill);background:var(--st-accent-tint);color:var(--st-accent-text);font-size:11px;font-weight:600;margin-left:6px}
.pic-cmp-row{display:flex;flex-direction:column;gap:8px;padding:var(--st-s-3) 0;border-top:1px solid var(--st-line-soft)}
.pic-cmp-row:first-child{border-top:0;padding-top:0}
.pic-cmp-prompt{font-size:var(--st-fs-sm);color:var(--st-ink-soft);line-height:1.45}
.pic-cmp-prompt b{color:var(--st-ink)}
.pic-grid4{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:var(--st-s-3)}
@media (max-width:900px){.pic-grid4{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:600px){.pic-grid4{grid-template-columns:repeat(2,minmax(0,1fr))}}
.pic-check{display:flex;gap:8px;align-items:center;font-size:var(--st-fs-sm);color:var(--st-ink-soft);cursor:pointer}
.pic-check .muted{font-size:var(--st-fs-xs)}
.pic-live{position:absolute;left:0;right:0;bottom:0;display:flex;flex-direction:column;gap:6px;padding:10px 12px;background:color-mix(in srgb,var(--st-surface) 82%,transparent);font-size:var(--st-fs-xs);color:var(--st-ink)}
.pic-step-model{display:grid;grid-template-columns:minmax(0,420px) minmax(0,1fr);gap:var(--st-s-4);padding:var(--st-s-3) 0;border-top:1px solid var(--st-line-soft);align-items:start}
.pic-step-model:first-child{border-top:0;padding-top:0}
.pic-step-side{display:flex;flex-direction:column;gap:var(--st-s-3);min-width:0}
.pic-step-side input[type=range]{width:100%;accent-color:var(--st-accent)}
.pic-strip{display:grid;grid-template-columns:repeat(auto-fill,minmax(64px,1fr));gap:6px}
.pic-strip button{padding:0;border:2px solid transparent;border-radius:var(--st-r-sm);overflow:hidden;background:var(--st-surface-2);cursor:pointer;aspect-ratio:1;position:relative}
.pic-strip button img{width:100%;height:100%;object-fit:cover;display:block}
.pic-strip button span{position:absolute;left:3px;bottom:2px;font-size:10px;font-weight:700;color:#fff;text-shadow:0 1px 2px #000}
.pic-strip button[aria-pressed="true"]{border-color:var(--st-accent)}
@media (max-width:700px){.pic-step-model{grid-template-columns:minmax(0,1fr)}}
.pic-now-row{display:flex;flex-direction:column;gap:8px;padding:var(--st-s-2) 0}
.pic-now-bar{display:grid;grid-template-columns:7em minmax(0,1fr) 10em;gap:var(--st-s-3);align-items:center;font-size:var(--st-fs-xs);color:var(--st-ink-soft)}
.pic-thumb--wait .pic-now-bar{grid-template-columns:1fr;gap:4px}
@media (max-width:600px){.pic-now-bar{grid-template-columns:6em minmax(0,1fr)}.pic-now-bar .muted{grid-column:2}}
/* the big view: a picture over the page, click beside it or Esc to close, arrows for the next one */
.pic-lb{position:fixed;inset:0;z-index:200;display:flex;align-items:center;justify-content:center;background:rgba(0,0,0,.82);padding:4vh 4vw}
.pic-lb[hidden]{display:none}
.pic-lb figure{margin:0;display:flex;flex-direction:column;align-items:center;gap:10px;max-width:100%;max-height:100%}
.pic-lb img{max-width:92vw;max-height:84vh;object-fit:contain;border-radius:var(--st-r-md);box-shadow:0 20px 60px rgba(0,0,0,.5);background:#111}
.pic-lb figcaption{color:#e8e8e8;font-size:var(--st-fs-sm);text-align:center;max-width:80ch}
.pic-lb button{position:absolute;top:50%;transform:translateY(-50%);width:48px;height:48px;border-radius:50%;border:0;background:rgba(255,255,255,.14);color:#fff;font-size:26px;line-height:1;cursor:pointer}
.pic-lb button:hover{background:rgba(255,255,255,.26)}
.pic-lb .prev{left:2vw}.pic-lb .next{right:2vw}
.pic-lb .close{top:3vh;right:2vw;transform:none;font-size:22px;width:40px;height:40px}
.pic-model-h{font-size:var(--st-fs-md);font-weight:700;margin:var(--st-s-2) 0 0}
@media (max-width:860px){.pic-top{grid-template-columns:minmax(0,1fr)}.pic{padding:var(--st-s-4)}}
@media (max-width:600px){.pic-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
`;
  const MODES = {gpu0: "One card", "te-gpu1": "Text encoder on GPU 1", split: "Layer split", parallel: "One picture per card"};
  const MODE_ORDER = ["gpu0", "te-gpu1", "split", "parallel"];
  const NAMES = {higgsfield: "GPT Image 2.6", "z-image": "Z-Image Turbo", flux3: "Flux-3 Klein", "h3-q4": "MiniMax H3 (Q4)", "h3-q8": "MiniMax H3 (Q8)", "qwen-edit": "Qwen Image Edit"};
  const SIZES = [["Square", 1024, 1024], ["Landscape", 1216, 832], ["Portrait", 832, 1216]];
  const PHASE = {starting: "Starting", loading: "Loading the model", drawing: "Drawing", finishing: "Finishing"};

  let pic = null, bench = null, built = false, drawing = [];
  let model = store.get("pic.model", "z-image"), size = +store.get("pic.size", 0) || 0, ref = "";
  let picTimer = 0, benchTimer = 0, sending = false;
  const visible = () => $("view-pictures") && !$("view-pictures").hidden;

  async function getJSON(url) {
    const r = await fetch(url, {signal: AbortSignal.timeout ? AbortSignal.timeout(20000) : undefined});
    if (!r.ok) throw new Error(r.status);
    return r.json();
  }
  const img = (kind, name, v, thumb) => `api/${kind}/img/${encodeURIComponent(name)}?v=${v}${thumb ? "&size=thumb" : ""}`;

  function build() {
    if (built) return;
    built = true;
    document.head.insertAdjacentHTML("beforeend", `<style>${css}</style>`);
    $("pic").innerHTML = `
      <div class="st-card" id="pic-now" hidden>
        <span class="card-title">Drawing now</span>
        <div id="pic-now-rows"></div>
      </div>
      <div class="pic-top" id="pic-make-wrap">
        <div class="st-card" id="pic-form">
          <span class="card-title">Make a picture</span>
          <div class="pic-field"><span class="pic-label">Model</span><div class="pic-models" id="pic-models"></div></div>
          <div class="pic-field" id="pic-ref-field" hidden><span class="pic-label">Picture to change</span><div class="pic-ref" id="pic-ref"></div></div>
          <label class="pic-field"><span class="pic-label" id="pic-prompt-label">What should it show?</span>
            <textarea id="pic-prompt" placeholder="A lighthouse at golden hour, 35mm photo"></textarea></label>
          <div class="pic-field" id="pic-size-field"><span class="pic-label">Shape</span><div class="pic-seg" id="pic-size"></div></div>
          <label class="pic-field"><span class="pic-label">Seed (empty = a new one each time)</span>
            <input type="text" id="pic-seed" inputmode="numeric" placeholder="random"></label>
          <label class="pic-check"><input type="checkbox" id="pic-sharp"> Sharp preview while drawing <span class="muted">(real look, 2-3 s slower per step)</span></label>
          <div class="pic-note" id="pic-busy" hidden></div>
          <button class="st-btn st-btn--primary" id="pic-go">Make picture</button>
        </div>
        <div class="st-card">
          <span class="card-title">Your pictures</span>
          <p class="muted small" id="pic-empty">Nothing made yet.</p>
          <div class="pic-grid" id="pic-jobs"></div>
        </div>
      </div>
      <div class="st-card" id="pic-steps" hidden>
        <div class="pic-h"><span class="card-title">Step by step</span><span class="muted small" id="pic-steps-note"></span></div>
        <p class="muted small">The picture after every drawing step. Drag the slider or tap a step.</p>
        <div id="pic-steps-rows"></div>
      </div>
      <div class="st-card" id="pic-cmp" hidden>
        <div class="pic-h"><span class="card-title">Quality comparison</span><span class="muted small" id="pic-cmp-note"></span></div>
        <p class="muted small">The same prompt for every model, side by side. Tap a picture to see it full size.</p>
        <div id="pic-cmp-rows"></div>
      </div>
      <div class="st-card" id="pic-bench" hidden>
        <div class="pic-h"><span class="card-title">Benchmark on the two RTX 3060s</span><span class="muted small" id="pic-bench-note"></span></div>
        <p class="muted small">Every model draws the same picture: a lighthouse with a sign reading "MOEHNESEE 1913", seed 42, 1024×1024.
          Qwen Image Edit turns Z-Image's picture into a snowy night. Time per picture includes loading the model.</p>
        <div class="pic-scroll"><table class="pic-table" id="pic-bench-table"></table></div>
        <div id="pic-bench-models"></div>
      </div>`;
    $("pic-size").innerHTML = SIZES.map(([l], i) => `<button type="button" data-i="${i}" aria-pressed="${i === size}">${l}</button>`).join("");
    $("pic-size").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; size = +b.dataset.i; store.set("pic.size", size); paintForm(); };
    $("pic-models").onclick = (e) => { const b = e.target.closest("button"); if (!b) return; model = b.dataset.m; store.set("pic.model", model); paintForm(); };
    $("pic-go").onclick = make;
    $("pic-sharp").checked = store.get("pic.sharp", "0") === "1";
    $("pic-sharp").onchange = () => store.set("pic.sharp", $("pic-sharp").checked ? "1" : "0");
    $("pic-prompt").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) make(); });
    $("pic-jobs").onclick = (e) => {
      const b = e.target.closest("button[data-act]"); if (!b) return;
      const j = (pic.jobs || []).find((x) => x.id === b.dataset.id); if (!j) return;
      if (b.dataset.act === "edit") {
        const ed = (pic.models || []).find((m) => m.edit);
        if (!ed) return say("warn", "No edit model", "Qwen Image Edit is not installed.");
        model = ed.id; ref = j.id; $("pic-prompt").value = ""; paintForm(); $("pic-prompt").focus();
        $("pic-form").scrollIntoView({behavior: "smooth", block: "start"});
      } else if (b.dataset.act === "again") {
        model = j.model; $("pic-prompt").value = j.prompt; $("pic-seed").value = "";
        if (j.ref) ref = j.ref;
        const si = SIZES.findIndex(([, w, h]) => w === j.w && h === j.h); if (si >= 0) size = si;
        paintForm(); $("pic-form").scrollIntoView({behavior: "smooth", block: "start"});
      } else if (b.dataset.act === "stop") {
        fetch("api/pic/cancel", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({id: j.id})}).then(loadPic);
      }
    };
  }

  function paintForm() {
    const models = (pic && pic.models) || [];
    if (!models.some((m) => m.id === model) && models.length) model = models[0].id;
    $("pic-models").innerHTML = models.map((m) => `<button type="button" class="pic-model" data-m="${esc(m.id)}" aria-pressed="${m.id === model}">
      ${esc(m.label)}<small>${esc(m.note)}</small></button>`).join("") || `<p class="muted small">No models installed.</p>`;
    const cur = models.find((m) => m.id === model), edit = !!(cur && cur.edit);
    $("pic-ref-field").hidden = !edit;
    $("pic-size-field").hidden = edit;
    $("pic-prompt-label").textContent = edit ? "What should change?" : "What should it show?";
    $("pic-prompt").placeholder = edit ? "Make it a snowy night" : "A lighthouse at golden hour, 35mm photo";
    const rj = ref && (pic.jobs || []).find((j) => j.id === ref && j.status === "done");
    $("pic-ref").innerHTML = rj ? `<img src="${img("pic", rj.id + ".png", rj.mtime, true)}" alt=""><span>${esc(rj.prompt.slice(0, 80))}</span>`
      : `<span>Press <b>Change</b> under one of your pictures.</span>`;
    for (const b of $("pic-size").children) b.setAttribute("aria-pressed", String(+b.dataset.i === size));
    const busy = pic && pic.busy;
    const running = pic && (pic.jobs || []).some((j) => j.status === "queued" || j.status === "running");
    $("pic-busy").hidden = !busy || running;
    $("pic-busy").textContent = busy || "";
    $("pic-go").disabled = sending || !!busy || !models.length || (edit && !rj) || (pic && pic.online === false);
    $("pic-go").textContent = sending ? "Adding…" : running ? "Add to queue" : "Make picture";
  }

  function jobCard(j) {
    const done = j.status === "done", err = j.status === "error";
    const took = j.finished && j.started ? j.finished - j.started : null;
    let thumb;
    if (done) {
      thumb = `<a class="pic-thumb" href="${img("pic", j.id + ".png", j.mtime)}" target="_blank" rel="noopener"><img loading="lazy" src="${img("pic", j.id + ".png", j.mtime, true)}" alt="${esc(j.prompt)}"></a>`;
    } else if (err) {
      thumb = `<div class="pic-thumb pic-thumb--wait"><span class="pic-cap"><span class="err">${esc(j.error || "Failed")}</span></span></div>`;
    } else if (j.status === "queued") {
      thumb = `<div class="pic-thumb pic-thumb--wait"><span class="pic-cap"><b>In line${j.place ? ` · #${j.place}` : ""}</b><br>starts when the one before is done</span></div>`;
    } else {
      const pct = j.steps ? Math.round(100 * (j.step || 0) / j.steps) : null;
      if (j.preview) {
        thumb = `<div class="pic-thumb"><img src="${img("pic", j.id + ".preview.png", j.preview, true)}" alt="Preview">
          <div class="pic-live"><span>${esc(PHASE[j.phase] || "Drawing")}${j.steps ? ` · step ${j.step} of ${j.steps}` : ""}</span>
          <div class="st-progress"><div class="st-progress__bar" style="width:${pct == null ? 4 : pct}%"></div></div></div></div>`;
      } else
      thumb = `<div class="pic-thumb pic-thumb--wait"><span class="pic-cap"><b>${esc(PHASE[j.phase] || "Waiting")}</b>${j.steps ? ` · step ${j.step} of ${j.steps}` : ""}</span>
        <div class="st-progress"><div class="st-progress__bar" style="width:${pct == null ? (j.phase === "finishing" ? 100 : 4) : pct}%"></div></div></div>`;
    }
    const acts = done ? `<button class="st-btn st-btn--secondary" data-act="edit" data-id="${esc(j.id)}">Change</button><button class="st-btn st-btn--secondary" data-act="again" data-id="${esc(j.id)}">Again</button>`
      : err ? `<button class="st-btn st-btn--secondary" data-act="again" data-id="${esc(j.id)}">Try again</button>`
      : `<button class="st-btn st-btn--secondary" data-act="stop" data-id="${esc(j.id)}">${j.status === "queued" ? "Remove" : "Stop"}</button>`;
    return `<div class="pic-item">${thumb}<div class="pic-cap"><b>${esc(j.label || NAMES[j.model] || j.model)}</b>${took != null ? ` · ${secs(took)}` : ""} · seed ${esc(j.seed)}<br>${esc(j.prompt.length > 90 ? j.prompt.slice(0, 90) + "…" : j.prompt)}</div>
      <div class="pic-acts">${acts}</div></div>`;
  }

  function paintJobs() {
    const jobs = (pic && pic.jobs) || [];
    $("pic-empty").hidden = jobs.length > 0;
    $("pic-empty").textContent = pic && pic.online === false ? "The PC is asleep or unreachable." : "Nothing made yet.";
    const h = jobs.map(jobCard).join("");
    if ($("pic-jobs").dataset.h !== h) { $("pic-jobs").innerHTML = h; $("pic-jobs").dataset.h = h; }
  }

  async function make() {
    const cur = ((pic && pic.models) || []).find((m) => m.id === model);
    const prompt = $("pic-prompt").value.trim();
    if (!prompt) { $("pic-prompt").focus(); return; }
    const [, w, h] = SIZES[size] || SIZES[0];
    const body = {model, prompt, w, h, seed: $("pic-seed").value.trim(), sharp: $("pic-sharp").checked};
    if (cur && cur.edit) body.ref = ref;
    sending = true; paintForm();
    try {
      const r = await fetch("api/pic", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
      const d = await r.json();
      if (!d.ok) say("warn", "Could not start", d.error || "Unknown error");
    } catch (e) {
      say("error", "Could not start", "The dashboard did not answer.");
    }
    sending = false;
    await loadPic();
  }

  async function loadPic() {
    clearTimeout(picTimer);
    try { pic = await getJSON("api/pic"); } catch (e) { pic = pic || null; }
    showTab();
    if (built && pic && pic.enabled) { paintForm(); paintJobs(); }
    $("pic-make-wrap") && ($("pic-make-wrap").hidden = !(pic && pic.enabled));
    const running = pic && (pic.jobs || []).some((j) => j.status === "queued" || j.status === "running");
    picTimer = setTimeout(loadPic, !visible() ? 60000 : running ? 2000 : 10000);
  }

  // ---- what sd-cli is drawing right now (from /api/stats, the same as the Monitor's status card)
  const modeOf = (tag) => (tag || "").split("__")[1] || "";
  const barsHtml = (j) => [["Text encoder", j.te], ["Image", j.image]].map(([l, b]) => `<div class="pic-now-bar"><span>${l}</span>
    <div class="st-progress"><div class="st-progress__bar" style="width:${Math.max(0, Math.min(100, b.pct || 0))}%"></div></div><span class="muted">${esc(b.note || "")}</span></div>`).join("");
  function paintNow() {
    const list = drawing.filter((j) => j.source === "benchmark");     // your own pictures show in their own card
    $("pic-now").hidden = !list.length;
    const h = list.map((j) => {
      const md = modeOf(j.tag).replace(/-[ab]$/, "");
      return `<div class="pic-now-row"><div class="pic-cap"><b>Benchmark · ${esc(j.model)}</b>${md ? ` · ${esc(MODES[md] || md)}` : ""} · ${secs(j.elapsed)} so far</div>${barsHtml(j)}</div>`;
    }).join("");
    if ($("pic-now-rows").dataset.h !== h) { $("pic-now-rows").innerHTML = h; $("pic-now-rows").dataset.h = h; }
  }
  window.addEventListener("dash:stats", (e) => {
    const s = e.detail;
    drawing = (s && s.online !== false && s.pc && s.pc.pictures) || [];
    if (built) { paintNow(); paintBench(); }
  });

  // ---- benchmark
  function paintBench() {
    // "row" runs are not real in this sd.cpp build (it falls back to the layer split), so they are left out
    const fake = (m) => m === "row";
    const imgs = ((bench && bench.images) || []).filter((i) => !fake((i.name.slice(0, -4).split("__")[1] || "").replace(/-[ab]$/, "")));
    const res = ((bench && bench.results) || []).filter((r) => !fake(r.mode));
    $("pic-bench").hidden = !(bench && bench.enabled && (imgs.length || res.length || drawing.length));
    if ($("pic-bench").hidden) return;
    const live = drawing.filter((j) => j.source === "benchmark" && j.tag);
    const norm = (t) => (/__parallel-[ab]$/.test(t) ? t.replace(/-[ab]$/, "") : t);
    const models = [...new Set(res.map((r) => r.model).concat(imgs.map((i) => i.name.split("__")[0]), live.map((j) => j.tag.split("__")[0])))];
    const byTag = {};
    for (const r of res) byTag[r.tag || `${r.model}__${r.mode}`] = r;     // a re-run replaces the older line
    const modes = MODE_ORDER.filter((m) => res.some((r) => r.mode === m)).concat([...new Set(res.map((r) => r.mode))].filter((m) => !MODE_ORDER.includes(m)));
    const best = {};
    for (const m of models) {
      const ok = Object.values(byTag).filter((r) => r.model === m && r.rc === 0 && r.per_image_s != null);
      if (ok.length) best[m] = Math.min(...ok.map((r) => r.per_image_s));
    }
    const t = `<thead><tr><th>Seconds per picture</th>${modes.map((m) => `<th>${esc(MODES[m] || m)}</th>`).join("")}</tr></thead><tbody>` +
      models.map((m) => `<tr><td>${esc(NAMES[m] || m)}</td>${modes.map((md) => {
        const r = byTag[`${m}__${md}`];
        if (!r) return "<td class=\"muted\">·</td>";
        if (r.rc !== 0) return `<td class="muted" title="${esc(r.error || "")}">failed</td>`;
        return `<td class="${r.per_image_s === best[m] ? "best" : ""}">${fmt(r.per_image_s, 1)}</td>`;
      }).join("")}</tr>`).join("") + "</tbody>";
    if ($("pic-bench-table").dataset.h !== t) { $("pic-bench-table").innerHTML = t; $("pic-bench-table").dataset.h = t; }
    const gb = (mib) => (mib == null ? "–" : fmt(mib / 1024, 1));
    const cards = models.map((m) => {
      const tags = [...new Set(Object.keys(byTag).filter((k) => k.startsWith(m + "__")).concat(imgs.filter((i) => i.name.startsWith(m + "__")).map((i) => norm(i.name.slice(0, -4))),
        live.filter((j) => j.tag.startsWith(m + "__")).map((j) => norm(j.tag))))].filter((t) => MODE_ORDER.includes(t.split("__")[1]))
        .sort((a, b) => MODE_ORDER.indexOf(a.split("__")[1]) - MODE_ORDER.indexOf(b.split("__")[1]));
      return `<div class="pic-model-h">${esc(NAMES[m] || m)}</div><div class="pic-grid">` + tags.map((tag) => {
        const r = byTag[tag], mode = tag.split("__")[1];
        const pics = imgs.filter((i) => i.name === tag + ".png" || i.name.startsWith(tag + "-"));
        const th = pics.length > 1 ? `<div class="pic-pair">${pics.map((p) => `<a class="pic-thumb" href="${img("bench", p.name, p.mtime)}" target="_blank" rel="noopener"><img loading="lazy" src="${img("bench", p.name, p.mtime, true)}" alt="${esc(tag)}"></a>`).join("")}</div>`
          : pics.length ? pics.map((p) => `<a class="pic-thumb" href="${img("bench", p.name, p.mtime)}" target="_blank" rel="noopener"><img loading="lazy" src="${img("bench", p.name, p.mtime, true)}" alt="${esc(tag)}"></a>`).join("")
          : (() => {
            const j = live.find((x) => norm(x.tag) === tag);
            return j ? `<div class="pic-thumb pic-thumb--wait" data-live="${esc(tag)}"></div>`
              : `<div class="pic-thumb pic-thumb--wait"><span class="pic-cap">${r && r.rc !== 0 ? "No picture: the run failed" : "Waiting"}</span></div>`; })();
        const pk = (r && r.peak_mib) || {};
        const cap = !r ? "<b>" + esc(MODES[mode] || mode) + "</b> · waiting for the numbers"
          : r.rc !== 0 ? `<b>${esc(MODES[mode] || mode)}</b> · failed<br><span class="err">${esc((r.error || "").slice(-240))}</span>`
          : `<b>${esc(MODES[mode] || mode)}</b>${r.per_image_s === best[m] ? `<span class="pic-badge">fastest</span>` : ""}<br>` +
            `${fmt(r.per_image_s, 1)} s per picture${r.wall_s !== r.per_image_s ? ` (${fmt(r.wall_s, 1)} s for both)` : ""}<br>` +
            `drawing ${secs(r.sampling_s)} · text ${secs(r.encode_s)} · decode ${secs(r.vae_s)}<br>VRAM GPU 0 ${gb(pk["0"])} GB · GPU 1 ${gb(pk["1"])} GB`;
        return `<div class="pic-item">${th}<div class="pic-cap">${cap}</div></div>`;
      }).join("") + "</div>";
    }).join("");
    if ($("pic-bench-models").dataset.h !== cards) { $("pic-bench-models").innerHTML = cards; $("pic-bench-models").dataset.h = cards; }
    // the running card's bars change every poll: fill them in place, so the list itself is not rebuilt
    for (const el of $("pic-bench-models").querySelectorAll("[data-live]")) {
      const j = live.find((x) => norm(x.tag) === el.dataset.live);
      if (j) el.innerHTML = `<span class="pic-cap"><b>Drawing now</b> · ${secs(j.elapsed)}</span>${barsHtml(j)}`;
    }
    $("pic-bench-note").textContent = `${res.length} runs · ${imgs.length} pictures`;
  }

  // Quality comparison: one row per prompt, the models side by side.
  const CMP_MODELS = ["z-image", "flux3", "h3-q4", "h3-q8", "higgsfield"];
  // a cloud model for comparison: no time on this PC, so its caption says what it is instead
  const CLOUD = {higgsfield: "cloud, 1.25 credits"};
  function paintCompare() {
    const c = bench && bench.compare;
    const imgs = (c && c.images) || [], res = (c && c.results) || [];
    $("pic-cmp").hidden = !(imgs.length || res.length);
    if ($("pic-cmp").hidden) return;
    const prompts = [], text = {}, byKey = {};
    for (const r of res) {
      if (!prompts.includes(r.prompt_id)) prompts.push(r.prompt_id);
      if (r.prompt) text[r.prompt_id] = r.prompt;
      byKey[`${r.prompt_id}__${r.model}`] = r;
    }
    for (const i of imgs) { const p = i.name.split("__")[0]; if (!prompts.includes(p)) prompts.push(p); }
    const models = CMP_MODELS.concat([...new Set(res.map((r) => r.model))].filter((m) => !CMP_MODELS.includes(m)));
    const h = prompts.map((p) => `<div class="pic-cmp-row"><div class="pic-cmp-prompt"><b>${esc(p.replace(/-/g, " "))}</b>${text[p] ? ` · ${esc(text[p])}` : ""}</div>
      <div class="pic-grid4">${models.map((m) => {
        const key = `${p}__${m}`, r = byKey[key], im = imgs.find((i) => i.name === key + ".png");
        const th = im ? `<a class="pic-thumb" href="${img("compare", im.name, im.mtime)}" target="_blank" rel="noopener"><img loading="lazy" src="${img("compare", im.name, im.mtime, true)}" alt="${esc(NAMES[m] || m)}: ${esc(text[p] || p)}"></a>`
          : `<div class="pic-thumb pic-thumb--wait"><span class="pic-cap">${r && r.rc ? "Failed" : c.done ? "No picture" : "Waiting…"}</span></div>`;
        const cap = `<b>${esc(NAMES[m] || m)}</b>${CLOUD[m] ? ` (${esc(CLOUD[m])})`
          : r && r.rc === 0 && r.wall_s != null ? ` · ${secs(r.wall_s)}` : r && r.rc ? " · failed" : ""}`;
        return `<div class="pic-item">${th}<div class="pic-cap">${cap}</div></div>`;
      }).join("")}</div></div>`).join("");
    if ($("pic-cmp-rows").dataset.h !== h) { $("pic-cmp-rows").innerHTML = h; $("pic-cmp-rows").dataset.h = h; }
    $("pic-cmp-note").textContent = c.done ? `${imgs.length} pictures · done` : `${imgs.length} pictures so far`;
  }

  // Step by step: per model the picture after each drawing step, a slider and a strip to pick one
  const stepPick = {};
  const stepLabel = (n) => (n === "final.png" ? "Final" : `Step ${parseInt((n.match(/(\d+)/) || [0, 0])[1], 10)}`);
  function paintSteps() {
    const st = bench && bench.steps, imgs = (st && st.images) || [];
    $("pic-steps").hidden = !imgs.length;
    if (!imgs.length) return;
    const models = [...new Set(imgs.map((i) => i.model))];
    const order = (a, b) => (a.name === "final.png") - (b.name === "final.png") || a.name.localeCompare(b.name);
    const sig = JSON.stringify(imgs.map((i) => i.model + i.name + i.mtime));
    if ($("pic-steps-rows").dataset.sig !== sig) {
      $("pic-steps-rows").dataset.sig = sig;
      $("pic-steps-rows").innerHTML = models.map((m) => {
        const list = imgs.filter((i) => i.model === m).sort(order);
        const r = ((st.results || []).find((x) => x.model === m)) || {};
        return `<div class="pic-step-model" data-m="${esc(m)}">
          <a class="pic-thumb" target="_blank" rel="noopener" data-big><img alt="${esc(NAMES[m] || m)}"></a>
          <div class="pic-step-side"><div class="pic-model-h" style="margin:0">${esc(NAMES[m] || m)}</div>
            <div class="pic-cap" data-cap></div>
            <input type="range" min="0" max="${list.length - 1}" step="1" aria-label="Step">
            <div class="pic-strip">${list.map((i, k) => `<button type="button" data-k="${k}" title="${esc(stepLabel(i.name))}">
              <img loading="lazy" src="api/steps/img/${encodeURIComponent(m)}/${encodeURIComponent(i.name)}?v=${i.mtime}&size=thumb" alt="">
              <span>${i.name === "final.png" ? "✓" : esc(stepLabel(i.name).slice(5))}</span></button>`).join("")}</div>
            ${r.wall_s != null ? `<div class="pic-cap">${esc(secs(r.wall_s))} in total${r.steps ? ` · ${esc(r.steps)} steps` : ""}</div>` : ""}</div></div>`;
      }).join("");
      for (const row of $("pic-steps-rows").children) {
        const m = row.dataset.m, list = imgs.filter((i) => i.model === m).sort(order);
        const show = (k) => {
          k = Math.max(0, Math.min(list.length - 1, k)); stepPick[m] = list[k].name;
          const i = list[k], base = `api/steps/img/${encodeURIComponent(m)}/${encodeURIComponent(i.name)}?v=${i.mtime}`;
          row.querySelector("[data-big]").href = base;
          row.querySelector("[data-big] img").src = base + "&size=thumb";
          row.querySelector("[data-cap]").textContent = `${stepLabel(i.name)} of ${list.filter((x) => x.name !== "final.png").length}`;
          row.querySelector("input").value = k;
          for (const b of row.querySelectorAll(".pic-strip button")) b.setAttribute("aria-pressed", String(+b.dataset.k === k));
        };
        row.querySelector("input").oninput = (e) => show(+e.target.value);
        row.querySelector(".pic-strip").onclick = (e) => { const b = e.target.closest("button"); if (b) show(+b.dataset.k); };
        const keep = list.findIndex((i) => i.name === stepPick[m]);
        show(keep >= 0 ? keep : list.length - 1);
      }
    }
    $("pic-steps-note").textContent = st.done ? `${models.length} models · done` : `${imgs.length} pictures so far`;
  }

  async function loadBench() {
    clearTimeout(benchTimer);
    try { bench = await getJSON("api/bench"); } catch (e) { /* keep the last answer */ }
    showTab();
    if (built) { paintSteps(); paintCompare(); paintBench(); }
    benchTimer = setTimeout(loadBench, visible() ? 20000 : 120000);
  }

  function showTab() {
    const on = !!((pic && pic.enabled) || (bench && bench.enabled));
    const b = $("tab-btn-pictures");
    if (b) b.hidden = !on;
    if (on && visible()) build();
  }

  // ---- big view: clicking a picture opens it over the page instead of a new tab
  let lb = null, lbList = [], lbAt = 0;
  function lbShow(i) {
    if (!lbList.length) return;
    lbAt = (i + lbList.length) % lbList.length;
    const a = lbList[lbAt];
    const im = lb.querySelector("img");
    const small = a.querySelector("img");
    im.src = small && small.currentSrc ? small.currentSrc : "";       // the thumb at once, the full PNG when it arrives
    const full = new Image(); full.onload = () => { if (lbList[lbAt] === a) im.src = full.src; }; full.src = a.href;
    const item = a.closest(".pic-item, .pic-step-model");
    const capEl = item && item.querySelector(".pic-cap");
    lb.querySelector("figcaption").textContent = capEl ? capEl.innerText.split("\n").map((x) => x.trim()).filter(Boolean).join(" · ") : "";
    lb.querySelector(".prev").hidden = lb.querySelector(".next").hidden = lbList.length < 2;
  }
  function lbOpen(a) {
    if (!lb) {
      document.body.insertAdjacentHTML("beforeend", `<div class="pic-lb" id="pic-lb" hidden role="dialog" aria-modal="true" aria-label="Picture">
        <figure><img alt=""><figcaption></figcaption></figure>
        <button class="prev" aria-label="Previous picture">‹</button><button class="next" aria-label="Next picture">›</button>
        <button class="close" aria-label="Close">✕</button></div>`);
      lb = $("pic-lb");
      lb.onclick = (e) => {
        if (e.target.closest(".prev")) return lbShow(lbAt - 1);
        if (e.target.closest(".next")) return lbShow(lbAt + 1);
        if (e.target.tagName !== "IMG") lbClose();                       // anywhere beside the picture closes it
      };
      document.addEventListener("keydown", (e) => {
        if (!lb || lb.hidden) return;
        if (e.key === "Escape") lbClose();
        else if (e.key === "ArrowLeft") lbShow(lbAt - 1);
        else if (e.key === "ArrowRight") lbShow(lbAt + 1);
      });
    }
    const section = a.closest(".st-card") || $("pic");
    lbList = [...section.querySelectorAll("a.pic-thumb[href]")];
    lb.hidden = false;
    document.documentElement.style.overflow = "hidden";
    lbShow(Math.max(0, lbList.indexOf(a)));
  }
  function lbClose() { lb.hidden = true; document.documentElement.style.overflow = ""; }
  document.addEventListener("click", (e) => {
    const a = e.target.closest("#pic a.pic-thumb[href]");
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;     // ⌘-click still opens a tab
    e.preventDefault();
    lbOpen(a);
  });

  window.addEventListener("dash:tab", (e) => {
    if (e.detail !== "pictures") return;
    build(); if (pic) { paintForm(); paintJobs(); } paintNow(); paintSteps(); paintCompare(); paintBench();
    loadPic(); loadBench();
  });
  if (visible()) build();
  loadPic(); loadBench();
})();
