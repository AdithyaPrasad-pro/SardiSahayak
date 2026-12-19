// Shared helpers for every page: API calls, login token, voice recording, playback.
// CONFIG comes from js/config.js, which deploy.sh writes for you.

const API = (window.CONFIG && CONFIG.apiUrl || "").replace(/\/$/, "");

function sessionId(name = "sid") {
  let s = sessionStorage.getItem(name);
  if (!s) { s = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2)); sessionStorage.setItem(name, s); }
  return s;
}

function idToken() {
  try { return localStorage.getItem("sardi_id_token") || ""; } catch (e) { return ""; }
}

async function api(path, { method = "GET", body = null, auth = false } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (auth) headers["Authorization"] = idToken();
  const res = await fetch(API + path, { method, headers, body: body ? JSON.stringify(body) : null });
  let data = {};
  try { data = await res.json(); } catch (e) {}
  if (!res.ok) throw new Error(data.error || ("Request failed: " + res.status));
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// Get the user's location (web only - a phone call can't do this).
function getLocation() {
  return new Promise(resolve => {
    if (!navigator.geolocation) return resolve(null);
    navigator.geolocation.getCurrentPosition(
      p => resolve({ lat: p.coords.latitude, lon: p.coords.longitude }),
      err => { getLocation.lastError = err && err.code; resolve(null); },
      { timeout: 15000, maximumAge: 600000 });
  });
}

// Clear, browser-specific steps when the phone blocks the microphone or location (Chrome and Safari differ).
function permHelp(what) {
  const ua = navigator.userAgent, ios = /iPad|iPhone|iPod/.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  if (ios && /CriOS/.test(ua)) return `${what} is blocked for Chrome. Open the iPhone Settings app → Chrome → turn ${what} on, then reload this page. (Or open this link in Safari.)`;
  if (ios) return `${what} is blocked. Tap "aA" in the address bar → Website Settings → ${what} → Allow, then reload.`;
  if (/Android/.test(ua)) return `${what} is blocked. Tap the icon left of the web address → Permissions → ${what} → Allow, then reload. If it still fails: phone Settings → Apps → Chrome → Permissions → ${what} → Allow.`;
  return `${what} is blocked. Click the icon left of the web address → allow ${what}, then reload.`;
}

// ---------- Recorder: microphone -> 16 kHz 16-bit mono PCM (what Transcribe wants) ----------
class Recorder {
  async start() {
    this.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: false, autoGainControl: true } });
    this.ctx = audioCtx();  // shared context, already unlocked by the user's tap (phones need this)
    if (this.ctx.state !== "running") await this.ctx.resume();
    this.src = this.ctx.createMediaStreamSource(this.stream);
    this.proc = this.ctx.createScriptProcessor(4096, 1, 1);
    this.chunks = [];
    this.proc.onaudioprocess = e => this.chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
    this.src.connect(this.proc); this.proc.connect(this.ctx.destination);
    this.started = Date.now();
  }
  async stop() {
    this.proc.disconnect(); this.src.disconnect();
    this.stream.getTracks().forEach(t => t.stop());
    const rate = this.ctx.sampleRate;
    const len = this.chunks.reduce((a, c) => a + c.length, 0);
    const all = new Float32Array(len); let o = 0;
    for (const c of this.chunks) { all.set(c, o); o += c.length; }
    // downsample to 16 kHz
    let peak = 0; for (let i = 0; i < len; i++) { const v = Math.abs(all[i]); if (v > peak) peak = v; }
    const ratio = rate / 16000, outLen = Math.floor(len / ratio);
    const pcm = new Int16Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const s = Math.max(-1, Math.min(1, all[Math.floor(i * ratio)]));
      pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    const bytes = new Uint8Array(pcm.buffer); let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return { b64: btoa(bin), seconds: outLen / 16000, peak };
  }
}

// ---------- Playback ----------
let _audioCtx = null;
function audioCtx() { return _audioCtx || (_audioCtx = new (window.AudioContext || window.webkitAudioContext)()); }

// Play Polly MP3. phoneLine=true runs it through a 300-3400 Hz filter so it sounds like a phone call.
async function playMp3(b64, phoneLine = false) {
  const ctx = audioCtx();
  // If the phone still blocks sound, don't wait forever: give up after a moment so buttons never get stuck.
  await Promise.race([ctx.resume(), new Promise(r => setTimeout(r, 800))]);
  if (ctx.state !== "running") return false;
  const buf = Uint8Array.from(atob(b64), c => c.charCodeAt(0)).buffer;
  const audio = await ctx.decodeAudioData(buf);
  const src = ctx.createBufferSource(); src.buffer = audio;
  let node = src;
  if (phoneLine) {
    const hp = ctx.createBiquadFilter(); hp.type = "highpass"; hp.frequency.value = 300;
    const lp = ctx.createBiquadFilter(); lp.type = "lowpass"; lp.frequency.value = 3400;
    node.connect(hp); hp.connect(lp); node = lp;
  }
  node.connect(ctx.destination); src.start();
  return new Promise(r => { src.onended = r; setTimeout(r, (audio.duration + 1) * 1000); });
}

// For languages Polly can't speak yet (Tamil, Bengali, ...), use the device's own voice.
function speakWithBrowser(text, lang) {
  return new Promise(resolve => {
    if (!("speechSynthesis" in window)) return resolve(false);
    const u = new SpeechSynthesisUtterance(text); u.lang = lang || "hi-IN"; u.rate = 0.95;
    u.onend = () => resolve(true); u.onerror = () => resolve(false);
    setTimeout(() => resolve(false), 4000 + text.length * 90);  // some phones never fire "end"
    speechSynthesis.cancel(); speechSynthesis.speak(u);
  });
}

async function speakReply(data, phoneLine = false) {
  if (data.audio_b64 && (await playMp3(data.audio_b64, phoneLine)) !== false) return;
  if (data.reply) return speakWithBrowser(data.reply, data.lang);  // also the backup if MP3 sound is blocked
}

// Ring tone (two short beeps) made with WebAudio - no files needed.
async function ring(times = 2) {
  const ctx = audioCtx(); await ctx.resume();
  for (let r = 0; r < times; r++) {
    for (const f of [440, 480]) {
      const o = ctx.createOscillator(), g = ctx.createGain();
      o.frequency.value = f; g.gain.value = 0.05; o.connect(g); g.connect(ctx.destination);
      o.start(); o.stop(ctx.currentTime + 1.2);
    }
    await new Promise(r => setTimeout(r, 2200));
  }
}

// Phones only allow sound after a tap. On every tap we make sure audio is "unlocked",
// so replies that arrive a few seconds later can still be heard.
function unlockAudio() {
  try {
    const c = audioCtx(); if (c.state !== "running") c.resume();
    if (!unlockAudio.done) {
      const s = c.createBufferSource(); s.buffer = c.createBuffer(1, 1, 22050); s.connect(c.destination); s.start(0);
      if ("speechSynthesis" in window) { const u = new SpeechSynthesisUtterance(" "); u.volume = 0; speechSynthesis.speak(u); }
      unlockAudio.done = true;
    }
  } catch (e) {}
}
["touchend", "click", "keydown"].forEach(ev => document.addEventListener(ev, unlockAudio, true));

const LANG_LABEL = { "hi-IN": "हिंदी Hindi", "en-IN": "English", "ta-IN": "தமிழ் Tamil", "bn-IN": "বাংলা Bengali",
  "mr-IN": "मराठी Marathi", "te-IN": "తెలుగు Telugu", "gu-IN": "ગુજરાતી Gujarati", "pa-IN": "ਪੰਜਾਬੀ Punjabi",
  "kn-IN": "ಕನ್ನಡ Kannada", "ml-IN": "മലയാളം Malayalam", "ur-IN": "اردو Urdu" };

// Small tag under a reply showing which AWS AI helped (Amazon Translate / Amazon Comprehend).
function aiHtml(ai) {
  if (!ai) return "";
  const bits = [];
  if (ai.translated_from) bits.push(`🌐 Understood and answered in ${esc(ai.translated_from)} with Amazon Translate`);
  if (ai.feeling) bits.push("💛 Amazon Comprehend noticed you may be upset");
  return bits.length ? `<div class="aitag">${bits.join("<br>")}</div>` : "";
}

function placesHtml(places) {
  if (!places || !places.length) return "";
  return places.map(p => `<div class="place"><b>${esc(p.name)}</b>${esc(p.address || "")}
    <div class="note">${p.distance_km} km away${p.phone ? " · ☎ " + esc(p.phone) : ""} · ${esc(p.source || "")}
    · <a target="_blank" href="https://www.google.com/maps/dir/?api=1&destination=${p.lat},${p.lon}">Directions</a></div></div>`).join("");
}

function tripHtml(trip) {
  if (!trip || !trip.routes) return "";
  const rows = trip.routes.map(r => `<tr><td>${esc(r.via)}</td><td>${Math.floor(r.duration_min / 60)}h ${r.duration_min % 60}m</td>
    <td>${r.dense_fog_km_if_leaving_as_planned} km</td><td><span class="badge ${r.verdict}">${{ safe: "clear view", caution: "some haze", risky: "can't see" }[r.verdict] || r.verdict}</span></td>
    <td>${esc(r.best_departure)} (${r.dense_fog_km_at_best_departure} km fog)</td></tr>`).join("");
  return `<div class="place"><b>${esc(trip.from)} → ${esc(trip.to)}</b>
    <table class="t"><tr><th>Route</th><th>Time</th><th>Can't see 200 m</th><th></th><th>Best time to leave</th></tr>${rows}</table>
    <div class="note">${esc(trip.source)}</div></div>`;
}

// ---------- text size (A / A+ / A++), remembered on this device ----------
const SIZES = { "A": 18, "A+": 21, "A++": 24 };
function getSize() { try { return localStorage.getItem("sardi_size") || "A"; } catch (e) { return "A"; } }
function setSize(s) {
  document.documentElement.style.fontSize = (SIZES[s] || 18) + "px";
  try { localStorage.setItem("sardi_size", s); } catch (e) {}
  document.querySelectorAll(".sizer button").forEach(b => b.classList.toggle("on", b.dataset.s === s));
}
setSize(getSize());

// ---------- light / dark mode, remembered on this device (dark = the winter night look) ----------
function getTheme() { try { return localStorage.getItem("sardi_theme") || "dark"; } catch (e) { return "dark"; } }
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  const next = t === "light" ? "Switch to dark mode" : "Switch to light mode";
  document.querySelectorAll(".themebtn").forEach(b => { b.textContent = t === "light" ? "🌙" : "☀️"; b.title = next; b.setAttribute("aria-label", next); });
  const m = document.querySelector('meta[name="theme-color"]'); if (m) m.content = t === "light" ? "#eaf1f8" : "#0b1424";
}
function toggleTheme() {
  const t = getTheme() === "light" ? "dark" : "light";
  try { localStorage.setItem("sardi_theme", t); } catch (e) {}
  applyTheme(t);
  if (document.getElementById("map") && window.maplibregl) location.reload();  // map needs its matching day/night style
}
applyTheme(getTheme());

// The logo: a shelter roof that is also a speech bubble, with an ember inside (help by talking, warmth found).
const LOGO_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="Sardi Sahayak"><defs><linearGradient id="sky" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#2a5283"/><stop offset="1" stop-color="#0e1b30"/></linearGradient><radialGradient id="ember" cx="0.5" cy="0.72" r="0.6"><stop offset="0" stop-color="#ffd59e"/><stop offset="0.45" stop-color="#ff8a3d"/><stop offset="1" stop-color="#d2541a"/></radialGradient><radialGradient id="glow" cx="0.5" cy="0.62" r="0.5"><stop offset="0" stop-color="#ff8a3d" stop-opacity=".55"/><stop offset="1" stop-color="#ff8a3d" stop-opacity="0"/></radialGradient></defs><rect x="1" y="1" width="62" height="62" rx="18" fill="url(#sky)"/><rect x="1.5" y="1.5" width="61" height="61" rx="17.5" fill="none" stroke="#ffffff" stroke-opacity=".22"/><circle cx="32" cy="38" r="17" fill="url(#glow)"/><path d="M14 30.5 L32 16 L50 30.5 V44.5 Q50 47 47.5 47 H25 L17 53 L18.6 47 H16.5 Q14 47 14 44.5 Z" fill="none" stroke="#eef3f8" stroke-width="3.6" stroke-linejoin="round" stroke-linecap="round"/><path d="M32 25.5 C36.6 30.4 39 33.6 39 37.4 A7 7 0 0 1 25 37.4 C25 34.9 26.3 32.8 28.1 30.9 C28.4 33 29.4 34.2 30.6 34.6 C30.2 31.4 30.8 28.4 32 25.5 Z" fill="url(#ember)"/></svg>';
(function () { try { const l = document.createElement("link"); l.rel = "icon"; l.type = "image/svg+xml";
  l.href = "data:image/svg+xml," + encodeURIComponent(LOGO_SVG); document.head.appendChild(l); } catch (e) {} })();

function navHtml(active) {
  const links = [["index.html", "🏠", "Home"], ["call.html", "📞", "Call"], ["chat.html", "💬", "Chat"],
                 ["map.html", "🗺️", "Map & shelters"], ["family.html", "👨‍👩‍👧", "Family"]];
  const sz = getSize();
  setTimeout(() => { setSize(getSize()); applyTheme(getTheme()); }, 0);
  return `<div class="topin">
    <a class="brand" href="index.html"><span class="logo" aria-hidden="true">${LOGO_SVG}</span><div><b>Sardi Sahayak</b><small>सर्दी सहायक · winter helpline</small></div></a>
    <nav aria-label="Main">${links.map(([h, i, t]) => `<a href="${h}" class="${h === active ? "on" : ""}">${i} ${t}</a>`).join("")}</nav>
    <div class="tools">
      <button class="themebtn" onclick="toggleTheme()" aria-label="Switch theme">☀️</button>
      <div class="sizer" role="group" aria-label="Text size">${Object.keys(SIZES).map(s =>
        `<button data-s="${s}" class="${s === sz ? "on" : ""}" onclick="setSize('${s}')" title="Text size">${s}</button>`).join("")}</div>
      <a class="sos" href="tel:112" title="Emergency: call 112">🚨 112</a>
    </div></div>
    <nav class="tabbar" aria-label="Main (phone)">${links.map(([h, i, t]) =>
      `<a href="${h}" class="${h === active ? "on" : ""}"><span class="i">${i}</span>${h === "map.html" ? "Map" : t}</a>`).join("")}</nav>`;
}

// Phone browsers: colour the address bar to match the app.
(function () { try { const m = document.createElement("meta"); m.name = "theme-color"; m.content = getTheme() === "light" ? "#eaf1f8" : "#0b1424"; document.head.appendChild(m); } catch (e) {} })();

function footHtml() {
  return `<b>Emergency? Call 112.</b> Sardi Sahayak is not an emergency service. Weather, fog and air quality are forecasts
    (Open-Meteo), not live sensors. Place data: Amazon Location Service. Built on AWS.`;
}
