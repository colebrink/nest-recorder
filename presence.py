"""Who's home, from the cars in the driveway. Each parking spot drawn in the app (zones.json "cars")
is checked every 30 s two ways:
  - appearance: the spot's edge pattern is compared with what it looked like with the car there and
    with it gone, kept per lighting level (a dark SUV at night defeats generic car detectors - tested);
    references start from the "here now" ticks in the zone editor and keep learning
  - a YOLOX car detector (OpenCV model zoo), which wins when it's confident (daylight)
A spot must read the same for 3 minutes before it flips, so a car pulling through or a passing
headlight doesn't count. Changes go to presence.jsonl.
"""
import json
import logging
import os
import threading
import time

import cv2
import numpy as np

import motion
import webrtc_cam

log = logging.getLogger("nestcam")
MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models", "object_detection_yolox_2022nov.onnx")
VEHICLES = {2, 5, 7}            # COCO: car, bus, truck (SUVs can read as either)
SIZE = 640
CHECK_S = 30
STABLE_S = 180
COVER = 0.35                    # share of the spot a detected vehicle must cover


def detect(net, bgr, min_score=0.35):
    """Vehicle boxes in 0..1 frame coordinates."""
    h, w = bgr.shape[:2]
    r = min(SIZE / h, SIZE / w)
    pad = np.full((SIZE, SIZE, 3), 114, np.uint8)
    pad[: int(h * r), : int(w * r)] = cv2.resize(bgr, (int(w * r), int(h * r)))
    net.setInput(cv2.dnn.blobFromImage(pad, 1.0, (SIZE, SIZE), swapRB=False))
    out = net.forward()[0]
    grids, strides = [], []
    for s in (8, 16, 32):
        g = SIZE // s
        yv, xv = np.meshgrid(np.arange(g), np.arange(g), indexing="ij")
        grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
        strides.append(np.full((g * g, 1), s))
    grids, strides = np.concatenate(grids), np.concatenate(strides)
    out[:, :2] = (out[:, :2] + grids) * strides
    out[:, 2:4] = np.exp(out[:, 2:4]) * strides
    cls = out[:, 5:].argmax(1)
    score = out[:, 4] * out[np.arange(len(out)), 5 + cls]
    keep = (score > min_score) & np.isin(cls, list(VEHICLES))
    boxes = []
    for (cx, cy, bw, bh), sc in zip(out[keep, :4], score[keep]):
        boxes.append([(cx - bw / 2) / r / w, (cy - bh / 2) / r / h, bw / r / w, bh / r / h, float(sc)])
    # simple NMS
    boxes.sort(key=lambda b: -b[4])
    kept = []
    for b in boxes:
        if all(iou(b, k) < 0.5 for k in kept):
            kept.append(b)
    return kept


def iou(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[0] + a[2], b[0] + b[2]), min(a[1] + a[3], b[1] + b[3])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    return inter / (a[2] * a[3] + b[2] * b[3] - inter + 1e-9)


def covered(spot, boxes):
    """Largest share of the spot covered by any one vehicle box."""
    x, y, w, h = spot
    best = 0.0
    for b in boxes:
        ix = max(0, min(x + w, b[0] + b[2]) - max(x, b[0]))
        iy = max(0, min(y + h, b[1] + b[3]) - max(y, b[1]))
        best = max(best, ix * iy / (w * h + 1e-9))
    return best


def feature(bgr, spot):
    """Brightness-independent fingerprint of a parking spot: normalised edge strength at 96x64."""
    h, w = bgr.shape[:2]
    x, y, bw, bh = spot
    crop = bgr[int(y * h):int((y + bh) * h), int(x * w):int((x + bw) * w)]
    g = cv2.createCLAHE(2.0, (4, 4)).apply(cv2.cvtColor(cv2.resize(crop, (96, 64), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY))
    e = cv2.magnitude(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1))
    e = cv2.GaussianBlur(e, (5, 5), 0)
    return (e - e.mean()) / (e.std() + 1e-6)


def similarity(a, b):
    return float((a * b).mean())


def light_bucket(bgr):
    return int(cv2.cvtColor(cv2.resize(bgr, (64, 36)), cv2.COLOR_BGR2GRAY).mean() // 24)   # ~10 levels, night..day


class Presence:
    def __init__(self, cfg, notify=None):
        self.cfg, self.notify = cfg, notify
        self.path = os.path.join(cfg["out_dir"], "presence.jsonl")
        self.state = {}             # name -> {"home": bool|None, "since": t, "pending": bool|None, "pending_since": t}
        self.lock = threading.Lock()
        self.notify_changes = bool(cfg.get("presence_notify", True))     # "Sam got home" / "Pat left"
        self.refs_path = os.path.join(cfg["out_dir"], "presence_refs.npz")
        self.refs = {}              # "name|home|bucket" -> feature
        if os.path.isfile(self.refs_path):
            try:
                self.refs = dict(np.load(self.refs_path))
            except Exception:
                self.refs = {}
        self.zones_mt = None
        if os.path.isfile(self.path):                      # resume last known state
            for line in open(self.path):
                try:
                    e = json.loads(line)
                    self.state[e["name"]] = {"home": e["home"], "since": e["t"], "pending": None, "pending_since": 0}
                except (ValueError, KeyError):
                    pass

    def public(self):
        cars = motion.load_zones(self.cfg["out_dir"]).get("cars", [])
        with self.lock:
            return [{"name": c["name"], "vehicle": c.get("vehicle", ""),
                     "home": self.state.get(c["name"], {}).get("home"),
                     "since": self.state.get(c["name"], {}).get("since")} for c in cars if c.get("box")]

    def run(self, stop):
        net = cv2.dnn.readNet(MODEL)
        log.info("presence on")
        while not stop.wait(CHECK_S):
            try:
                cars = [c for c in motion.load_zones(self.cfg["out_dir"]).get("cars", []) if c.get("box")]
                L = webrtc_cam.LATEST
                if not cars or L["yuv"] is None:
                    continue
                t = L["t"]
                bgr = cv2.cvtColor(L["yuv"].reshape(L["h"] * 3 // 2, L["w"]), cv2.COLOR_YUV2BGR_I420)
                bucket = light_bucket(bgr)
                self.seed(cars, bgr, bucket)
                boxes = detect(net, bgr, 0.2)
                # the detector's "nothing here" is only trusted in daylight, and only while it is visibly
                # working: it confidently finds a vehicle somewhere else in the frame (e.g. the neighbour's car)
                strong = [b for b in boxes if b[4] >= 0.5]
                for c in cars:
                    others = [b for b in strong if covered(c["box"], [b]) < 0.05]
                    works = bucket >= 2 and bool(others)                  # dusk/dawn or brighter
                    here = self.classify(c, bgr, bucket, covered(c["box"], boxes), works)
                    if here is not None:
                        self.update(c, here, t)
            except Exception as e:
                log.warning("presence: %s", e)
                stop.wait(30)

    def seed(self, cars, bgr, bucket):
        """New or edited zones: take the editor's "here now" ticks as the first references."""
        mt = motion.load_zones.__defaults__[0].get("mt")
        if mt == self.zones_mt:
            return
        self.zones_mt = mt
        for c in cars:
            if "here_now" in c:
                for k in [k for k in self.refs if k.startswith(c["name"] + "|")]:
                    del self.refs[k]                               # spot redrawn: old references are wrong
                self.refs[f"{c['name']}|{int(bool(c['here_now']))}|{bucket}"] = feature(bgr, c["box"])
                with self.lock:
                    self.state[c["name"]] = {"home": bool(c["here_now"]), "since": time.time(), "pending": None, "pending_since": 0}
        self.save_refs()
        if any("here_now" in c for c in cars):                    # one-shot: don't re-seed on every restart
            zp = os.path.join(self.cfg["out_dir"], "zones.json")
            z = json.load(open(zp))
            for c in z.get("cars", []):
                c.pop("here_now", None)
            json.dump(z, open(zp, "w"))

    def save_refs(self):
        try:
            np.savez(self.refs_path, **self.refs)
        except Exception as e:
            log.warning("presence refs: %s", e)

    def classify(self, car, bgr, bucket, cover, detector_works):
        """True/False, or None = can't tell (keep the current state).
        Lesson from 2026-11-04 dawn: both cars "left" at 7:06 while parked. The night references stopped
        matching as the light changed, "doesn't look like the reference" was read as "gone", and that wrong
        answer was then learned as the "away" picture. So: a car only counts as gone on positive evidence,
        and only confident readings are ever learned."""
        f = feature(bgr, car["box"])
        def best(home):     # similarity to the nearest lighting level's reference (within 1 level)
            cands = [(abs(int(k.rsplit("|", 1)[1]) - bucket), similarity(f, v)) for k, v in self.refs.items()
                     if k.startswith(f"{car['name']}|{int(home)}|")]
            cands = [c for c in cands if c[0] <= 1]
            return max((s for d, s in cands if d == min(c[0] for c in cands)), default=None) if cands else None
        s_home, s_away = best(True), best(False)
        exact = f"{car['name']}|1|{bucket}"                         # car-present picture at THIS light level
        s_exact = similarity(f, self.refs[exact]) if exact in self.refs else None
        if cover >= COVER:
            here, confident = True, True                           # the detector sees a vehicle on the spot
        elif s_home is not None and s_away is not None and abs(s_home - s_away) >= 0.15:
            here, confident = s_home > s_away, abs(s_home - s_away) >= 0.3
        elif detector_works and cover < 0.2 and s_exact is not None and s_exact < 0.3:
            here, confident = False, True                          # looks nothing like the car did in this same light
        elif detector_works and bucket >= 4 and cover < 0.05 and (s_home is None or s_home < 0.35):
            here, confident = False, True                          # daylight, detector finds other cars but none here
        else:
            return None
        if confident:       # keep learning this lighting level (slowly blended)
            key = f"{car['name']}|{int(here)}|{bucket}"
            self.refs[key] = f if key not in self.refs else 0.9 * self.refs[key] + 0.1 * f
            self.save_refs()
        return here

    def correct(self, name, home):
        """Manual fix from the app: set the state now and learn what the spot looks like in this light."""
        cars = {c["name"]: c for c in motion.load_zones(self.cfg["out_dir"]).get("cars", []) if c.get("box")}
        if name not in cars:
            return False
        L = webrtc_cam.LATEST
        if L["yuv"] is not None:
            bgr = cv2.cvtColor(L["yuv"].reshape(L["h"] * 3 // 2, L["w"]), cv2.COLOR_YUV2BGR_I420)
            bucket = light_bucket(bgr)
            self.refs[f"{name}|{int(home)}|{bucket}"] = feature(bgr, cars[name]["box"])   # replace: the old one was wrong
            self.save_refs()
        t = time.time()
        with self.lock:
            s = self.state.setdefault(name, {})
            if s.get("home") == home:
                return True
            s.update(home=home, since=t, pending=None, pending_since=0)
            with open(self.path, "a") as f:
                f.write(json.dumps({"t": t, "name": name, "home": home, "manual": True}) + "\n")
        log.info("presence: %s set %s by hand", name, "home" if home else "away")
        return True

    def update(self, car, here, t):
        name = car["name"]
        with self.lock:
            s = self.state.setdefault(name, {"home": None, "since": None, "pending": None, "pending_since": 0})
            if s["home"] is None:                                  # first reading: take it as-is
                s.update(home=here, since=t, pending=None)
                changed = True
            elif here == s["home"]:
                s["pending"] = None
                changed = False
            elif s["pending"] != here:
                s.update(pending=here, pending_since=t)
                changed = False
            elif t - s["pending_since"] >= STABLE_S:
                s.update(home=here, since=s["pending_since"], pending=None)
                changed = True
            else:
                changed = False
            if changed:
                with open(self.path, "a") as f:
                    f.write(json.dumps({"t": s["since"], "name": name, "home": here}) + "\n")
                log.info("presence: %s %s", name, "home" if here else "away")
        if changed and self.notify and self.notify_changes:
            self.notify(title=f"{name} {'got home' if here else 'left'}", body=car.get("vehicle", ""), url="/#live")
