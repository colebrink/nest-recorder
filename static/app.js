// Backyard camera app: Live, Timeline, Clips, Faces. Vanilla JS; talks to server.py.
const $ = (s, el = document) => el.querySelector(s);
let ROLE = null;   // "owner" (me) or "viewer" (guest); set at boot from api/auth/me
const api = (p, opt = {}) => fetch(p, opt).then(r => { if (r.status === 401) showLogin(); if (!r.ok) throw new Error(r.status); return r.json(); });
const post = (p, body) => api(p, { method: "POST", headers: { "Content-Type": "application/json", "X-App": "1" }, body: JSON.stringify(body || {}) });
// times from the server are wall-clock epochs (see server.W): always format them as UTC
const UTC = { timeZone: "UTC", hourCycle: "h12" };   // h12: some phones showed "0:33" for 12:33 AM
const fmtTime = t => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", ...UTC });
const fmtClock = t => new Date(t * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit", ...UTC });
let serverNow = null;    // wall-clock "now" from the server (the phone's own clock can disagree by an hour)
const fmtDay = d => {
  const day = new Date(d + "T12:00:00"), today = new Date();
  const diff = Math.round((new Date(today.toDateString()) - new Date(day.toDateString())) / 864e5);
  return diff === 0 ? "Today" : diff === 1 ? "Yesterday" : day.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
};
const ago = t => {
  const s = (serverNow || Date.now() / 1000) - t;
  return s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} d ago`;
};
const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(toast.h);
  toast.h = setTimeout(() => t.classList.remove("on"), 2200);
}

// ---------- tabs ----------
let tab = "live";
function show(name) {
  if (ROLE !== "owner" && name === "faces") name = "live";
  tab = name;
  document.querySelectorAll(".view").forEach(v => (v.hidden = v.id !== "view-" + name));
  document.querySelectorAll(".tabbar button, .seg-ctl button").forEach(b => b.classList.toggle("on", b.dataset.tab === name));
  $("#navTitle").textContent = $("#view-" + name).dataset.title;
  history.replaceState(null, "", "#" + name);
  scrollTo({ top: 0 });
  liveStream(name === "live" && !document.hidden);
  ({ live: loadStatus, timeline: loadDays, clips: loadClips, faces: loadFaces })[name]();
}
$("#tabbar").addEventListener("click", e => { const b = e.target.closest("button"); if (b) show(b.dataset.tab); });
// Inside Mission Control (an iframe) the host already has a bottom tab bar: use a top segmented control instead
if (window.self !== window.top) {
  document.body.classList.add("embedded");
  $("#segbar").hidden = false;
  $("#segbar").addEventListener("click", e => { const b = e.target.closest("button"); if (b) show(b.dataset.tab); });
}
addEventListener("scroll", () => $("#nav").classList.toggle("solid", scrollY > 30), { passive: true });

// ---------- live ----------
// Real video: fragmented MP4 (1080p, the camera's full 15 fps, ~1 s behind) through Media Source.
// Falls back to the JPEG stream where Media Source isn't available.
const LIVE_MIME = 'video/mp4; codecs="avc1.640028"';
const canMSE = window.MediaSource && MediaSource.isTypeSupported(LIVE_MIME);
let live = null;   // { abort, url }

function liveStream(on) {
  if (on === !!live) return;
  if (!on) {
    live.stop();
    live = null;
    return;
  }
  live = canMSE ? startMSE() : startMJPEG();
}

function startMJPEG() {
  const img = $("#liveImg");
  $("#liveVid").hidden = true;
  img.hidden = false;
  img.src = `api/live.mjpg?w=${Math.min(1920, Math.round(innerWidth * devicePixelRatio))}`;
  img.onerror = () => setTimeout(() => { if (live) { live.stop(); live = startMJPEG(); } }, 3000);
  return { stop: () => img.removeAttribute("src") };      // closes the stream: no CPU when nobody watches
}

function startMSE() {
  const vid = $("#liveVid"), ctl = new AbortController();
  let stopped = false, retry;
  const ms = new MediaSource();
  vid.hidden = false;
  $("#liveImg").hidden = true;
  vid.src = URL.createObjectURL(ms);
  ms.addEventListener("sourceopen", async () => {
    const sb = ms.addSourceBuffer(LIVE_MIME);
    sb.mode = "sequence";
    const queue = [];
    const pump = () => {
      if (sb.updating || !queue.length) return;
      try {
        const b = sb.buffered;
        if (b.length && b.start(0) < vid.currentTime - 15) { sb.remove(0, vid.currentTime - 8); return; }   // keep memory flat
        sb.appendBuffer(queue.shift());
      } catch (e) { restart(); }
    };
    sb.addEventListener("updateend", () => {
      const b = sb.buffered;
      if (b.length && b.end(b.length - 1) - vid.currentTime > 2.5) vid.currentTime = b.end(b.length - 1) - 0.4;   // stay live
      pump();
    });
    try {
      const r = await fetch("api/live.mp4", { signal: ctl.signal, cache: "no-store" });
      if (!r.ok) throw new Error(r.status);
      const rd = r.body.getReader();
      for (;;) {
        const { value, done } = await rd.read();
        if (done) break;
        queue.push(value);
        pump();
        if (vid.paused) vid.play().catch(() => {});
      }
    } catch (e) { if (stopped) return; }
    restart();
  }, { once: true });
  function restart() {
    if (stopped) return;
    clearTimeout(retry);
    retry = setTimeout(() => { if (live && !stopped) { live.stop(); live = startMSE(); } }, 1500);
  }
  return { stop: () => { stopped = true; clearTimeout(retry); ctl.abort(); vid.removeAttribute("src"); vid.load(); } };
}
document.addEventListener("visibilitychange", () => liveStream(tab === "live" && !document.hidden));
$("#liveFs").addEventListener("click", () => {
  const c = $("#liveCard");
  document.fullscreenElement ? document.exitFullscreen() : c.requestFullscreen?.().then(() => screen.orientation?.lock?.("landscape").catch(() => {}));
});
setInterval(() => ($("#liveClock").textContent = new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" })), 1000);

async function loadStatus() {
  try {
    const s = await api("api/status");
    $("#livePill").classList.toggle("off", !s.recording);
    $("#stRec").innerHTML = s.recording ? `<span class="ok">● On</span> · ${s.size[1]}p` : "Reconnecting…";
    $("#stPeople").textContent = s.people_today;
    $("#stFaces").textContent = s.faces;
    $("#stDisk").textContent = `${s.used_gb} GB · ${s.free_gb} GB free`;
    $("#stKeep").textContent = s.keep_days;
    $("#pushLabel").textContent = s.push && Notification.permission === "granted" ? "Test notifications" : "Turn on notifications";
  } catch { $("#stRec").textContent = "Can't reach the PC"; }
}
setInterval(() => tab === "live" && !document.hidden && loadStatus(), 10000);

$("#btnSnap").addEventListener("click", async () => {
  const r = await fetch("api/snapshot.jpg");
  if (!r.ok) return toast("No frame yet");
  const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(await r.blob()), download: `backyard-${Date.now()}.jpg` });
  a.click();
  toast("Snapshot saved");
});

// ---------- notifications ----------
$("#btnPush").addEventListener("click", async () => {
  // always (re)register THIS app and test that exact registration, so a stale one can't hide a problem
  try {
    if (!("Notification" in window) || !navigator.serviceWorker) return toast("This browser can't do notifications");
    if ((await Notification.requestPermission()) !== "granted") return toast("Notifications are blocked: allow them in Android settings");
    const reg = await navigator.serviceWorker.ready;
    let sub = await reg.pushManager.getSubscription();
    if (!sub) {
      const { key } = await api("api/push/key");
      const raw = Uint8Array.from(atob(key.replace(/-/g, "+").replace(/_/g, "/")), c => c.charCodeAt(0));
      sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: raw });
    }
    const r = await post("api/push/subscribe", { sub: sub.toJSON(), test: true });
    toast(r.ok ? "Sent: it should pop up in a few seconds" : `Google refused (${r.status}): ${r.error}`);
    loadStatus();
  } catch (e) { toast("Couldn't: " + e.message); }
});

// ---------- timeline: one continuous day you scrub through ----------
// The day is a horizontal strip (PX_PER_MIN wide per minute) under a fixed centre playhead.
// Scrolling the strip seeks; playback scrolls the strip. Two <video>s swap so the next
// 5-minute file is already loaded when the current one ends: no gap between clips.
const PX_PER_MIN = 6;
let curDay = null, daySegs = [], dayEvents = [], daySeen = [], dayStart = 0;
let active = null, standby = null, curSeg = -1, speed = 1, following = true, seekTimer = null, programmatic = false;

async function loadDays() {
  const days = await api("api/days");
  if (!curDay || !days.some(d => d.day === curDay)) curDay = days[0]?.day;
  $("#dayChips").innerHTML = days.map(d => `<button class="chip${d.day === curDay ? " on" : ""}" data-d="${d.day}">${fmtDay(d.day)}</button>`).join("");
  if (curDay) loadDay(curDay);
}
$("#dayChips").addEventListener("click", e => {
  const b = e.target.closest(".chip");
  if (!b) return;
  curDay = b.dataset.d;
  document.querySelectorAll(".chip").forEach(c => c.classList.toggle("on", c === b));
  loadDay(curDay);
});

const xOf = t => ((t - dayStart) / 60) * PX_PER_MIN;
const tOf = x => dayStart + (x / PX_PER_MIN) * 60;
const segAt = t => daySegs.findIndex(s => t >= s.start && t < s.end + 1);

async function loadDay(d) {
  const r = await api("api/day?d=" + d);
  daySegs = r.segments; dayEvents = r.events; daySeen = r.sightings;
  dayStart = Date.parse(d + "T00:00:00Z") / 1000;
  serverNow = r.now;
  const pad = $("#scrub").clientWidth / 2;
  let html = `<div style="position:absolute;left:0;width:${pad * 2 + 24 * 60 * PX_PER_MIN}px;height:1px"></div>`;
  for (let h = 0; h <= 24; h++) {
    const x = pad + h * 60 * PX_PER_MIN;
    html += `<div class="scrub-tick" style="left:${x}px"></div>` + (h < 24 ? `<div class="scrub-hour" style="left:${x}px">${new Date(Date.UTC(2000, 0, 1, h)).toLocaleTimeString([], { hour: "numeric", ...UTC })}</div>` : "");
  }
  html += daySegs.map(s => `<div class="scrub-seg" style="left:${pad + xOf(s.start)}px;width:${Math.max(2, xOf(s.end) - xOf(s.start) - 1)}px;background-image:url('api/thumb?f=${s.file}')"></div>`).join("");
  html += dayEvents.filter(e => e.kind === "person").map(e => `<div class="scrub-ev" style="left:${pad + xOf(e.t)}px" title="Person ${fmtTime(e.t)}"></div>`).join("");
  html += daySeen.map(e => `<div class="scrub-ev face" style="left:${pad + xOf(e.t)}px" title="Face ${fmtTime(e.t)}"></div>`).join("");
  html += dayEvents.filter(e => e.kind === "motion").map(e => `<div class="scrub-ev motion" style="left:${pad + xOf(e.t)}px" title="Motion ${fmtTime(e.t)}"></div>`).join("");
  $("#scrubTrack").innerHTML = html;
  $("#scrubTrack").style.width = pad * 2 + 24 * 60 * PX_PER_MIN + "px";
  renderMoments();
  // start at the newest footage (today) or the last clip of that day
  // open on the newest finished clip (the one still recording can't be scrubbed into yet)
  const last = daySegs.filter(s => !s.open).at(-1) || daySegs.at(-1);
  if (last) seekTo(last.end - 10, false);
  else $("#tlTime").textContent = "Nothing recorded";
}

async function renderMoments() {
  // AI best shots for the day (falls back to the person event's clip thumbnail while one is being made)
  const best = (await api("api/best").catch(() => [])).filter(b => b.t >= dayStart && b.t < dayStart + 86400);
  const people = dayEvents.filter(e => (e.kind === "person" || e.kind === "motion") && !best.some(b => Math.abs(b.t - e.t) < 30));
  const items = [...best.map(b => ({ t: b.t, img: "media/best/" + b.img })),
    ...people.map(e => { const i = segAt(e.t); return i < 0 ? null : { t: e.t, img: "api/thumb?f=" + daySegs[i].file }; }).filter(Boolean)]
    .sort((x, y) => y.t - x.t);
  $("#momentsH").hidden = !items.length;
  $("#moments").innerHTML = items.map(m => `<button class="thumb moment" data-t="${m.t}"><img loading="lazy" src="${m.img}" alt=""><span class="t">${fmtTime(m.t)}</span><span class="badges"><span class="badge">Person</span></span></button>`).join("");
}
$("#moments").addEventListener("click", e => { const b = e.target.closest("[data-t]"); if (b) { seekTo(+b.dataset.t - 5, true); scrollTo({ top: 0, behavior: "smooth" }); } });

// ----- playback -----
function vids() { if (!active) { active = $("#tlA"); standby = $("#tlB"); } }
function loadInto(v, i) { if (v.dataset.i !== String(i)) { v.dataset.i = i; v.src = "media/live/" + daySegs[i].file; } }
function seekTo(t, play) {
  vids();
  let i = segAt(t);
  if (i < 0) i = daySegs.findIndex(s => s.start > t);           // in a gap: jump to the next clip
  if (i < 0) return;
  const s = daySegs[i], off = Math.max(0, t - s.start);
  curSeg = i;
  loadInto(active, i);
  const go = () => { try { active.currentTime = off; } catch {} active.playbackRate = speed; if (play) active.play().catch(() => {}); };
  active.readyState >= 1 ? go() : active.addEventListener("loadedmetadata", go, { once: true });
  if (i + 1 < daySegs.length) loadInto(standby, i + 1);         // preload the next file
  following = true;
  scrollToTime(t);
}
function swapToNext() {
  if (curSeg + 1 >= daySegs.length) return;
  curSeg++;
  [active, standby] = [standby, active];
  loadInto(active, curSeg);
  active.currentTime = 0;
  active.playbackRate = speed;
  active.classList.remove("standby");
  standby.classList.add("standby");
  active.play().catch(() => {});
  standby.pause();
  if (curSeg + 1 < daySegs.length) loadInto(standby, curSeg + 1);
}
["#tlA", "#tlB"].forEach(id => {
  const v = $(id);
  v.addEventListener("ended", () => v === active && swapToNext());
  v.addEventListener("timeupdate", () => {
    if (v !== active || curSeg < 0) return;
    const t = daySegs[curSeg].start + v.currentTime;
    $("#tlTime").textContent = fmtClock(t);
    if (following && !v.paused) scrollToTime(t);
  });
  v.addEventListener("play", () => $("#tlPlayIcon").setAttribute("d", "M7 5h4v14H7zM13 5h4v14h-4z"));
  v.addEventListener("pause", () => v === active && $("#tlPlayIcon").setAttribute("d", "M8 5v14l11-7z"));
});
$("#tlPlay").onclick = () => { vids(); active.paused ? active.play().catch(() => {}) : active.pause(); };
$("#tlSpeed").addEventListener("click", e => {
  const b = e.target.closest("[data-s]");
  if (!b) return;
  speed = +b.dataset.s;
  document.querySelectorAll("#tlSpeed button").forEach(x => x.classList.toggle("on", x === b));
  vids(); active.playbackRate = speed;
});
$("#tlSave").onclick = async () => { if (curSeg >= 0) { await post("api/save", { file: daySegs[curSeg].file }); toast("Saved to Clips"); } };

// ----- scrubbing -----
function scrollToTime(t) {
  programmatic = true;
  $("#scrub").scrollLeft = xOf(t);
  requestAnimationFrame(() => (programmatic = false));
}
// scrub preview: a 6x5 sheet of stills per recording (one per 10 s, see sprites.py) shown instantly
// while dragging; the real video takes over once it has seeked
const SPRITE = { cols: 6, rows: 5, every: 10 };
const spriteCache = new Set();
function preview(t) {
  const i = segAt(t), el = $("#tlPreview");
  if (i < 0 || daySegs[i].open) { el.hidden = true; return; }
  const s = daySegs[i], url = `api/sprite?f=${s.file}`;
  const k = Math.min(SPRITE.cols * SPRITE.rows - 1, Math.max(0, Math.floor((t - s.start) / SPRITE.every)));
  el.style.backgroundImage = `url('${url}')`;
  el.style.backgroundPosition = `${(k % SPRITE.cols) / (SPRITE.cols - 1) * 100}% ${Math.floor(k / SPRITE.cols) / (SPRITE.rows - 1) * 100}%`;
  el.hidden = false;
  for (const j of [i - 1, i + 1, i - 2, i + 2]) {                  // warm the neighbours so the next drag is instant too
    const n = daySegs[j];
    if (n && !n.open && !spriteCache.has(n.file)) { spriteCache.add(n.file); new Image().src = `api/sprite?f=${n.file}`; }
  }
}
["#tlA", "#tlB"].forEach(id => $(id).addEventListener("seeked", () => { if ($(id) === active) $("#tlPreview").hidden = true; }));
$("#scrub").addEventListener("scroll", () => {
  if (programmatic) return;
  following = false;
  const t = tOf($("#scrub").scrollLeft);
  $("#tlTime").textContent = fmtClock(t);
  preview(t);
  clearTimeout(seekTimer);
  seekTimer = setTimeout(() => { vids(); seekTo(t, true); }, 160);   // load the real video once the finger settles
}, { passive: true });
// mouse drag on desktop (touch scrolls natively)
(() => {
  const el = $("#scrub");
  let x0 = null, s0 = 0;
  el.addEventListener("mousedown", e => { x0 = e.clientX; s0 = el.scrollLeft; el.classList.add("drag"); e.preventDefault(); });
  addEventListener("mousemove", e => { if (x0 !== null) el.scrollLeft = s0 - (e.clientX - x0); });
  addEventListener("mouseup", () => { x0 = null; el.classList.remove("drag"); });
  el.addEventListener("wheel", e => { if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) { el.scrollLeft += e.deltaY; e.preventDefault(); } }, { passive: false });
})();

// ---------- clips ----------
async function loadClips() {
  const items = await api("api/saved");
  $("#clipsEmpty").hidden = items.length > 0;
  $("#clipCards").innerHTML = items.map(c => {
    const kind = c.kinds.filter(Boolean).map(k => (k === "saved" ? "Saved by you" : k === "recap" ? "Overnight recap" : k[0].toUpperCase() + k.slice(1))).join(" · ");
    const day = new Date(c.t * 1000).toISOString().slice(0, 10);
    return `<button class="card" data-id="${esc(c.id)}"><div class="img" style="background-image:url('api/thumb?f=${c.files[0]}')"></div>
      <div class="meta"><div><div class="when">${fmtDay(day.slice(0, 10))}, ${fmtTime(c.t)}</div><div class="sub">${esc(kind || "Clip")}</div></div>
      <span class="sub">${c.kinds.includes("recap") ? "Highlights" : c.files.length * 5 + " min"}</span></div></button>`;
  }).join("");
  loadClips.items = items;
}
$("#clipCards").addEventListener("click", e => {
  const b = e.target.closest(".card");
  if (!b) return;
  const c = loadClips.items.find(x => x.id === b.dataset.id);
  let k = 0;
  openSheet(`<h3>${fmtTime(c.t)}</h3><p class="sub">${esc(c.id.replace(/_/g, " "))}</p>
    <video id="vid" controls autoplay muted playsinline></video>
    <div class="controls"><a class="pill-btn" id="cDl" download>Download</a></div>`);
  const play = () => { $("#vid").src = `media/saved/${encodeURIComponent(c.id)}/${c.files[k]}`; $("#cDl").href = $("#vid").src; };
  $("#vid").onended = () => { if (++k < c.files.length) play(); };
  play();
});

// ---------- faces ----------
let faceList = [];
async function loadFaces() {
  faceList = await api("api/faces");
  if (faceList[0]) serverNow = faceList[0].now;
  const named = faceList.filter(f => f.name), unknown = faceList.filter(f => !f.name);
  const tile = f => `<button class="face${Date.now() / 1000 - f.first < 86400 && !f.name ? " new" : ""}" data-id="${f.id}">
    <div class="av" style="background-image:url('media/faces/${f.id}/${f.samples.at(-1)}')"></div>
    <div class="nm">${esc(f.name || "Unknown")}${f.household ? " 🏠" : ""}</div><div class="ct">${ago(f.last)}</div></button>`;
  $("#namedFaces").innerHTML = named.map(tile).join("");
  $("#unknownFaces").innerHTML = unknown.map(tile).join("");
  $("#namedH").hidden = !named.length;
  $("#unknownH").hidden = !unknown.length || !named.length;
  $("#facesEmpty").hidden = faceList.length > 0;
}
document.querySelectorAll(".faces").forEach(el => el.addEventListener("click", e => {
  const b = e.target.closest(".face");
  if (b) openFace(faceList.find(f => f.id === b.dataset.id));
}));

function openFace(f) {
  const others = faceList.filter(o => o.id !== f.id);
  openSheet(`<h3>${esc(f.name || "Unknown person")}</h3>
    <p class="sub">Seen ${f.count} times · first ${new Date(f.first * 1000).toLocaleDateString([], UTC)} · last ${ago(f.last)}</p>
    <div class="samples">${f.samples.slice().reverse().map(s => `<img src="media/faces/${f.id}/${s}" alt="">`).join("")}</div>
    <div class="label">Name</div>
    <input class="field" id="fName" placeholder="Who is this?" value="${esc(f.name)}" autocomplete="off">
    <label class="row" style="padding:0;margin-top:10px"><span class="row-label">Lives here<br><span style="font-size:13px;color:var(--label-2)">Their visits don't send alerts</span></span><input type="checkbox" class="switch" id="fHome" ${f.household ? "checked" : ""}></label>
    ${others.length ? `<div class="label">Same person as…</div><select class="field" id="fMerge"><option value="">Choose to merge</option>
      ${others.map(o => `<option value="${o.id}">${esc(o.name || "Unknown")} · ${ago(o.last)}</option>`).join("")}</select>` : ""}
    <div class="controls"><button class="pill-btn danger" id="fDel">Delete</button><button class="pill-btn primary" id="fSave">Save</button></div>`);
  $("#fSave").onclick = async () => {
    await post(`api/faces/${f.id}/rename`, { name: $("#fName").value });
    await post(`api/faces/${f.id}/household`, { on: $("#fHome").checked });
    const into = $("#fMerge")?.value;
    if (into) await post(`api/faces/${f.id}/merge`, { into });
    closeSheet(); toast(into ? "Merged" : "Saved"); loadFaces();
  };
  $("#fDel").onclick = async () => { await post(`api/faces/${f.id}/delete`); closeSheet(); toast("Deleted"); loadFaces(); };
}

// ---------- sheet (drag down to close) ----------
function openSheet(html) {
  $("#sheetBody").innerHTML = html;
  $("#sheet").classList.add("on");
  $("#scrim").classList.add("on");
}
function closeSheet() {
  $("#sheet").classList.remove("on");
  $("#scrim").classList.remove("on");
  $("#sheet").style.transform = "";
  setTimeout(() => { if (!$("#sheet").classList.contains("on")) $("#sheetBody").innerHTML = ""; }, 450);
}
$("#scrim").addEventListener("click", closeSheet);
addEventListener("keydown", e => e.key === "Escape" && closeSheet());
(() => {
  const sh = $("#sheet");
  let y0 = null, dy = 0;
  sh.addEventListener("touchstart", e => { if (sh.scrollTop <= 0 && !e.target.closest("video,select,input")) { y0 = e.touches[0].clientY; sh.style.transition = "none"; } }, { passive: true });
  sh.addEventListener("touchmove", e => { if (y0 === null) return; dy = Math.max(0, e.touches[0].clientY - y0); sh.style.transform = `translateY(${dy}px)`; }, { passive: true });
  sh.addEventListener("touchend", () => {
    if (y0 === null) return;
    sh.style.transition = "";
    dy > 110 ? closeSheet() : (sh.style.transform = "");
    y0 = null; dy = 0;
  });
})();

// ---------- zoom: pinch / double-tap / scroll wheel, drag to pan (live view + timeline) ----------
function attachZoom(box) {
  let s = 1, x = 0, y = 0, lastTap = 0;
  const pts = new Map();
  let pinch = null, pan = null;
  const apply = () => {
    const w = box.clientWidth, h = box.clientHeight;
    s = Math.min(6, Math.max(1, s));
    x = Math.min(0, Math.max(w - w * s, x)); y = Math.min(0, Math.max(h - h * s, y));
    box.style.setProperty("--zt", `translate(${x}px, ${y}px) scale(${s})`);
    box.classList.toggle("zoomed", s > 1.01);
  };
  const zoomAt = (ns, cx, cy) => { const r = box.getBoundingClientRect(), px = cx - r.left, py = cy - r.top; x = px - (px - x) * (ns / s); y = py - (py - y) * (ns / s); s = ns; apply(); };
  const ui = e => e.target.closest("button, .tl-speed");
  box.addEventListener("pointerdown", e => {
    if (ui(e)) return;
    pts.set(e.pointerId, [e.clientX, e.clientY]);
    if (pts.size === 2) { const [a, b] = [...pts.values()]; pinch = { d: Math.hypot(a[0] - b[0], a[1] - b[1]), s }; pan = null; }
    else if (pts.size === 1) {
      const now = Date.now();
      if (now - lastTap < 300) { zoomAt(s > 1.01 ? 1 : 3, e.clientX, e.clientY); lastTap = 0; return; }
      lastTap = now; if (s > 1.01) { pan = [e.clientX - x, e.clientY - y]; box.setPointerCapture(e.pointerId); }
    }
  });
  box.addEventListener("pointermove", e => {
    if (!pts.has(e.pointerId)) return;
    pts.set(e.pointerId, [e.clientX, e.clientY]);
    if (pinch && pts.size === 2) { const [a, b] = [...pts.values()]; zoomAt(pinch.s * Math.hypot(a[0] - b[0], a[1] - b[1]) / pinch.d, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2); }
    else if (pan) { x = e.clientX - pan[0]; y = e.clientY - pan[1]; apply(); }
  });
  const up = e => { pts.delete(e.pointerId); if (pts.size < 2) pinch = null; if (!pts.size) pan = null; };
  ["pointerup", "pointercancel", "pointerleave"].forEach(t => box.addEventListener(t, up));
  box.addEventListener("wheel", e => { e.preventDefault(); zoomAt(s * (e.deltaY < 0 ? 1.15 : 1 / 1.15), e.clientX, e.clientY); }, { passive: false });
  new ResizeObserver(apply).observe(box);
  apply();
}
attachZoom($("#liveCard"));
attachZoom($(".tl-player"));
$("#tlFs").addEventListener("click", () => {
  const c = $(".tl-player");
  document.fullscreenElement ? document.exitFullscreen() : c.requestFullscreen?.().then(() => screen.orientation?.lock?.("landscape").catch(() => {}));
});

// ---------- access: PIN login, guest view, owner's Access panel ----------
function showLogin(setup) {
  if ($("#login")) return;
  liveStream(false);
  const el = document.createElement("div");
  el.id = "login";
  el.innerHTML = `<div class="login-box"><img src="icon-192.png" alt="" class="login-ic"><h2>Backyard</h2>
    ${setup ? `<p class="sub">No PIN has been set up yet. I set one in Mission Control → Camera → Access.</p>`
            : `<p class="sub">Enter your PIN</p>
    <input id="pin" class="field login-pin" type="password" inputmode="numeric" autocomplete="current-password" maxlength="12">
    <button class="pill-btn primary" id="pinGo">Unlock</button><p class="login-err" id="pinErr"></p>`}</div>`;
  document.body.appendChild(el);
  const go = async () => {
    const pin = $("#pin").value.trim();
    if (!pin) return;
    $("#pinGo").disabled = true;
    try {
      const r = await fetch("api/auth/login", { method: "POST", headers: { "Content-Type": "application/json", "X-App": "1" }, body: JSON.stringify({ pin }) });
      const d = await r.json();
      if (!r.ok) { $("#pinErr").textContent = d.error || "Couldn't sign in"; $("#pin").value = ""; return; }
      location.reload();
    } finally { const b = $("#pinGo"); if (b) b.disabled = false; }
  };
  if (!setup) { $("#pinGo").onclick = go; $("#pin").addEventListener("keydown", e => e.key === "Enter" && go()); setTimeout(() => $("#pin").focus(), 100); }
}

function applyRole(me) {
  ROLE = me.role;
  document.body.classList.toggle("viewer", ROLE === "viewer");
  if (ROLE === "viewer") {
    document.querySelectorAll('[data-tab="faces"]').forEach(b => b.remove());
    ["#btnZones", "#whoHome", "#tlSave"].forEach(s => $(s) && $(s).remove());
    const f = $("#stFaces"); if (f) f.closest(".row").remove();
    const sign = document.createElement("button");
    sign.className = "row row-btn"; sign.innerHTML = `<span class="row-label accent">Sign out</span>`;
    sign.onclick = async () => { await post("api/auth/logout"); location.reload(); };
    $("#btnPush").after(sign);
  } else {
    const acc = document.createElement("button");
    acc.className = "row row-btn"; acc.id = "btnAccess"; acc.innerHTML = `<span class="row-label accent">Access &amp; PINs</span>`;
    acc.onclick = accessSheet;
    $("#btnPush").after(acc);
    if (!me.owner_pin) toast("Set an owner PIN in Access & PINs");
  }
}

async function accessSheet() {
  const me = await api("api/auth/me");
  openSheet(`<h3>Access &amp; PINs</h3>
    <p class="sub">On this PC and in Mission Control the camera opens without a PIN. On phones through Tailscale it asks for one.</p>
    <div class="label">Your PIN (full access)${me.owner_pin ? " · set" : " · not set yet"}</div>
    <input id="pinOwner" class="field" type="password" inputmode="numeric" placeholder="${me.owner_pin ? "New PIN (4–12 digits)" : "Choose a PIN (4–12 digits)"}" maxlength="12">
    <div class="controls"><button class="pill-btn primary" id="saveOwner">${me.owner_pin ? "Change my PIN" : "Set my PIN"}</button></div>
    <div class="label">Guest PIN (live, timeline, clips, gate alerts)${me.viewer_pin ? ` · set, ${me.viewer_sessions} device(s) signed in` : " · off"}</div>
    <input id="pinViewer" class="field" type="password" inputmode="numeric" placeholder="${me.viewer_pin ? "New guest PIN" : "Choose a guest PIN"}" maxlength="12">
    <div class="controls"><button class="pill-btn primary" id="saveViewer">${me.viewer_pin ? "Change (signs them out)" : "Turn on guest access"}</button>
      ${me.viewer_pin ? `<button class="pill-btn danger" id="offViewer">Remove access</button>` : ""}</div>
    ${me.local ? "" : `<div class="controls"><button class="pill-btn" id="signOut">Sign out of this phone</button></div>`}`);
  const setPin = async (role, pin) => {
    try { await post("api/auth/pin", { role, pin }); toast(pin ? "PIN saved" : "Guest access removed"); accessSheet(); }
    catch (e) { toast(e.message === "400" ? "Use 4–12 digits, different from the other PIN" : "Couldn't save: " + e.message); }
  };
  $("#saveOwner").onclick = () => { const v = $("#pinOwner").value.trim(); if (v) setPin("owner", v); };
  $("#saveViewer").onclick = () => { const v = $("#pinViewer").value.trim(); if (v) setPin("viewer", v); };
  if ($("#offViewer")) $("#offViewer").onclick = () => setPin("viewer", "");
  if ($("#signOut")) $("#signOut").onclick = async () => { await post("api/auth/logout"); location.reload(); };
}

// ---------- boot ----------
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js");
(async () => {
  let me = { role: null };
  try { me = await fetch("api/auth/me", { cache: "no-store" }).then(r => r.json()); } catch {}
  if (!me.role) return showLogin(me.setup);
  applyRole(me);
  if (ROLE === "owner") loadPresence();
  show((location.hash || "#live").slice(1).replace(/[^a-z]/g, "") || "live");
})();
