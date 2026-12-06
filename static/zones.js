// Gate + parking-spot zones (drawn on a snapshot) and the "Who's home" card. Loaded after app.js.
const ZONE_COLORS = { gate: "#30d158", 0: "#ff453a", 1: "#64d2ff", 2: "#ffd60a", 3: "#bf5af2" };
const DEFAULT_CARS = [{ name: "Car 1", vehicle: "SUV" }, { name: "Car 2", vehicle: "Sedan" }];

async function loadPresence() {
  let list = [];
  if (ROLE === "owner") try { list = await api("api/presence"); } catch {}
  const card = $("#whoHome");
  card.hidden = !list.length;
  card.innerHTML = list.map(p => `<button class="row row-btn who-row" data-name="${esc(p.name)}" data-home="${p.home ? 1 : 0}"><span class="row-label"><span class="dot ${p.home ? "home" : ""}"></span>${esc(p.name)}
      <span class="who-sub">${esc(p.vehicle)}</span></span>
      <span class="row-value">${p.home == null ? "Checking…" : (p.home ? "Home" : "Away") + (p.since ? " since " + fmtTime(p.since) : "")}</span></button>`).join("");
}
// tap a person to fix a wrong reading; it also teaches the spot's look in the current light
$("#whoHome").addEventListener("click", e => {
  const row = e.target.closest(".who-row");
  if (!row) return;
  const name = row.dataset.name, home = row.dataset.home === "1";
  openSheet(`<h3>${esc(name)}</h3><p class="sub">Is this wrong? Fixing it also teaches the camera what the spot looks like right now.</p>
    <div class="group"><button class="row row-btn" id="whoFix"><span class="row-label accent">${home ? "Mark as left" : "Mark as home"}</span></button></div>`);
  $("#whoFix").addEventListener("click", async () => {
    try {
      await api("api/presence/set", { method: "POST", headers: { "Content-Type": "application/json", "X-App": "1" }, body: JSON.stringify({ name, home: !home }) });
      toast(`${name} marked as ${home ? "away" : "home"}`);
    } catch { toast("Couldn't save that"); }
    closeSheet(); loadPresence();
  });
});
setInterval(() => tab === "live" && !document.hidden && loadPresence(), 30000);
loadPresence();

$("#btnZones").addEventListener("click", async () => {
  const z = await api("api/zones").catch(() => ({}));
  const cars = (z.cars && z.cars.length ? z.cars : DEFAULT_CARS.map(c => ({ ...c, box: null }))).map(c => ({ ...c, here_now: true }));
  let gate = z.gate || null, cur = "gate";
  openSheet(`<h3>Gate &amp; parking spots</h3>
    <p class="sub">Pick one, then drag a box over it on the picture. Make the gate box cover the whole opening; make each parking box cover where that car normally sits, and say whether it's parked there right now (that's how it learns the spot).</p>
    <div class="zone-pick" id="zonePick"></div>
    <div class="zone-canvas" id="zoneCanvas"><img id="zoneImg" src="api/snapshot.jpg?t=${Date.now()}" alt="" draggable="false"><div id="zoneBoxes"></div></div>
    <div id="zoneNames"></div>
    <div class="controls"><button class="pill-btn" id="zClear">Clear selected</button><button class="pill-btn primary" id="zSave">Save</button></div>`);
  const pick = () => {
    $("#zonePick").innerHTML = [["gate", "Gate"], ...cars.map((c, i) => [String(i), c.name || "Car " + (i + 1)])]
      .map(([k, label]) => `<button class="chip ${k === cur ? "on" : ""}" data-k="${k}" style="--c:${ZONE_COLORS[k]}"><i></i>${esc(label)}</button>`).join("");
    $("#zoneNames").innerHTML = cars.map((c, i) => `<div class="zone-name"><i style="background:${ZONE_COLORS[i]}"></i>
      <input class="field" data-i="${i}" data-f="name" value="${esc(c.name)}" placeholder="Who"><input class="field" data-i="${i}" data-f="vehicle" value="${esc(c.vehicle)}" placeholder="Vehicle">
      <label class="here-now"><input type="checkbox" class="switch" data-i="${i}" data-f="here_now" ${c.here_now !== false ? "checked" : ""}> Parked there right now</label></div>`).join("");
    draw();
  };
  const draw = () => {
    const all = [["gate", gate], ...cars.map((c, i) => [String(i), c.box])];
    $("#zoneBoxes").innerHTML = all.filter(([, b]) => b).map(([k, b]) => `<div class="zbox ${k === cur ? "sel" : ""}" style="left:${b[0] * 100}%;top:${b[1] * 100}%;width:${b[2] * 100}%;height:${b[3] * 100}%;--c:${ZONE_COLORS[k]}">
      <span>${k === "gate" ? "Gate" : esc(cars[+k].name)}</span></div>`).join("");
  };
  const setBox = (b) => { if (cur === "gate") gate = b; else cars[+cur].box = b; draw(); };
  $("#zonePick").addEventListener("click", e => { const b = e.target.closest("[data-k]"); if (b) { cur = b.dataset.k; pick(); } });
  $("#zoneNames").addEventListener("change", e => { const f = e.target; if (f.dataset.f === "here_now") cars[+f.dataset.i].here_now = f.checked; });
  $("#zoneNames").addEventListener("input", e => { const f = e.target; if (f.dataset.i && f.dataset.f !== "here_now") { cars[+f.dataset.i][f.dataset.f] = f.value; if (f.dataset.f === "name") { draw(); $("#zonePick").querySelector(`[data-k="${f.dataset.i}"]`).lastChild.textContent = f.value; } } });
  // drag to draw (pointer events: mouse and touch)
  const cv = $("#zoneCanvas");
  let p0 = null;
  const rel = e => { const r = cv.getBoundingClientRect(); return [Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), Math.min(1, Math.max(0, (e.clientY - r.top) / r.height))]; };
  cv.addEventListener("pointerdown", e => { p0 = rel(e); cv.setPointerCapture(e.pointerId); e.preventDefault(); });
  cv.addEventListener("pointermove", e => { if (!p0) return; const p = rel(e); setBox([Math.min(p0[0], p[0]), Math.min(p0[1], p[1]), Math.abs(p[0] - p0[0]), Math.abs(p[1] - p0[1])]); });
  cv.addEventListener("pointerup", () => { p0 = null; });
  $("#zClear").onclick = () => setBox(null);
  $("#zSave").onclick = async () => {
    try { await post("api/zones", { gate, cars }); closeSheet(); toast("Zones saved"); setTimeout(loadPresence, 1500); }
    catch (e) { toast("Couldn't save: " + e.message); }
  };
  pick();
});
