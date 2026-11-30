/*
 * ai-visualizer: give your AI agent a face.
 * Copyright (C) 2026 Jared Rhodenizer
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as published
 * by the Free Software Foundation, either version 3 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU Affero General Public License for more details.
 *
 * You should have received a copy of the GNU Affero General Public License
 * along with this program. If not, see <https://www.gnu.org/licenses/>.
 *
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */
/* ============================================================
   ai-visualizer core — the shared plumbing every face rides on.

   A face is one self-contained page in faces/<name>/index.html.
   It includes this script, calls AV.init(opts), then reads these
   fields every animation frame after calling AV.tick(dtMs):

     AV.state      "idle" | "listening" | "thinking" | "speaking"
     AV.level      0..1 raw voice loudness (speaking only)
     AV.env        0..1 smoothed speech envelope (attack/release eased,
                   adaptively normalized — use this for motion)
     AV.samples    Float32Array(64), 0..1 normalized waveform ring
     AV.alert      bool, optional attention signal
     AV.micLevel   0..1 your microphone (only if init({mic:true}))
     AV.name       display name from config ("JARVIS" by default)
     AV.label      the dotted chip label ("J.A.R.V.I.S.")
     AV.badge      optional handle from config ("" by default)

   The chat bar (live mode only): a hidable conversation panel on the
   right, fed by /feed, opening itself when the voice line is waiting on
   the person and typing back through /say. AV.init({chat:false}) opts
   a page out. See "chat bar" below.
   Modes:
     live   served by server.py — rides the real signal bus
     demo   ?demo=1, or the page opened as a plain file — a scripted
            voice-turn loop (idle, listening, thinking, speaking) with
            synthesized audio, so every face performs with no voice
            line installed
     shot   ?shot=<state>&t=ms — pins one state and runs the frame
            loop deterministically, then sets document.title to
            "ready" (screenshot/verification harness)

   The thinking sound: assets/thinking.wav plays while the state is
   "thinking", exactly like a voice line would play it. If the bus
   says the voice line is already playing its own (.voice_loading_pid),
   this player stays quiet — you never hear it twice. The speaker
   button (bottom left) toggles it; browsers may require one click on
   the page before audio is allowed.
   ============================================================ */
"use strict";

const AV = (() => {
  const Q = new URLSearchParams(location.search);
  const SHOT = Q.get("shot");
  const SHOT_T = parseInt(Q.get("t") || "4000", 10);
  const DEMO = Q.get("demo") === "1" || location.protocol === "file:" || !!SHOT;

  // where core.js lives -> where assets/ lives (works over http and file://)
  const ROOT = new URL(".", document.currentScript.src);

  const A = {
    state: "idle", level: 0, env: 0, alert: false, micLevel: 0,
    samples: new Float32Array(64),
    name: "JARVIS", label: "J.A.R.V.I.S.", badge: "",
    demo: DEMO, shot: SHOT, faces: [],
    _sndOn: true, _mic: false, _readyCbs: [], _ready: false,
  };

  function dotted(name) {
    const up = String(name).toUpperCase();
    if (/^[A-Z0-9]{2,10}$/.test(up)) return up.split("").join(".") + ".";
    return up;
  }

  /* -------------------------------- config -------------------------------- */
  function applyConfig(cfg) {
    if (cfg.name) { A.name = String(cfg.name); A.label = dotted(A.name); }
    A.badge = String(cfg.badge || "");
    if (cfg.thinking_sound === false) A._sndWant = false;
    A.faces = cfg.faces || [];
    A._ready = true;
    A._readyCbs.forEach(cb => cb(A));
    A._readyCbs = [];
  }

  A.ready = cb => { A._ready ? cb(A) : A._readyCbs.push(cb); };

  /* ------------------------------ bus polling ------------------------------ */
  let raw = { state: "idle", level: 0, samples: null, alert: false,
              loading: false };
  if (!DEMO) {
    setInterval(async () => {
      try {
        const r = await fetch("/state", { cache: "no-store" });
        raw = await r.json();
      } catch (e) { /* server gone: hold last state */ }
    }, 120);
  }

  /* ------------------------------ demo driver ------------------------------ */
  // A scripted voice turn: the face performs everything with no voice line.
  const SCRIPT = [["idle", 6000], ["listening", 3500], ["thinking", 4200],
                  ["speaking", 8500]];
  let demoT = 0, demoClock = 0;
  const PIN = SHOT || Q.get("state");   // ?state=speaking pins the demo
  function demoUpdate(dt) {
    demoClock += dt;
    let st = PIN || "idle";
    if (!PIN) {
      demoT = (demoT + dt) % SCRIPT.reduce((a, s) => a + s[1], 0);
      let t = demoT;
      for (const [name, len] of SCRIPT) {
        if (t < len) { st = name; break; }
        t -= len;
      }
    }
    const tt = demoClock / 1000;
    const speaking = st === "speaking";
    const cadence = speaking
      ? Math.max(0, Math.sin(tt * 2.1) * 0.6 + Math.sin(tt * 0.9) * 0.5)
      : 0;
    const samples = new Array(64);
    for (let i = 0; i < 64; i++) {
      // drifting per-sample color so the synthetic voice has a moving
      // spectrum, not a steady tone — spectrum-driven faces dance
      const m = 0.3 + 0.7 * Math.abs(Math.sin(i * 0.23 + tt * 1.7))
        * Math.abs(Math.sin(tt * 2.9 + i * 0.05));
      samples[i] = speaking
        ? (Math.sin(i * 0.55 + tt * 9) * 0.6 + Math.sin(i * 1.7 - tt * 13)
           * 0.4) * 9000 * (0.15 + 0.85 * cadence) * m
        : 0;
    }
    raw = { state: st, level: speaking ? Math.min(1, cadence) : 0,
            samples, alert: false, loading: false };
    if (st === "listening")
      A.micLevel = 0.25 + 0.55 * Math.abs(Math.sin(tt * 2.7))
        * Math.abs(Math.sin(tt * 0.61));
  }

  /* ----------------------- envelope + samples easing ----------------------- */
  let peak = 0.05, sPeak = 200;
  function tick(dt) {
    if (DEMO) demoUpdate(dt);
    A.state = raw.state || "idle";
    A.alert = !!raw.alert;
    // Empty unless the voice line was told to publish usage. A face that
    // wants to draw it reads AV.rateLimits; every other face ignores it.
    A.rateLimits = raw.rate_limits || {};
    A.level = raw.level || 0;

    // adaptive envelope: normalize against a decaying peak, then ease
    // (attack 50ms, release 350ms) — motion code rides AV.env
    const dts = dt / 1000;
    peak = Math.max(A.level, 0.05, peak - 0.5 * peak * dts);
    const target = Math.min(1, A.level / peak);
    const tau = target > A.env ? 50 : 350;
    A.env += (target - A.env) * Math.min(1, dt / tau);

    // waveform ring: rectify, normalize against its own decaying peak,
    // blend toward the newest frame so the ring flows instead of flickers
    const s = raw.samples;
    A.rawSamples = s && s.length ? s : null;   // signed, int16-scale floats
    if (s && s.length) {
      let mx = 0;
      for (let i = 0; i < s.length; i++) mx = Math.max(mx, Math.abs(s[i]));
      sPeak = Math.max(mx, 200, sPeak * 0.98);
      const n = s.length;
      for (let i = 0; i < 64; i++) {
        const v = Math.abs(s[Math.min(n - 1, Math.round(i * (n - 1) / 63))])
          / sPeak;
        A.samples[i] = A.samples[i] * 0.45 + Math.min(1, v) * 0.55;
      }
    } else {
      for (let i = 0; i < 64; i++) A.samples[i] *= Math.max(0, 1 - dts * 6);
    }
    if (A.state !== "speaking" && !DEMO)
      for (let i = 0; i < 64; i++) A.samples[i] *= Math.max(0, 1 - dts * 6);

    if (A._mic && A._micAnalyser) micRead();
    soundUpdate();
  }

  /* --------------------------------- mic ---------------------------------- */
  let micPeak = 0.02;
  function micRead() {
    const an = A._micAnalyser;
    const buf = A._micBuf;
    an.getFloatTimeDomainData(buf);
    let sum = 0;
    for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
    const rms = Math.sqrt(sum / buf.length);
    micPeak = Math.max(rms, 0.02, micPeak * 0.999);
    A.micLevel = Math.min(1, rms / micPeak);
  }
  async function micStart() {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const ctx = new AudioContext();
      const src = ctx.createMediaStreamSource(stream);
      const an = ctx.createAnalyser();
      an.fftSize = 512;
      src.connect(an);
      A._micAnalyser = an;
      A._micBuf = new Float32Array(an.fftSize);
      const kick = () => ctx.state === "suspended" && ctx.resume();
      addEventListener("click", kick); addEventListener("keydown", kick);
    } catch (e) { /* no mic permission: level stays 0, faces degrade */ }
  }

  /* ----------------------------- thinking sound ---------------------------- */
  let audio = null, sndBtn = null, playing = false;
  A._sndWant = true;
  function soundInit() {
    if (SHOT) return;
    try { A._sndOn = localStorage.getItem("av_sound") !== "0"; }
    catch (e) { A._sndOn = true; }
    audio = new Audio(new URL("assets/thinking.wav", ROOT).href);
    audio.volume = 0.35;
    sndBtn = document.createElement("div");
    // hidden until the mouse moves, so it never collides with a face's
    // chrome and never shows on camera or in an OBS source
    sndBtn.style.cssText =
      "position:fixed;left:64px;bottom:14px;z-index:50;cursor:pointer;" +
      "font:12px 'SF Mono',Menlo,Consolas,monospace;letter-spacing:.2em;" +
      "color:#5a6a72;opacity:0;transition:opacity .4s;user-select:none;" +
      "pointer-events:none";
    sndBtn.title = "thinking sound on/off";
    let hideT = null;
    addEventListener("mousemove", () => {
      sndBtn.style.opacity = ".65";
      sndBtn.style.pointerEvents = "auto";
      clearTimeout(hideT);
      hideT = setTimeout(() => {
        sndBtn.style.opacity = "0";
        sndBtn.style.pointerEvents = "none";
      }, 3000);
    });
    sndBtn.onclick = () => {
      A._sndOn = !A._sndOn;
      try { localStorage.setItem("av_sound", A._sndOn ? "1" : "0"); }
      catch (e) {}
      if (!A._sndOn) stopSound();
      paintBtn();
    };
    paintBtn();
    document.body.appendChild(sndBtn);
  }
  function paintBtn() {
    if (sndBtn) sndBtn.textContent = A._sndOn ? "SND ON" : "SND OFF";
  }
  function stopSound() {
    if (audio && playing) { audio.pause(); audio.currentTime = 0; }
    playing = false;
  }
  function soundUpdate() {
    if (!audio || !A._sndWant) return;
    const want = A._sndOn && A.state === "thinking" && !raw.loading;
    if (want && !playing) {
      playing = true;
      audio.currentTime = 0;
      audio.play().catch(() => { playing = false; });
    } else if (!want && playing) {
      stopSound();
    }
  }

  /* ------------------------------ shot harness ----------------------------- */
  // Runs the face's frame() deterministically (a synchronous burst of t ms).
  // A headless browser resizes the window and finishes loading images AFTER
  // the first burst, so the burst re-runs on resize and on two late timers
  // (the last one flags "ready"), then keeps painting at frame pace so the
  // late capture always sees a fresh composite.
  A.shotRun = (frame) => {
    const burst = () => { for (let t = 0; t < SHOT_T; t += 16.6) frame(16.6); };
    burst();
    addEventListener("resize", burst);
    setTimeout(burst, 450);
    setTimeout(burst, 900);
    setTimeout(() => { burst(); document.title = "ready"; }, 3000);
    // fat 100ms steps: assets that finish loading after the last burst
    // still reach their steady state within a few paints
    const loop = () => { frame(100); requestAnimationFrame(loop); };
    requestAnimationFrame(loop);
  };

  /* -------------------------------- chat bar ------------------------------- */
  // The conversation, docked on the right. Live mode only (never in demo or
  // shot, so screenshots and OBS captures stay clean). It opens by itself
  // when the voice line says the agent is waiting on you (/feed "ask"),
  // and hides itself CHAT_IDLE_MS after nothing is pending, unless pinned,
  // hovered, or you are typing. The COMMS tab, the T key, and the X toggle
  // it by hand. Every line is rendered with textContent: model output is
  // never parsed as HTML.
  const CHAT_IDLE_MS = 8000;
  const CHAT_POLL_MS = 500;
  const CHAT_LATE_MS = 8000;      // flag a typed line nobody picked up
  const CHAT_FORGET_MS = 300000;  // ...but still match it if it lands late
  const CHAT_FONT = "'SF Mono',Menlo,Consolas,monospace";
  const CHAT_CSS = `
#avchat{position:fixed;top:0;right:0;bottom:0;width:clamp(300px,30vw,460px);
  z-index:60;display:flex;flex-direction:column;background:rgba(2,10,6,.92);
  border-left:1px solid #1c2f26;backdrop-filter:blur(6px);
  font:13px/1.5 ${CHAT_FONT};color:#d8e6e0;transform:translateX(100%);
  transition:transform .35s ease;box-shadow:-12px 0 40px rgba(0,0,0,.5)}
#avchat.open{transform:none}
#avchat .hd{display:flex;align-items:center;gap:10px;padding:14px 16px;
  border-bottom:1px solid #12271c;letter-spacing:.3em;font-size:11px;color:#3ddc84}
#avchat .hd .sp{flex:1}
#avchat .hd button{background:none;border:1px solid #1d4a31;color:#3ddc84;
  font:10px ${CHAT_FONT};letter-spacing:.2em;padding:3px 8px;border-radius:3px;cursor:pointer;
  display:inline-flex;align-items:center;gap:6px}
#avchat .hd button svg{width:13px;height:13px;flex:none}
#avchat .hd button:hover{color:#e8f0f2;border-color:#3ddc84}
#avchat .hd button.on{color:#e7c368;border-color:#4a3d1e}
#avchat .log{flex:1;overflow-y:auto;padding:12px 16px;display:flex;flex-direction:column;gap:8px}
#avchat .m{max-width:92%;padding:7px 10px;border-radius:5px;white-space:pre-wrap;word-wrap:break-word}
#avchat .m.you{align-self:flex-end;background:#10261a;border:1px solid #1d4a31;color:#e8f0f2}
#avchat .m.agent{align-self:flex-start;background:#06150d;border:1px solid #12271c}
#avchat .m.ask{align-self:flex-start;background:#1f1a0a;border:1px solid #6b5823;color:#f3dc9a}
#avchat .m.perm,#avchat .m.sys{align-self:center;background:none;color:#5a6a72;
  font-size:11px;letter-spacing:.12em;padding:0}
#avchat .m.pending{opacity:.45}
#avchat .m.lost{opacity:.6;border-color:#6b2323}
#avchat .askbar{display:none;padding:10px 16px;border-top:1px solid #4a3d1e;
  background:#1a1508;color:#f3dc9a;font-size:12px}
#avchat .askbar.show{display:block}
#avchat .askbar .q{margin-bottom:8px}
#avchat .askbar button{margin-right:8px;background:#2a2210;border:1px solid #6b5823;
  color:#f3dc9a;font:11px ${CHAT_FONT};letter-spacing:.2em;padding:4px 12px;
  border-radius:3px;cursor:pointer}
#avchat .askbar button:hover{background:#3d3115}
#avchat .in{display:flex;gap:8px;padding:12px 16px;border-top:1px solid #12271c}
#avchat textarea{flex:1;resize:none;height:42px;background:#04100a;color:#e8f0f2;
  border:1px solid #1c2f26;border-radius:4px;padding:8px 10px;font:13px ${CHAT_FONT};outline:none}
#avchat textarea:focus{border-color:#3ddc84}
#avchat .in button{background:#0c2416;border:1px solid #1d4a31;color:#3ddc84;
  font:11px ${CHAT_FONT};letter-spacing:.2em;padding:0 14px;border-radius:4px;cursor:pointer}
#avchattab{position:fixed;right:0;top:50%;z-index:59;transform:translateY(-50%);
  writing-mode:vertical-rl;padding:14px 6px;background:rgba(4,16,10,.9);
  border:1px solid #1c2f26;border-right:none;border-radius:5px 0 0 5px;
  font:10px ${CHAT_FONT};letter-spacing:.35em;color:#5a6a72;cursor:pointer;
  opacity:0;pointer-events:none;transition:opacity .4s;user-select:none}
#avchattab.show{opacity:.8;pointer-events:auto}
#avchattab.unread{color:#e7c368;border-color:#4a3d1e}
#avchattab:hover{color:#e8f0f2}`;

  // Static markup only; no user data ever goes through innerHTML.
  const CHAT_ICON = {
    pin: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 3h6l-1 6 3 3v2H7v-2l3-3z"/></svg>`,
    hide: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6-6 6"/><path d="M20 4v16"/></svg>`,
  };
  const btnLabel = (icon, text) => icon + "<span>" + text + "</span>";

  function chatInit() {
    const st = document.createElement("style");
    st.textContent = CHAT_CSS;
    document.head.appendChild(st);
    const box = document.createElement("div");
    box.id = "avchat";
    box.innerHTML =
      `<div class="hd"><span>COMMS</span><span class="sp"></span>` +
      `<button class="pin" title="keep the chat bar open">${btnLabel(CHAT_ICON.pin, "PIN")}</button>` +
      `<button class="x" title="hide (T)">${btnLabel(CHAT_ICON.hide, "HIDE")}</button></div>` +
      `<div class="log"></div>` +
      `<div class="askbar"><div class="q"></div>` +
      `<span class="perm"><button data-say="yes">YES</button>` +
      `<button data-say="no">NO</button>` +
      `<button data-say="details">DETAILS</button></span></div>` +
      `<div class="in"><textarea></textarea>` +
      `<button class="send">SEND</button></div>`;
    document.body.appendChild(box);
    const tab = document.createElement("div");
    tab.id = "avchattab";
    tab.title = "open the chat bar (T)";
    document.body.appendChild(tab);

    const logEl = box.querySelector(".log");
    const askEl = box.querySelector(".askbar");
    const askQ = box.querySelector(".askbar .q");
    const askPerm = box.querySelector(".askbar .perm");
    const input = box.querySelector("textarea");
    const pinBtn = box.querySelector(".pin");
    input.placeholder = `Type to ${A.name}... (Enter sends)`;

    let session = "", since = 0, unread = 0, open = false, hover = false;
    let pinned = false, lastAskTs = null, ask = null, idleSince = null;
    let answeredTs = null;
    let tabHideT = null;
    const pendings = [];
    try { pinned = localStorage.getItem("av_chat_pin") === "1"; } catch (e) {}

    function paintTab() {
      tab.textContent = unread ? `COMMS  ${unread}` : "COMMS";
      tab.classList.toggle("unread", unread > 0);
      tab.classList.toggle("show", !open && (unread > 0 || tabHideT !== null));
    }
    function paintPin() {
      pinBtn.innerHTML = btnLabel(CHAT_ICON.pin, pinned ? "PINNED" : "PIN");
      pinBtn.classList.toggle("on", pinned);
    }
    function setOpen(v) {
      open = v;
      box.classList.toggle("open", v);
      if (v) { unread = 0; idleSince = null; scrollEnd(); }
      else if (box.contains(document.activeElement)) document.activeElement.blur();
      paintTab();
    }
    function scrollEnd() { logEl.scrollTop = logEl.scrollHeight; }
    function addLine(kind, text, extra) {
      const nearEnd = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 60;
      const d = document.createElement("div");
      d.className = "m " + kind + (extra ? " " + extra : "");
      d.textContent = text;
      logEl.appendChild(d);
      while (logEl.children.length > 300) logEl.removeChild(logEl.firstChild);
      if (nearEnd || kind === "you") scrollEnd();
      return d;
    }

    async function send(text) {
      text = text.replace(/\s+/g, " ").trim();
      if (!text) return;
      const el = addLine("you", text, "pending");
      const p = { text, el, t: Date.now() };
      pendings.push(p);
      try {
        const r = await fetch("/say", {
          method: "POST", cache: "no-store",
          headers: { "Content-Type": "application/json",
                     "X-Chat-Key": A._chatKey || "" },
          body: JSON.stringify({ text }) });
        if (!r.ok) throw new Error("HTTP " + r.status);
      } catch (e) {
        pendings.splice(pendings.indexOf(p), 1);
        el.classList.remove("pending"); el.classList.add("lost");
        addLine("sys", "Not sent (" + e.message + "). Is the face server running?");
      }
    }

    // typing must never reach a face's own keys (F, Space, C...)
    for (const ev of ["keydown", "keyup", "keypress"])
      box.addEventListener(ev, e => e.stopPropagation());
    input.addEventListener("keydown", e => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const t = input.value; input.value = ""; send(t);
      } else if (e.key === "Escape") {
        input.blur();
      }
    });
    box.querySelector(".send").onclick = () => {
      const t = input.value; input.value = ""; send(t); input.focus();
    };
    askEl.addEventListener("click", e => {
      const s = e.target && e.target.dataset && e.target.dataset.say;
      // one answer per ask: a double tap must never send "yes" twice
      if (!s || !ask || answeredTs === ask.ts) return;
      answeredTs = ask.ts;
      askPerm.style.display = "none";
      send(s);
    });
    box.querySelector(".x").onclick = () => setOpen(false);
    pinBtn.onclick = () => {
      pinned = !pinned;
      try { localStorage.setItem("av_chat_pin", pinned ? "1" : "0"); } catch (e) {}
      paintPin();
    };
    box.addEventListener("mouseenter", () => { hover = true; });
    box.addEventListener("mouseleave", () => { hover = false; });
    tab.onclick = () => setOpen(true);
    addEventListener("keydown", e => {
      if ((e.key === "t" || e.key === "T") && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();   // or the same keystroke types a "t" into the box
        setOpen(!open);
        if (open) input.focus();
      }
    });
    // the tab hides with the rest of the chrome until the mouse moves
    addEventListener("mousemove", () => {
      clearTimeout(tabHideT);
      tabHideT = setTimeout(() => { tabHideT = null; paintTab(); }, 3000);
      paintTab();
    });

    async function poll() {
      try {
        const r = await fetch(`/feed?session=${encodeURIComponent(session)}&since=${since}`,
                              { cache: "no-store" });
        const f = await r.json();
        if (f.session && f.session !== session) {
          // a new voice line: start the log over
          session = f.session; since = 0; logEl.textContent = "";
        }
        let fresh = 0;
        for (const it of f.items || []) {
          if (!(it.id > since)) continue;
          since = it.id;
          const i = it.kind === "you"
            ? pendings.findIndex(p => p.text === it.text) : -1;
          if (i >= 0) {
            // late is fine: a line flagged as not picked up gets un-flagged
            const p = pendings[i];
            p.el.classList.remove("pending", "lost");
            if (p.warn) p.warn.remove();
            pendings.splice(i, 1);
          } else {
            addLine(it.kind || "sys", it.text);
          }
          fresh++;
        }
        if (fresh) {
          idleSince = null;
          if (!open) { unread += fresh; paintTab(); }
        }
        ask = f.ask || null;
        if (ask && ask.ts !== lastAskTs) {
          lastAskTs = ask.ts;
          setOpen(true);
        }
        askEl.classList.toggle("show", !!ask);
        if (ask) {
          askQ.textContent = (ask.kind === "permission" ? "PERMISSION: " : "") + ask.text;
          askPerm.style.display =
            ask.kind === "permission" && answeredTs !== ask.ts ? "" : "none";
        }
      } catch (e) { /* server gone: try again next tick */ }
      const now = Date.now();
      for (let i = pendings.length - 1; i >= 0; i--) {
        const p = pendings[i];
        if (!p.warn && now - p.t > CHAT_LATE_MS) {
          p.el.classList.remove("pending");
          p.el.classList.add("lost");
          p.warn = addLine("sys", "Not picked up yet. Is backtalk running?");
        } else if (now - p.t > CHAT_FORGET_MS) {
          pendings.splice(i, 1);
        }
      }
      const busy = pinned || ask || hover || input.value ||
        document.activeElement === input;
      if (open && !busy) {
        if (idleSince === null) idleSince = now;
        else if (now - idleSince > CHAT_IDLE_MS) setOpen(false);
      } else {
        idleSince = null;
      }
      setTimeout(poll, CHAT_POLL_MS);
    }

    paintPin();
    paintTab();
    if (pinned) setOpen(true);
    poll();
  }

  /* ---------------------------------- init --------------------------------- */
  A.init = (opts = {}) => {
    A._mic = !!opts.mic;
    if (A._mic && !DEMO) micStart();
    if (opts.sound !== false) soundInit(); else A._sndWant = false;
    if (DEMO) {
      applyConfig({ name: Q.get("name") || "JARVIS" });
    } else {
      fetch("/config", { cache: "no-store" })
        .then(r => r.json()).then(cfg => {
          applyConfig(cfg);
          A._chatKey = cfg.chat_key || "";
          if (cfg.chat && opts.chat !== false) chatInit();
        })
        .catch(() => applyConfig({}));
    }
    return A;
  };

  A.tick = tick;

  /* ----------------------------- render helpers ---------------------------- */
  const U = {};
  U.dim = (c, f) => {
    f = Math.max(0, Math.min(1, f));
    return `rgb(${c[0] * f | 0},${c[1] * f | 0},${c[2] * f | 0})`;
  };
  U.rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;

  // How long until a usage window resets, in the shortest honest unit.
  U.relTime = (ep) => {
    const d = ep - Date.now() / 1000;
    if (!(d > 0)) return "";
    if (d < 3600) return Math.round(d / 60) + "m";
    if (d < 86400) return Math.round(d / 3600) + "h";
    return Math.round(d / 86400) + "d";
  };

  // The plan-usage windows, formatted ONCE for every face that draws them.
  // Lives here rather than in each face because four copies of one format
  // drift apart silently, and the first symptom is two faces disagreeing
  // about the same number.
  //
  // Returns [] when the voice line publishes no usage, so a face can call
  // it unconditionally and simply draw nothing when there is nothing to say.
  // A window that is KNOWN but has no percentage yet still returns a row:
  // hiding it entirely was the original bug, and a row that says "no number
  // yet" is information where a missing row is just confusing.
  U.usageRows = () => {
    const rl = A.rateLimits || {};
    const out = [];
    for (const [label, w] of [["5H", rl.five_hour], ["7D", rl.seven_day]]) {
      if (!w) continue;
      const known = w.utilization != null;
      const pct = known ? Math.round(w.utilization * 100) : null;
      const rel = w.resets_at ? U.relTime(w.resets_at) : "";
      out.push({
        label, pct, known,
        hot: known && pct >= 80,
        text: (known ? pct + "%" : "\u2014") + (rel ? "  " + rel : "")
      });
    }
    return out;
  };
  U.mix = (c1, c2, t) => [c1[0] + (c2[0] - c1[0]) * t | 0,
                          c1[1] + (c2[1] - c1[1]) * t | 0,
                          c1[2] + (c2[2] - c1[2]) * t | 0];
  // soft additive glow sprite (canvas), cached by the caller
  U.makeGlow = (rgb, size) => {
    const c = document.createElement("canvas");
    c.width = c.height = size;
    const g = c.getContext("2d");
    const grd = g.createRadialGradient(size / 2, size / 2, 0,
                                       size / 2, size / 2, size / 2);
    grd.addColorStop(0, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},1)`);
    grd.addColorStop(.25, `rgba(${rgb[0]},${rgb[1]},${rgb[2]},.55)`);
    grd.addColorStop(1, "rgba(0,0,0,0)");
    g.fillStyle = grd;
    g.fillRect(0, 0, size, size);
    return c;
  };
  // the one-field bloom rule: draw everything luminous into one field
  // canvas, bloom the WHOLE field (two downscale taps), composite
  // additively — bloom applied per-element reads as pencil lines
  U.bloomBlit = (dst, field, w, h) => {
    if (!field._b4 || field._b4.width !== w >> 2) {
      field._b4 = document.createElement("canvas");
      field._b4.width = Math.max(1, w >> 2);
      field._b4.height = Math.max(1, h >> 2);
      field._b8 = document.createElement("canvas");
      field._b8.width = Math.max(1, w >> 3);
      field._b8.height = Math.max(1, h >> 3);
    }
    const g4 = field._b4.getContext("2d"), g8 = field._b8.getContext("2d");
    g4.clearRect(0, 0, field._b4.width, field._b4.height);
    g4.drawImage(field, 0, 0, field._b4.width, field._b4.height);
    g8.clearRect(0, 0, field._b8.width, field._b8.height);
    g8.drawImage(field, 0, 0, field._b8.width, field._b8.height);
    const prev = dst.globalCompositeOperation;
    dst.globalCompositeOperation = "lighter";
    dst.drawImage(field, 0, 0);
    dst.drawImage(field._b4, 0, 0, w, h);
    dst.drawImage(field._b8, 0, 0, w, h);
    dst.globalCompositeOperation = prev;
  };
  // text that resolves out of glyph noise, left to right
  U.Descrambler = class {
    constructor(text, perChar = 50, hold = null) {
      this.text = text; this.per = perChar; this.hold = hold;
      this.t = 0; this.done = false;
      this.chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789#$%&";
    }
    render(dt) {
      this.t += dt;
      const n = this.t / this.per | 0;
      let out = "";
      for (let i = 0; i < this.text.length; i++) {
        const ch = this.text[i];
        out += (i < n || ch === " ") ? ch
          : this.chars[Math.random() * this.chars.length | 0];
      }
      if (this.hold != null && this.t > this.per * this.text.length + this.hold)
        this.done = true;
      return out;
    }
  };
  A.util = U;

  return A;
})();
