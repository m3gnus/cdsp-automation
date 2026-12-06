/* Control UI front end, served from disk by web_ui.py.  Two polls keep it
   current while the page is visible: /api/live every second (level, volume,
   mute, source, MOTU) and /api/status every ten seconds (services, speaker,
   source availability, per-source volumes). */
let lastStatus = null;
let live = null;
let audioState = null;
let audioLoaded = false;
let audioSaveTimer = null;
let audioSaving = false;
let audioDirty = false;
let audioEditGeneration = 0;
let audioBridge = {};
let audioCapability = {};
let speakerState = null;
let pendingSpeakerId = null;

const qs = s => document.querySelector(s);
const qsa = s => Array.from(document.querySelectorAll(s));
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));

/* Volume slider taper. A range input is linear, which crams the loud end --
   where fine adjustment actually matters -- into a sliver: across -100..0 dB
   the step from -6 to -3 was 3% of the slider. Like a mixing-desk fader,
   the top TAPER_FINE_DB below the maximum gets TAPER_FINE_FRAC of the
   travel and the rest of the range shares what is left. Positions run
   0..TAPER_STEPS for a smooth drag; levels are snapped to the control's own
   step, so a slider never offers a value the device cannot hold. Every
   level round-trips exactly (level -> position -> level), so a slider
   rendered from the device's current level never implies a change. */
const TAPER_STEPS = 1000, TAPER_FINE_DB = 24, TAPER_FINE_FRAC = 0.7;
function taper(min, max, step) {
  const snap = db => Math.min(max, Math.max(min, Math.round(db / step) * step));
  const knee = max - TAPER_FINE_DB;
  const linear = !(knee > min);
  const kneePos = TAPER_STEPS * (1 - TAPER_FINE_FRAC);
  return {
    toDb(pos) {
      if (!(max > min)) return min;
      pos = Math.min(TAPER_STEPS, Math.max(0, Number(pos)));
      let db;
      if (linear) db = min + (max - min) * pos / TAPER_STEPS;
      else if (pos <= kneePos) db = min + (knee - min) * pos / kneePos;
      else db = knee + (max - knee) * (pos - kneePos) / (TAPER_STEPS - kneePos);
      return snap(db);
    },
    toPos(db) {
      if (!(max > min)) return 0;
      db = Math.min(max, Math.max(min, Number(db)));
      let pos;
      if (linear) pos = (db - min) / (max - min) * TAPER_STEPS;
      else if (db <= knee) pos = (db - min) / (knee - min) * kneePos;
      else pos = kneePos + (db - knee) / (max - knee) * (TAPER_STEPS - kneePos);
      return Math.round(pos);
    },
  };
}
const CLOCK_LOCALE = "en-GB";
const CLOCK_TIME = { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false };
const fmtClock = d => d.toLocaleTimeString(CLOCK_LOCALE, CLOCK_TIME);

function toast(msg) {
  const t = qs("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove("show"), 4200);
}
function statusClass(v) {
  if (v === true || v === "active" || v === "ok" || v === "installed" || v === "running") return "ok";
  if (v === false || v === "failed" || v === "inactive" || v === "dead" || v === "not-found" || v === "not found") return "bad";
  return "warn";
}
function serviceText(s) {
  if (!s) return "unknown";
  if (s.load === "not-found") return "not found";
  return s.active || "unknown";
}
/* The server only demands a token when INSTALLATION_UI_TOKEN is set.  The
   page is handed one through #token=... (so it never lands in a URL the
   server logs), keeps it in localStorage for later visits, and asks for it
   once if a state change comes back 401. */
const TOKEN_KEY = "cdspControlToken";
let controlToken = "";
function storeToken(value) {
  controlToken = value;
  try { window.localStorage.setItem(TOKEN_KEY, value); } catch (e) { /* private mode */ }
}
(function loadToken() {
  let fromHash = "";
  try {
    fromHash = (new URLSearchParams((location.hash || "").replace(/^#/, "")).get("token") || "").trim();
  } catch (e) { fromHash = ""; }
  if (fromHash) {
    storeToken(fromHash);
    history.replaceState(null, "", location.pathname + location.search);
    return;
  }
  try { controlToken = window.localStorage.getItem(TOKEN_KEY) || ""; } catch (e) { controlToken = ""; }
})();
async function api(path, options = {}, retried = false) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  if (controlToken) headers["Authorization"] = `Bearer ${controlToken}`;
  const res = await fetch(path, { ...options, headers });
  const text = await res.text();
  const data = text ? JSON.parse(text) : {};
  if (res.status === 401 && !retried) {
    const entered = (window.prompt("This control UI requires its shared secret (INSTALLATION_UI_TOKEN):") || "").trim();
    if (entered) {
      storeToken(entered);
      return api(path, options, true);
    }
  }
  if (!res.ok) {
    const err = new Error(data.error || text || res.statusText);
    err.status = res.status; err.data = data;
    throw err;
  }
  return data;
}

/* ---------------- rendering ---------------- */
function tile(cap, val, cls = "", sub = "") {
  return `<div class="tile"><div class="cap">${cap}</div>
    <div class="val ${cls}">${val}</div>${sub ? `<div class="sub2">${sub}</div>` : ""}</div>`;
}

function renderHealth(data) {
  const svcs = data.services || {};
  const required = Object.values(svcs).filter(s => s.required);
  const active = required.filter(s => s.active === "active").length;
  const allOk = active === required.length;
  const time = fmtClock(new Date());
  qs("#health").innerHTML =
    `<span class="chip"><span class="dot ${allOk ? "ok" : "bad"}"></span>${active}/${required.length} systems</span>` +
    `<span class="chip" title="local time">${time}</span>`;
}

/* ---------------- Remote: one control panel ---------------- */
const SOURCE_LABELS = { streamer: "Streamer", gadget: "USB Gadget", toslink: "TOSLINK", analog: "Analog" };
const titleCase = v => v ? v[0].toUpperCase() + v.slice(1) : "—";
// The freshest CamillaDSP reading: the live poll, else the last status sweep.
const camilla = () => (live && live.camilla && live.camilla.ok) ? live.camilla : (lastStatus?.camilla || {});
const sourceState = () => Object.assign({}, lastStatus?.source || {}, live?.source || {});

function renderSite(name) {
  if (!name) return;
  qs("#siteName").textContent = name;
  document.title = `${name} — audio control`;
}

function renderSignal(db) {
  const lo = -65, hi = -8;
  const has = db != null && db > -200;
  const norm = has ? Math.max(0, Math.min(1, (db - lo) / (hi - lo))) : 0;
  qs("#signalBar").style.width = `${(norm * 100).toFixed(1)}%`;
  qs("#signalText").textContent = has ? `${Number(db).toFixed(1)} dBFS` : "no input";
}

let sourceBusy = false;
function renderSource() {
  const src = sourceState();
  const available = src.available || {};
  const mode = src.mode || "auto";
  qs("#nowSource").textContent = SOURCE_LABELS[src.current] || titleCase(src.current);
  qs("#sourceMode").textContent = mode === "auto" ? "auto" : "manual";
  qs("#sourceMode").className = "badge " + (mode === "auto" ? "ok" : "warn");
  const dis = sourceBusy ? "disabled" : "";
  const btns = [`<button class="btn src ${mode === "auto" ? "on" : ""}" data-source-action="auto" ${dis}>
      <div class="k">mode</div><div class="n">Auto</div></button>`];
  for (const [key, item] of Object.entries(available)) {
    const k = src.current === key ? (mode === key ? "● held" : "● live") : (item.exists ? "source" : "n/a");
    btns.push(`<button class="btn src ${mode === key ? "on" : ""}" data-source-action="${esc(key)}" ${item.exists && !sourceBusy ? "" : "disabled"}>
      <div class="k">${k}</div><div class="n">${esc(item.label)}</div></button>`);
  }
  const html = btns.join("");
  // Rebuilt only on a change, so a poll never swaps a button under a tap.
  const panel = qs("#sourcePanel");
  if (panel._html !== html) {
    panel._html = html; panel.innerHTML = html;
    qsa("[data-source-action]").forEach(b => b.addEventListener("click", sourceAction));
  }
  qs("#sourceCaption").textContent = mode === "auto" ? "Priority auto-switch." : "Manual override held; Auto hands it back to the switcher.";
}

function renderVolume() {
  const c = camilla();
  const vol = c.volume_db != null ? Number(c.volume_db) : null;
  const volMax = c.volume_max_db != null ? Number(c.volume_max_db) : 0;
  const readout = qs("#volReadout");
  readout.textContent = vol == null ? "—" : vol.toFixed(1);
  readout.classList.toggle("muted", !!c.muted);
  qs("#volSub").textContent = c.volume_max_db != null ? `dB · max ${volMax.toFixed(0)}` : "dB";
  // The controls never offer more than the ceiling the server enforces.
  const range = qs("#volRange"), num = qs("#volNum"), focus = document.activeElement;
  range.min = Math.min(-50, volMax); range.max = volMax;
  num.min = Math.min(-80, volMax); num.max = volMax;
  const unknown = vol == null;
  [range, num, qs("#muteBtn"), ...qsa("[data-vol-step]")].forEach(el => { el.disabled = unknown; });
  if (!unknown && focus !== range) range.value = vol;
  if (!unknown && focus !== num) num.value = vol.toFixed(1);
  const mute = qs("#muteBtn");
  mute.textContent = c.muted ? "Unmute" : "Mute";
  mute.classList.toggle("is-muted", !!c.muted);
}

function renderSpeakerSummary() {
  const el = qs("#speakerSummary");
  if (!speakerState) { el.textContent = "—"; return; }
  const selection = speakerState.selection || {}, status = speakerState.status || {};
  const selected = (speakerState.catalog || {})[selection.selected] || {};
  const active = selected.available && status.applied === selection.selected && status.ok && speakerState.ready;
  el.innerHTML = `${esc(selected.label || selection.selected || "—")} <span class="badge ${active ? "ok" : "warn"}">${active ? "active" : "switching"}</span>`;
}

function renderHome() {
  renderSignal(camilla().signal_db);
  renderVolume();
  renderSource();
}

/* Apply a write's reply at once rather than waiting for the next poll. */
function applyCamilla(cam) {
  if (!cam || cam.volume_db == null) return;
  if (live && live.camilla && live.camilla.ok) Object.assign(live.camilla, { volume_db: cam.volume_db, muted: cam.muted, volume_max_db: cam.volume_max_db });
  if (lastStatus) lastStatus.camilla = Object.assign({}, lastStatus.camilla, cam);
  renderVolume();
}
async function setVolume(payload) {
  try { applyCamilla((await api("/api/camilla/volume", { method: "POST", body: JSON.stringify(payload) })).camilla); }
  catch (e) { toast(e.message); }
}
/* Steps queue while a write is in flight and go out as one delta. */
let volumeBusy = false, volumePending = 0;
async function stepVolume(step) {
  volumePending += step;
  if (volumeBusy) return;
  volumeBusy = true;
  try {
    while (volumePending !== 0) {
      const delta = volumePending; volumePending = 0;
      applyCamilla((await api("/api/camilla/volume", { method: "POST", body: JSON.stringify({ delta_db: delta }) })).camilla);
    }
  } catch (err) { volumePending = 0; toast(err.message); }
  finally { volumeBusy = false; }
}
/* Press and hold repeats, like the remote's volume keys. */
function holdRepeat(button, action) {
  let timer = null, first = null;
  const stop = () => { clearTimeout(first); clearInterval(timer); first = timer = null; };
  button.addEventListener("pointerdown", e => {
    if (button.disabled) return;
    e.preventDefault(); stop(); action();
    first = setTimeout(() => { timer = setInterval(action, 180); }, 450);
  });
  ["pointerup", "pointerleave", "pointercancel"].forEach(ev => button.addEventListener(ev, stop));
  button.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); action(); } });
}
async function sourceAction(e) {
  const source = e.currentTarget.dataset.sourceAction;
  sourceBusy = true; renderSource();
  try {
    const d = await api("/api/source", { method: "POST", body: JSON.stringify({ source }) });
    if (lastStatus && d.source) lastStatus.source = d.source;
    if (live && live.source && d.source) live.source = { mode: d.source.mode, current: d.source.current };
  } catch (err) { toast(err.message); }
  finally { sourceBusy = false; renderSource(); }
}
async function ampsOff() {
  const b = qs("#ampOff"); b.disabled = true;
  try {
    await api("/api/amps/off", { method: "POST", body: "{}" });
    toast("Amps turned off · automatic trigger remains enabled");
  } catch (err) { toast(err.message); }
  finally { b.disabled = false; }
}

/* ---------------- audio EQ ---------------- */
const EQ_TYPES = ["Peaking","Lowshelf","Highshelf","Lowpass","Highpass","Bandpass","Notch"];
const EQ_GAIN_TYPES = new Set(["Peaking","Lowshelf","Highshelf"]);
const eqSupportsGain = band => EQ_GAIN_TYPES.has(band.type);
const eqFixed = band => ["low","high"].includes(band.id);
// A fresh band id that no existing band (imported ones included) uses.
function eqNewBandId() {
  const used = new Set((audioState ? audioState.bands : []).map(b => b.id));
  let id; do { id = `band_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`; } while (used.has(id));
  return id;
}

function renderEqBands() {
  const bands = audioState.bands;
  qs("#eqBands").innerHTML = bands.map((b,i) => `<div class="eq-band">
    <label class="eq-power" title="${b.enabled?"Disable":"Enable"} band ${i+1}"><span class="switch"><input aria-label="Band ${i+1} enabled" data-eq-index="${i}" data-eq-key="enabled" type="checkbox" ${b.enabled?"checked":""}><span></span></span></label>
    <label class="eq-type">Type<select data-eq-index="${i}" data-eq-key="type" ${eqFixed(b)?"disabled":""}>${EQ_TYPES.map(t=>`<option ${t===b.type?"selected":""}>${t}</option>`).join("")}</select></label>
    <label>Frequency<input data-eq-index="${i}" data-eq-key="freq" type="number" min="20" max="20000" step="1" value="${b.freq}"></label>
    <label>Gain dB<input data-eq-index="${i}" data-eq-key="gain" type="number" min="${eqFixed(b)?-12:-24}" max="${eqFixed(b)?12:24}" step="0.1" value="${b.gain}" ${eqSupportsGain(b)?"":"disabled"}></label>
    <label>Q<input data-eq-index="${i}" data-eq-key="q" type="number" min="0.1" max="20" step="0.1" value="${b.q}"></label>
    <div class="row"><button class="btn sm ghost" data-eq-delete="${i}" aria-label="Delete band ${i+1}" ${bands.length<=1||eqFixed(b)?"disabled":""}>×</button></div></div>`).join("");
  qsa("[data-eq-key]").forEach(el => el.addEventListener("input", e => {
    const i=Number(e.target.dataset.eqIndex), key=e.target.dataset.eqKey, band=audioState.bands[i];
    if (e.target.type === "number") {
      // An emptied or half-typed field is not a value: wait for a real number.
      const v = e.target.valueAsNumber, min = Number(e.target.min), max = Number(e.target.max);
      if (!Number.isFinite(v) || v < min || v > max) return;
      band[key] = v;
    } else band[key] = e.target.type === "checkbox" ? e.target.checked : e.target.value;
    if (key === "type") { if (!eqSupportsGain(band)) band.gain = 0; renderEqBands(); }
    scheduleAudioSave();
  }));
  qsa("[data-eq-delete]").forEach(el => el.addEventListener("click", e => {
    audioState.bands.splice(Number(e.currentTarget.dataset.eqDelete), 1); renderAudioEditor(); scheduleAudioSave();
  }));
}

// Explains where the automatic preamp comes from: the highest point of the
// whole chain (user EQ plus speaker-profile filters), not these bands alone.
function eqHeadroomNote(h) {
  if (!audioState.auto_headroom) return " Automatic headroom is off: only the manual preamp applies.";
  if (!h || h.peak_db == null) return " Automatic headroom keeps the loudest point of the whole chain (this EQ plus the speaker profile's filters) below full scale.";
  const peak = Number(h.peak_db), where = h.peak_hz != null && h.output_channel != null
    ? ` at ${h.peak_hz >= 1000 ? (h.peak_hz/1000).toFixed(1)+" kHz" : Math.round(h.peak_hz)+" Hz"} on output ${Number(h.output_channel)+1}` : "";
  const missing = (h.not_counted || []).length
    ? ` <span class="warn">Partial estimate: these stages are not counted and can still push the output past full scale: ${(h.not_counted).map(esc).join("; ")}.</span>` : "";
  return ` Estimated whole-chain peak ${peak >= 0 ? "+" : ""}${peak.toFixed(1)} dB${where}; the preamp puts it ${Number(h.margin_db ?? 0).toFixed(1)} dB below full scale. The margin covers transients and rounding.${missing}`;
}

function renderAudioEditor(status = {}) {
  if (!audioState) return;
  renderEqBands();
  qs("#eqGlobal").innerHTML = `<div class="cap">Global EQ</div>
    <label class="row" style="margin-top:12px"><span class="switch"><input id="eqEnabled" type="checkbox" ${audioState.enabled?"checked":""}><span></span></span> Enabled</label>
    <label class="row" style="margin-top:12px"><span class="switch"><input id="eqHeadroom" type="checkbox" ${audioState.auto_headroom?"checked":""}><span></span></span> Automatic headroom</label>
    <label style="display:block;margin-top:14px" class="sub2">Headroom margin (dB)<input id="eqMargin" type="number" min="0" max="6" step="0.5" value="${audioState.headroom_margin_db ?? 1}" ${audioState.auto_headroom?"":"disabled"} style="margin-top:5px"></label>
    <label style="display:block;margin-top:14px" class="sub2">Manual preamp (dB)<input id="eqPreamp" type="number" min="-24" max="0" step="0.5" value="${audioState.preamp_db}" style="margin-top:5px"></label>
    <div class="sub2" style="margin-top:10px">Effective preamp: <b>${status.effective_preamp_db != null ? Number(status.effective_preamp_db).toFixed(1) : "pending"} dB</b>.${eqHeadroomNote(status.headroom)}</div>`;
  qs("#eqEnabled").addEventListener("change", e => { audioState.enabled=e.target.checked; scheduleAudioSave(); });
  qs("#eqHeadroom").addEventListener("change", e => { audioState.auto_headroom=e.target.checked; qs("#eqMargin").disabled=!e.target.checked; scheduleAudioSave(); });
  qs("#eqMargin").addEventListener("input", e => { audioState.headroom_margin_db=Number(e.target.value); scheduleAudioSave(); });
  qs("#eqPreamp").addEventListener("input", e => { audioState.preamp_db=Number(e.target.value); scheduleAudioSave(); });
  const spotifyBridge=audioBridge.spotify||{};
  const airplayReady=audioBridge.airplay_configured&&audioBridge.airplay_service_active===true&&audioBridge.live;
  const spotifyReady=audioBridge.spotify_configured&&audioBridge.live&&spotifyBridge.command_socket===true;
  const spotifyIdle=audioBridge.spotify_configured&&audioBridge.live&&spotifyBridge.receiver_socket===true&&!spotifyReady;
  const spotifyLabel=!audioBridge.spotify_configured?"Spotify sync not configured":spotifyReady?"Spotify ↔ master live":spotifyIdle?"Spotify ready · waiting for sender":"Spotify receiver unavailable";
  qs("#volumeArchitecture").innerHTML = `<div class="cap">Volume architecture</div><div class="val sm" style="margin-top:8px">One shared CamillaDSP master</div>
    <div class="sub2">Web UI, HID remote and network players change the same fader. The MOTU main output scales everything after it (loudness compensation follows it too); amplifier gains remain calibration stages.</div>
    <div class="row" style="margin-top:12px"><span class="badge ${airplayReady?"ok":"warn"}">${audioBridge.airplay_configured?(airplayReady?"AirPlay → master live":"AirPlay receiver unavailable"):"AirPlay sync not configured"}</span><span class="badge ${spotifyReady?"ok":"warn"}">${spotifyLabel}</span></div>
    <div class="sub2" style="margin-top:8px">Both receivers pass audio at unity. Spotify Connect mirrors changes in both directions once a sender connects; until then its receiver remains ready but volume sync is idle. AirPlay source changes control the master, but AirPlay cannot update the sender’s exact slider value when volume is changed here.</div>`;
  const l=audioState.loudness;
  qs("#loudnessPlan").innerHTML = `<div class="cap">ISO 226 loudness</div><div class="val sm" style="margin-top:8px">Fader-linked calibration</div>
    <label class="row" style="margin-top:12px"><span class="switch"><input data-loudness-check="enabled" type="checkbox" ${l.enabled?"checked":""} ${audioCapability.available?"":"disabled"}><span></span></span> Enabled</label>
    <div class="sub2" style="margin-top:8px">Set the master where you normally listen, play a 1 kHz sine, and enter the SPL you measure at the listening position. Phon equals SPL only at 1 kHz — a reading taken on music or noise will not give the right number. Compensation then follows the Main fader inside CamillaDSP and, once its calibration level is set, the MOTU main output.</div>
    <label class="sub2" style="display:block;margin-top:12px">Reference listening level (phon)<input data-loudness="reference_phon" type="number" min="40" max="90" step="1" value="${l.reference_phon}" style="margin-top:4px"></label>
    <label class="sub2" style="display:block;margin-top:10px">Reference master volume (dB)<input data-loudness="reference_volume_db" type="number" min="-60" max="0" step="0.5" value="${l.reference_volume_db}" style="margin-top:4px"></label>
    <label class="sub2" style="display:block;margin-top:10px">MOTU main output at calibration (dB)<input id="loudnessMotu" type="number" min="-100" max="0" step="1" placeholder="not included" value="${l.reference_motu_db ?? ""}" style="margin-top:4px"></label>
    <div class="row" style="margin-top:8px"><button class="btn sm" id="loudnessUseCurrent" type="button">Use current levels</button><span class="sub2" id="loudnessMotuNote">${loudnessMotuNote(l)}</span></div>
    <label class="sub2" style="display:block;margin-top:10px">Strength<input data-loudness="strength" type="range" min="0" max="1" step="0.05" value="${l.strength}" style="margin-top:4px"></label>
    <label class="sub2" style="display:block;margin-top:10px">Maximum bass boost (dB)<input data-loudness="max_bass_boost_db" type="number" min="0" max="18" step="0.5" value="${l.max_bass_boost_db}" style="margin-top:4px"></label>
    <label class="sub2" style="display:block;margin-top:10px">Maximum treble boost (dB)<input data-loudness="max_treble_boost_db" type="number" min="0" max="12" step="0.5" value="${l.max_treble_boost_db}" style="margin-top:4px"></label>
    <div class="row" style="margin-top:12px"><span class="badge ${l.enabled?"ok":audioCapability.available?"":"warn"}">${l.enabled?"Custom DSP engine active":audioCapability.available?"Ready when enabled":"Install custom DSP engine first"}</span></div>`;
  qsa("[data-loudness]").forEach(el => el.addEventListener("input", e => { audioState.loudness[e.target.dataset.loudness]=Number(e.target.value); scheduleAudioSave(); }));
  qsa("[data-loudness-check]").forEach(el => el.addEventListener("change", e => { audioState.loudness[e.target.dataset.loudnessCheck]=e.target.checked; scheduleAudioSave(); }));
  // Empty means "leave the MOTU out", the behaviour before it was followed.
  qs("#loudnessMotu").addEventListener("change", e => {
    const raw = e.target.value.trim();
    audioState.loudness.reference_motu_db = raw === "" ? null : Number(raw);
    qs("#loudnessMotuNote").textContent = loudnessMotuNote(audioState.loudness);
    scheduleAudioSave();
  });
  qs("#loudnessUseCurrent").addEventListener("click", () => {
    const c = camilla();
    if (c.volume_db == null) { toast("The CamillaDSP volume is not known yet."); return; }
    audioState.loudness.reference_volume_db = Math.round(Number(c.volume_db) * 2) / 2;
    audioState.loudness.reference_motu_db = (motu && motu.known) ? Number(motu.volume_db) : null;
    if (!(motu && motu.known)) toast("MOTU level unknown: calibrating on the fader only.");
    renderAudioEditor(); scheduleAudioSave();
  });
  const stateEl=qs("#eqApplyState");
  stateEl.textContent = status.error ? `error · ${status.error}` : (status.converged ? `live · revision ${audioState.revision}` : `applying · revision ${audioState.revision}`);
  stateEl.style.color = status.error ? "var(--bad)" : (status.converged ? "var(--ok)" : "var(--warn)");
}

function loudnessMotuNote(l) {
  if (l.reference_motu_db == null) return "MOTU changes are not compensated.";
  if (!(motu && motu.known)) return "Follows the MOTU; its level is unknown right now.";
  const offset = Number(motu.volume_db) - Number(l.reference_motu_db);
  return offset === 0 ? "MOTU at its calibration level." : `MOTU ${offset > 0 ? "+" : ""}${offset.toFixed(0)} dB from calibration: compensation adjusted.`;
}

function renderSpeakerProfiles() {
  if (!speakerState) return;
  const selection=speakerState.selection||{}, catalog=speakerState.catalog||{}, status=speakerState.status||{};
  const cards=Object.values(catalog).map(p => {
    const selected=p.id===selection.selected, applied=p.id===status.applied;
    const state=selected?(p.available&&applied&&status.ok&&speakerState.ready?"active":"applying"):applied?"currently loaded":"";
    const detail=p.available?(state||p.description||""):(p.reason||"profile unavailable");
    return `<div class="speaker-cell"><button class="btn ${selected?"primary":""}" data-speaker="${esc(p.id)}" ${p.available&&!selected?"":"disabled"} title="${esc(p.reason||p.description||"")}" style="text-align:left;min-height:64px">
      <b>${esc(p.label||p.id)}</b><br><span class="sub2">${esc(detail)}</span></button></div>`;
  }).join("");
  const selected=catalog[selection.selected]||{};
  const error=status.ok===false?`<div class="sub2" style="color:var(--bad);margin-top:10px">${esc(status.error||"Transition failed — output stays muted")}</div>`:"";
  const profilePanel=qs("#speakerProfiles");
  if (profilePanel) profilePanel.innerHTML=`<div class="cap">Complete DSP profile</div><div class="sources" style="margin-top:10px">${cards}</div>
    <div class="sub2" style="margin-top:10px">Selected: <b>${esc(selected.label||selection.selected)}</b> · revision ${selection.revision||0}. Profiles are installed definitions and may contain FIR crossovers or custom filter chains. Selecting a target only opens the confirmation dialog. Swap passive speakers only after it shows active. User EQ and loudness are stored separately for every profile.${selected.bypass_user_eq?" This profile deliberately bypasses user EQ.":""}</div>${error}`;
  qsa("[data-speaker]").forEach(button => button.addEventListener("click", () => requestSpeakerChange(button.dataset.speaker)));
  renderSpeakerSummary();
}

function requestSpeakerChange(speakerId) {
  if (!speakerState || speakerId===speakerState.selection?.selected) return;
  const profile=speakerState.catalog?.[speakerId];
  if (!profile?.available) { toast(profile?.reason||"Speaker profile unavailable"); return; }
  pendingSpeakerId=speakerId;
  const current=speakerState.catalog?.[speakerState.selection?.selected]||{};
  qs("#speakerConfirmRoute").textContent=`${current.label||speakerState.selection.selected} → ${profile.label||speakerId}`;
  qs("#speakerConfirmText").value="";
  qs("#speakerConfirmApply").disabled=true;
  qs("#speakerConfirm").showModal();
  setTimeout(()=>qs("#speakerConfirmText").focus(),0);
}

async function confirmSpeakerChange() {
  if (qs("#speakerConfirmText").value.trim()!=="SWITCH") return;
  if (!pendingSpeakerId) return;
  if (audioSaving) { toast("Wait for the current EQ save to finish."); return; }
  if (audioState && !(await saveAudio())) {
    toast("Resolve the pending EQ save before changing speakers.");
    return;
  }
  const apply=qs("#speakerConfirmApply"); apply.disabled=true; apply.textContent="Muting and validating…";
  try {
    const result=await api("/api/speaker",{method:"POST",body:JSON.stringify({selected:pendingSpeakerId,revision:speakerState.selection.revision,confirm:"SWITCH"})});
    pendingSpeakerId=null;
    speakerState=result.speaker; qs("#speakerConfirm").close(); renderSpeakerProfiles(); audioLoaded=false; await loadAudio();
    [1000,2500,5000].forEach(delay => setTimeout(() => { if (!audioDirty && !audioSaving) loadAudio(); }, delay));
  } catch(e) { toast(e.message); await loadAudio(); }
  // Re-arm the button on failure; the dialog stays open for another try.
  finally { apply.textContent="Mute and switch profile"; apply.disabled=qs("#speakerConfirmText").value.trim()!=="SWITCH"; }
}

function setAudioAvailable(available, message="") {
  const notice=qs("#audioNotice"), noticeText=qs("#audioNoticeText");
  if (notice) notice.classList.toggle("show", !available);
  if (noticeText) noticeText.textContent=message;
  ["#eqAdd","#eqFlat","#eqSave"].forEach(selector => {
    const control=qs(selector); if (control) control.disabled=!available;
  });
}

async function loadAudio() {
  qs("#eqApplyState").textContent="loading…";
  try {
    const data=await api("/api/audio");
    audioState=data.state; audioBridge=data.volume_bridge||{}; audioCapability=data.iso226_capability||{}; speakerState=data.speaker||null;
    audioLoaded=true; audioDirty=false; setAudioAvailable(true); renderSpeakerProfiles(); renderAudioEditor(data.status||{});
    qs("#eqSave").disabled=true;
  } catch (e) {
    audioState=null; audioLoaded=false; audioDirty=false;
    const message=`Could not load audio state: ${e.message}`;
    setAudioAvailable(false, message);
    qs("#eqApplyState").textContent="unavailable"; qs("#eqApplyState").style.color="var(--bad)";
  }
}
function scheduleAudioSave() { audioDirty=true; audioEditGeneration++; clearTimeout(audioSaveTimer); qs("#eqApplyState").textContent="pending changes"; qs("#eqApplyState").style.color="var(--warn)"; qs("#eqSave").disabled=false; audioSaveTimer=setTimeout(saveAudio,900); }
async function saveAudio() {
  if (!audioState) return false;
  if (!audioDirty) return true;
  if (audioSaving) return false;
  const generation=audioEditGeneration;
  const snapshot=JSON.parse(JSON.stringify(audioState));
  let conflictReloaded=false;
  audioSaving=true; clearTimeout(audioSaveTimer); qs("#eqApplyState").textContent="saving…"; qs("#eqSave").disabled=true;
  try {
    const data=await api("/api/audio",{method:"POST",body:JSON.stringify({state:snapshot,speaker:speakerState?.selection?.selected})});
    if (generation === audioEditGeneration) { audioState=data.state; audioDirty=false; renderAudioEditor(data.status||{}); }
    else { audioState.revision=data.state.revision; }
    setTimeout(() => { if (generation === audioEditGeneration && !audioSaving) loadAudio(); },1200);
    return true;
  } catch(e) {
    if (e.message.includes("changed elsewhere")) { await loadAudio(); audioEditGeneration=generation; conflictReloaded=true; toast("Audio settings changed from another control; live values reloaded. Please repeat your edit."); }
    else { toast(e.message); qs("#eqApplyState").textContent=e.message; qs("#eqApplyState").style.color="var(--bad)"; }
    return false;
  }
  finally {
    audioSaving=false;
    if (!conflictReloaded && generation !== audioEditGeneration) { clearTimeout(audioSaveTimer); audioSaveTimer=setTimeout(saveAudio,0); }
    else if (audioDirty) qs("#eqSave").disabled=false;
  }
}

function renderSystem(data) {
  const s = data.services, c = data.camilla || {}, r = data.remote || {};
  const st = n => serviceText(s[n]);
  const cl = n => statusClass(s[n] && s[n].active);
  qs("#systemGrid").innerHTML = [
    tile("CamillaDSP", esc(c.error ? "error" : (c.state || st("camilladsp.service"))), c.error ? "bad" : cl("camilladsp.service"), esc(c.config_title || "")),
    tile("Source switcher", esc(st("cdsp-source-switcher.service")), cl("cdsp-source-switcher.service")),
    tile("Amp trigger", esc(st("cdsp-trigger.service")), cl("cdsp-trigger.service")),
    tile("HID remote", r.connected ? "connected" : "not connected", r.connected ? "ok" : "warn", esc(r.expected_name || "")),
    tile("Config", esc(c.config_title || "—"), "", esc((c.config_file || "").split("/").pop() || "")),
  ].join("");
}

function renderServices(services = {}) {
  const table = qs("#servicesTable");
  const entries = Object.values(services || {});
  if (!entries.length) {
    table.innerHTML = `<div class="card"><div class="val warn">Service status unavailable</div><div class="sub2">Waiting for the next status refresh.</div></div>`;
    return;
  }
  const groups = {};
  entries.forEach(s => (groups[s.group] = groups[s.group] || []).push(s));
  table.innerHTML = Object.entries(groups).map(([group, items]) => {
    const rows = items.map(s => {
      const disabled = s.load === "not-found";
      const acts = (s.controls || []).map(a =>
        `<button class="btn sm ${a === "stop" ? "danger" : "ghost"}" data-service="${esc(s.name)}" data-action="${a}" ${disabled ? "disabled" : ""}>${a}</button>`).join("");
      return `<div class="svc-row">
        <div class="svc-name"><div class="l">${esc(s.label)}</div><div class="u">${esc(s.name)}</div></div>
        <span class="badge ${statusClass(s.active)}">${esc(disabled ? "not found" : s.active)}${s.sub && s.sub !== "running" && !disabled ? " · " + esc(s.sub) : ""}</span>
        <div class="row">${acts}</div></div>`;
    }).join("");
    return `<div class="card svc-group"><div class="cap">${esc(group)}</div>${rows}</div>`;
  }).join("");
  qsa("[data-service]").forEach(b => b.addEventListener("click", serviceAction));
}

function renderLogOptions(services) {
  const sel = qs("#logUnit"); const cur = sel.value || "camilladsp.service";
  sel.innerHTML = Object.values(services).filter(s => s.load !== "not-found")
    .map(s => `<option value="${esc(s.name)}">${esc(s.label)}</option>`).join("");
  sel.value = services[cur] && services[cur].load !== "not-found" ? cur : "camilladsp.service";
}

/* ---------------- MOTU main volume ----------------
   The MOTU's own output level, after CamillaDSP.  The control starts only
   from a level the server read off the device (never a default), and each
   write names the level it expects to replace, so it cannot jump.  The
   MOTU serves one client at a time, the source switcher: the server hands
   it each request and reports the level it publishes.  Slider moves are
   debounced here, and only the latest value is sent. */
let motu = null, motuTarget = null, motuTimer = null, motuBusy = false, motuPoll = null;
const MOTU_DEBOUNCE_MS = 700;
// The MOTU main trim is whole dB only (a device limit), so every MOTU control
// steps by 1 dB and never offers a finer level it cannot hold.
const MOTU_STEP_DB = 1;
let motuTaper = null;
const motuDb = v => v == null ? "unknown" : (v <= -100 ? "−∞" : `${v.toFixed(0)}`);
function renderMotu() {
  const panel = qs("#motuPanel"), badge = qs("#motuBadge");
  if (!panel) return;
  const known = !!(motu && motu.known);
  const writable = known && motu.writable && motu.max_db != null;
  badge.textContent = !known ? "unknown" : (motu.confirmed ? "read" : "sent");
  badge.className = "badge " + (!known ? "bad" : (writable ? "ok" : "warn"));
  if (!known) {
    panel.innerHTML = `<div class="val sm bad">unknown</div>
      <div class="row" style="margin-top:10px"><button class="btn sm" id="motuRead">Read again</button></div>`;
    qs("#motuRead").addEventListener("click", loadMotu);
  } else if (!qs("#motuRange") || motuTarget == null) {
    // Rebuilt only while no drag is pending, so a reply never yanks the
    // slider out from under the operator's finger.
    const max = writable ? motu.max_db : motu.volume_db;
    const shown = Math.min(motu.volume_db, max);
    motuTaper = taper(motu.min_db, max, MOTU_STEP_DB);
    const dis = writable ? "" : "disabled";
    panel.innerHTML = `<div class="volume">
        <input id="motuRange" type="range" min="0" max="${TAPER_STEPS}" step="1" value="${motuTaper.toPos(shown)}" ${dis}>
        <div class="val sm" id="motuValue">${motuDb(shown)}<span class="unit"> dB</span></div>
      </div>
      <div class="row" style="margin-top:10px">
        <button class="btn sm" data-motu-nudge="-1" ${dis}>−1 dB</button>
        <input id="motuNum" class="num" type="number" min="${motu.min_db}" max="${max}" step="${MOTU_STEP_DB}" value="${shown.toFixed(0)}" ${dis}>
        <button class="btn sm" data-motu-nudge="1" ${dis}>+1 dB</button>
        <button class="btn sm" id="motuRead">Read again</button>
      </div>`;
    qs("#motuRange").addEventListener("input", e => motuSetTarget(motuTaper.toDb(e.target.value), "slider"));
    // change, not input: typing "-3" passes through "-", which is not a level.
    qs("#motuNum").addEventListener("change", e => motuSetTarget(Number(e.target.value), "number"));
    qsa("[data-motu-nudge]").forEach(b => b.addEventListener("click", () =>
      motuSetTarget((motuTarget ?? motu.volume_db) + MOTU_STEP_DB * Number(b.dataset.motuNudge), "nudge")));
    qs("#motuRead").addEventListener("click", loadMotu);
  }
  renderMotuCaption();
}
function renderMotuCaption() {
  const cap = qs("#motuCaption"); if (!cap) return;
  const known = !!(motu && motu.known);
  const notes = [];
  if (known) notes.push(`device at <b>${motuDb(motu.volume_db)} dB</b>${motu.confirmed ? "" : " (sent, not yet read back)"}`);
  if (known && motu.max_db != null) notes.push(`ceiling ${motu.max_db.toFixed(0)} dB (MOTU_MAIN_VOLUME_MAX_DB)`);
  if (known && motu.max_db != null && motu.volume_db > motu.max_db) notes.push(`<span class="warn">above the ceiling</span>`);
  if (motuTarget != null) {
    notes.push(`<span class="warn">${motuDb(motuTarget)} dB pending</span>`);
  }
  if (motu && motu.reason) notes.push(`<span class="bad">${esc(motu.reason)}</span>`);
  cap.innerHTML = notes.join(" · ");
}
async function loadMotu() {
  try {
    motu = (await api("/api/motu/volume")).motu;
  }
  catch (e) { motu = null; toast(e.message); }
  renderMotu();
}
/* The one way a MOTU level is chosen, from the slider, the number box or
   the -1/+1 buttons. Nudges step from the pending target when there is one,
   so three quick +1 taps from -6 dB become a single write of -3 dB. Each
   control is kept in step with the others, and the write goes through the
   same debounce as a drag. */
function motuSetTarget(db, source) {
  if (!motu || !motu.known || !motu.writable || !motuTaper || !Number.isFinite(db)) return;
  db = Math.min(motu.max_db, Math.max(motu.min_db, Math.round(db / MOTU_STEP_DB) * MOTU_STEP_DB));
  motuTarget = db;
  if (source !== "slider") { const r = qs("#motuRange"); if (r) r.value = motuTaper.toPos(db); }
  if (source !== "number") { const n = qs("#motuNum"); if (n) n.value = db.toFixed(0); }
  const label = qs("#motuValue"); if (label) label.innerHTML = `${motuDb(db)}<span class="unit"> dB</span>`;
  renderMotuCaption();
  clearTimeout(motuTimer);
  motuTimer = setTimeout(flushMotu, MOTU_DEBOUNCE_MS);
}
async function flushMotu() {
  if (motuBusy || motuTarget == null) return;
  if (!motu || !motu.known || !motu.writable) { motuTarget = null; renderMotu(); return; }
  if (motuTarget === motu.volume_db) { motuTarget = null; renderMotu(); return; }
  motuBusy = true;
  const target = motuTarget;
  try {
    const d = await api("/api/motu/volume", { method: "POST", body: JSON.stringify({ volume_db: target, expected_db: motu.volume_db }) });
    motu = d.motu;
    if (motuTarget === target) motuTarget = null;
    if (d.pending) {
      // The switcher is busy (a source change, say) and applies it when
      // it gets there; read what it publishes shortly.
      clearTimeout(motuPoll);
      motuPoll = setTimeout(loadMotu, 2000);
    }
  } catch (e) {
    // Refused: re-sync to what the device reports, drop the target.
    motu = e.data?.motu || null; motuTarget = null;
    toast(e.message);
  } finally {
    motuBusy = false;
    // A value dragged to while this request was in flight still goes out.
    if (motuTarget != null && motuTarget !== target) {
      clearTimeout(motuTimer);
      motuTimer = setTimeout(flushMotu, MOTU_DEBOUNCE_MS);
    }
    renderMotu();
  }
}

async function serviceAction(e) {
  const b = e.currentTarget; b.disabled = true;
  try { await api("/api/service", { method: "POST", body: JSON.stringify({ service: b.dataset.service, action: b.dataset.action }) });
    await new Promise(r => setTimeout(r, 700)); await load();
  } catch (err) { toast(err.message); } finally { b.disabled = false; }
}
async function runDiagnose() {
  const b = qs("#runDiagnose"); b.disabled = true;
  qs("#diagnoseSummary").textContent = "running…";
  try {
    const d = await api("/api/diagnose", { method: "POST", body: "{}" });
    const marks = { ok: ["✔", "ok"], warn: ["!", "warn"], fail: ["✘", "bad"], info: ["·", "faint"] };
    let group = null; const rows = [];
    for (const c of d.checks) {
      if (c.group !== group) { group = c.group; rows.push(`<div class="cap" style="margin-top:12px">${esc(group)}</div>`); }
      const [mark, cls] = marks[c.status] || ["?", "warn"];
      rows.push(`<div class="diag-row"><span class="${cls}">${mark}</span><b>${esc(c.name)}</b><span class="sub2">${esc(c.detail)}</span></div>`);
    }
    qs("#diagnoseReport").innerHTML = rows.join("");
    const n = s => d.checks.filter(c => c.status === s).length;
    qs("#diagnoseSummary").innerHTML = `<span class="ok">${n("ok")} ok</span> · <span class="warn">${n("warn")} warning(s)</span> · <span class="bad">${n("fail")} failure(s)</span>`;
  } catch (e) { qs("#diagnoseSummary").textContent = e.message; }
  finally { b.disabled = false; }
}
async function refreshLogs() {
  const unit = qs("#logUnit").value || "camilladsp.service";
  try { const d = await api(`/api/logs?unit=${encodeURIComponent(unit)}`); qs("#logBox").textContent = d.logs || "—"; }
  catch (e) { qs("#logBox").textContent = e.message; }
}

/* ---------------- per-source volume ---------------- */
const svDb = v => v == null ? "" : Number(v).toFixed(1);
function renderSourceVolume(data) {
  const sv = data.source_volume || {};
  const panel = qs("#sourceVolumePanel"), badge = qs("#svBadge");
  if (!panel) return;
  if (sv.error) {
    badge.textContent = "error"; badge.className = "badge bad";
    panel.innerHTML = `<div class="sub2 bad">${esc(sv.error)}</div>`;
    return;
  }
  badge.textContent = sv.enabled ? "on" : "off";
  badge.className = "badge " + (sv.enabled ? "ok" : "warn");
  // Never rebuild under a field being typed into.
  if (panel.contains(document.activeElement)) return;
  const available = (data.source || {}).available || {};
  const rows = Object.entries(sv.sources || {})
    .filter(([key]) => available[key]?.exists || sv.live === key)
    .map(([key, item]) => {
      const live = sv.live === key;
      const dis = live ? "disabled" : "";
      const remembered = item.cdsp_db != null || item.motu_db != null;
      return `<div class="sv-name">${esc(item.label)}</div>
        <input class="num" type="number" step="0.5" min="-80" max="0" placeholder="—" value="${svDb(item.cdsp_db)}" data-sv-source="${esc(key)}" data-sv-key="cdsp_db" ${dis} aria-label="${esc(item.label)} CamillaDSP start level">
        <input class="num" type="number" step="1" min="-100" max="0" placeholder="—" value="${item.motu_db == null ? "" : Number(item.motu_db).toFixed(0)}" data-sv-source="${esc(key)}" data-sv-key="motu_db" ${dis} aria-label="${esc(item.label)} MOTU start level">
        ${live ? `<span class="live">● live</span>` : `<button class="btn sm ghost" data-sv-forget="${esc(key)}" ${remembered ? "" : "disabled"}>Forget</button>`}`;
    });
  panel.innerHTML = rows.length
    ? `<div class="sv-grid"><div class="h">source</div><div class="h">Camilla dB</div><div class="h">MOTU dB</div><div></div>${rows.join("")}</div>`
    : `<div class="sub2">No sources available.</div>`;
  qsa("[data-sv-key]").forEach(i => i.addEventListener("change", e => {
    const v = e.target.value.trim();
    if (v === "") return;
    editSourceVolume({ source: e.target.dataset.svSource, [e.target.dataset.svKey]: Number(v) });
  }));
  qsa("[data-sv-forget]").forEach(b => b.addEventListener("click", () => editSourceVolume({ source: b.dataset.svForget, forget: true })));
  qs("#sourceVolumeCaption").innerHTML = sv.enabled
    ? `Each source starts at the level it last played at (speaker <b>${esc(sv.speaker)}</b>). Set a level for a source that is not playing to choose where it starts; ceilings still apply.`
    : `Off: SOURCE_VOLUME_MEMORY is disabled in the env file, so the volume carries over between sources.`;
}
async function editSourceVolume(payload) {
  try {
    const d = await api("/api/source-volume", { method: "POST", body: JSON.stringify(payload) });
    document.activeElement?.blur?.();
    renderSourceVolume({ source_volume: d.source_volume, source: lastStatus?.source });
  } catch (e) { toast(e.message); }
}


/* ---------------- polling ---------------- */
async function load() {
  const data = await api("/api/status");
  // Keep service controls available even if a later, unrelated panel fails
  // to render on an older browser or with partial device status.
  renderServices(data.services || {});
  renderLogOptions(data.services || {});
  renderHealth(data);
  renderSite(data.site);
  lastStatus = data;
  renderHome();
  renderSourceVolume(data);
  if (data.speaker) { speakerState = data.speaker; renderSpeakerProfiles(); }
  renderSpeakerSummary();
  renderSystem(data);
}

function applyLive(d) {
  live = d;
  if (d.motu && motuTarget == null && !motuBusy) {
    const changed = !motu || motu.known !== d.motu.known || motu.volume_db !== d.motu.volume_db || motu.confirmed !== d.motu.confirmed || motu.writable !== d.motu.writable;
    motu = d.motu;
    if (changed) renderMotu();
  }
  renderHome();
}
let liveInFlight = false;
async function pollLive() {
  if (document.hidden || liveInFlight) return;
  liveInFlight = true;
  try { applyLive(await api("/api/live")); }
  catch (e) { /* keep the last reading */ }
  finally { liveInFlight = false; }
}
const refresh = () => { if (!document.hidden) load().catch(() => {}); };

function activateTab(name) {
  if (name === "dashboard") name = "home";  // the old Dashboard tab now lives under Remote
  const btn = qsa("nav button").find(b => b.dataset.tab === name);
  if (!btn) return;
  qsa("nav button").forEach(x => x.classList.remove("active"));
  qsa("section").forEach(s => s.classList.remove("active"));
  btn.classList.add("active"); qs("#" + name).classList.add("active");
  // The hash names the section, so the browser scrolls it under the header; undo that.
  window.scrollTo(0, 0); requestAnimationFrame(() => window.scrollTo(0, 0));
  if (name === "logs") refreshLogs();
  if (name === "audio" && !audioLoaded) loadAudio();
}
// Only the hash drives tab activation; calling activateTab here too would
// duplicate the tab's initial fetch (two /api/logs or /api/audio requests).
qsa("nav button").forEach(b => b.addEventListener("click", () => { location.hash = b.dataset.tab; }));
window.addEventListener("hashchange", () => activateTab(location.hash.slice(1)));
qs("#refreshLogs").addEventListener("click", refreshLogs);
qs("#runDiagnose").addEventListener("click", runDiagnose);
qs("#logUnit").addEventListener("change", refreshLogs);
qs("#ampOff").addEventListener("click", ampsOff);
qsa("[data-vol-step]").forEach(b => holdRepeat(b, () => stepVolume(Number(b.dataset.volStep))));
qs("#muteBtn").addEventListener("click", () => setVolume({ muted: !camilla().muted }));
qs("#volRange").addEventListener("change", e => { setVolume({ volume_db: Number(e.target.value) }); e.target.blur(); });
// change, not input: typing "-30" passes through "-3" on its way.
qs("#volNum").addEventListener("change", e => { if (Number.isFinite(e.target.valueAsNumber)) setVolume({ volume_db: e.target.valueAsNumber }); });
qs("#eqAdd").addEventListener("click", () => {
  if (!audioState || audioState.bands.length >= 16) { toast("A maximum of 16 EQ bands is supported."); return; }
  audioState.bands.push({id:eqNewBandId(),enabled:true,type:"Peaking",freq:1000,gain:0,q:1});
  renderAudioEditor(); scheduleAudioSave();
});
qs("#eqFlat").addEventListener("click", () => {
  if (!audioState) return;
  audioState.bands.forEach(b => b.gain=0); audioState.preamp_db=0; renderAudioEditor(); scheduleAudioSave();
});
qs("#eqSave").addEventListener("click", saveAudio);
qs("#audioRetry").addEventListener("click", loadAudio);
qs("#speakerConfirmText").addEventListener("input", e => { qs("#speakerConfirmApply").disabled=e.target.value.trim()!=="SWITCH"; });
qs("#speakerConfirmText").addEventListener("keydown", e => { if (e.key==="Enter" && e.target.value.trim()==="SWITCH") { e.preventDefault(); confirmSpeakerChange(); } });
qs("#speakerConfirmApply").addEventListener("click", confirmSpeakerChange);
qs("#speakerConfirmCancel").addEventListener("click", () => { pendingSpeakerId=null; qs("#speakerConfirm").close(); });
qs("#speakerConfirm").addEventListener("cancel", () => { pendingSpeakerId=null; });

if (location.hash.slice(1)) { activateTab(location.hash.slice(1)); window.addEventListener("load", () => window.scrollTo(0, 0)); }
load().catch(e => toast(e.message));
pollLive();
// Once per page load, not with the status sweep: each device read briefly
// drops the source switcher's meters.  The live poll carries what the
// switcher publishes after that.
loadMotu();
setInterval(() => { if (motuTarget != null) renderMotuCaption(); }, 1000);
// Both polls skip a hidden page, so a backgrounded phone costs the Pi
// nothing; becoming visible again refreshes at once.
setInterval(pollLive, 1000);
setInterval(refresh, 10000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { pollLive(); refresh(); } });
