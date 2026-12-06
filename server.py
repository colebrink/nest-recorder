"""The app's backend: live view, recordings, saved clips, faces, push. Binds 127.0.0.1 only;
`tailscale serve` puts it on the tailnet with HTTPS (never Funnel)."""
import calendar
import glob
import http.server
import json
import logging
import os
import re
import shutil
import socketserver
import subprocess
import time
import urllib.parse

import cv2

import auth
import webrtc_cam

# What a "viewer" (guest, PIN login) may use. Everything else is owner-only.
VIEWER_GET = {"/api/status", "/api/live.mp4", "/api/live.mjpg", "/api/snapshot.jpg", "/api/days", "/api/day",
              "/api/sprite", "/api/thumb", "/api/saved", "/api/best", "/api/push/key"}
VIEWER_MEDIA = ("/media/live/", "/media/saved/", "/media/best/")
VIEWER_POST = {"/api/push/subscribe"}

log = logging.getLogger("nestcam")
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
SAFE = re.compile(r"^[\w.\-+]+$")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css",
         ".json": "application/json", ".webmanifest": "application/manifest+json", ".png": "image/png",
         ".svg": "image/svg+xml", ".jpg": "image/jpeg", ".mp4": "video/mp4"}


def W(t):
    """Wall-clock epoch: this PC's local time encoded as UTC. The app formats with timeZone UTC, so every
    device shows the same wall time even though Windows mislabels Alberta's (no-DST) offset."""
    return calendar.timegm(time.localtime(t)) + (t % 1) if t else t


def jpeg(max_w=1280, quality=78):
    L = webrtc_cam.LATEST
    if L["yuv"] is None:
        return None
    img = cv2.cvtColor(L["yuv"].reshape(L["h"] * 3 // 2, L["w"]), cv2.COLOR_YUV2BGR_I420)
    if L["w"] > max_w:
        img = cv2.resize(img, (max_w, int(L["h"] * max_w / L["w"])), interpolation=cv2.INTER_AREA)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])[1].tobytes()


def read_jsonl(path, since=0, until=float("inf")):
    out = []
    if os.path.isfile(path):
        for line in open(path):
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if since <= d["t"] < until:
                out.append(d)
    return out


def make_handler(cfg, faces, push, segment_start, best=None, presence=None):
    out = cfg["out_dir"]
    live, saved = os.path.join(out, "live"), os.path.join(out, "Saved")
    thumbs = os.path.join(out, "thumbs")
    os.makedirs(thumbs, exist_ok=True)

    def day_bounds(day):
        start = time.mktime(time.strptime(day, "%Y-%m-%d"))
        return start, start + 86400

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        # ---------- helpers ----------
        def send_json(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def send_bytes(self, b, ctype, cache="no-store"):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(b)

        def send_file(self, path, cache="no-cache"):
            if not os.path.isfile(path):
                return self.send_error(404)
            size = os.path.getsize(path)
            ctype = TYPES.get(os.path.splitext(path)[1], "application/octet-stream")
            rng = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            start, end = 0, size - 1
            if rng and (rng.group(1) or rng.group(2)):
                if rng.group(1):
                    start = int(rng.group(1))
                    end = int(rng.group(2)) if rng.group(2) else size - 1
                else:
                    start = max(0, size - int(rng.group(2)))
                end = min(end, size - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            with open(path, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        # ---------- access ----------
        def gate(self, p, method):
            """Sets self.role; returns True when the request may go on (else it has already answered)."""
            self.role = auth.role_for(self.headers)
            static = method == "GET" and not p.startswith(("/api/", "/media/"))
            if p.startswith("/api/auth/") or static:
                return True                                   # login screen and app files are public
            if self.role is None:
                self.send_json({"error": "login", "setup": not auth.status()["owner_pin"]}, 401)
                return False
            if self.role == "owner":
                return True
            ok = (p in VIEWER_GET or p.startswith(VIEWER_MEDIA)) if method == "GET" else p in VIEWER_POST
            if not ok:
                self.send_json({"error": "not allowed"}, 403)
            return ok

        def auth_api(self, p):
            if p == "/api/auth/me":
                st = auth.status()
                return self.send_json({"role": self.role, "local": auth.is_local(self.headers), **st} if self.role == "owner"
                                      else {"role": self.role, "setup": not st["owner_pin"]})
            if self.command != "POST":
                return self.send_error(405)
            d = self.body()
            if p == "/api/auth/login":
                try:
                    role, tok = auth.login(d.get("pin"))
                except ValueError as e:
                    return self.send_json({"error": str(e)}, 403)
                b = json.dumps({"ok": True, "role": role}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Set-Cookie", auth.cookie_header(tok))
                self.end_headers()
                return self.wfile.write(b)
            if p == "/api/auth/logout":
                auth.logout(self.headers)
                b = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.send_header("Set-Cookie", auth.cookie_header("", clear=True))
                self.end_headers()
                return self.wfile.write(b)
            if p == "/api/auth/pin":
                # the owner sets PINs; the very first owner PIN can only be set from this PC (Mission Control)
                if self.role != "owner":
                    return self.send_json({"error": "Only the owner can change PINs."}, 403)
                try:
                    auth.set_pin(d.get("role"), d.get("pin"))
                except ValueError as e:
                    return self.send_json({"error": str(e)}, 400)
                return self.send_json({"ok": True, **auth.status()})
            self.send_error(404)

        # ---------- GET ----------
        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
            p = u.path
            try:
                if not self.gate(p, "GET"):
                    return
                if p.startswith("/api/auth/"):
                    return self.auth_api(p)
                if p == "/api/status":
                    s = self.status()
                    if self.role != "owner":
                        s.pop("faces", None)
                    return self.send_json(s)
                if p == "/api/live.mp4":
                    return self.live_mp4()
                if p == "/api/live.mjpg":
                    return self.mjpeg(int(q.get("w", 1280)))
                if p == "/api/snapshot.jpg":
                    b = jpeg(1920, 92)
                    return self.send_bytes(b, "image/jpeg") if b else self.send_error(503)
                if p == "/api/days":
                    return self.send_json(self.days())
                if p == "/api/day":
                    r = self.day(q["d"])
                    if self.role != "owner":
                        r["sightings"] = []                     # face sightings (names) are owner-only
                    return self.send_json(r)
                if p == "/api/sprite":
                    return self.sprite(q["f"])
                if p == "/api/thumb":
                    return self.thumb(q["f"])
                if p == "/api/saved":
                    return self.send_json(self.saved_list())
                if p == "/api/zones":
                    zp = os.path.join(out, "zones.json")
                    return self.send_json(json.load(open(zp)) if os.path.isfile(zp) else {})
                if p == "/api/presence":
                    return self.send_json([{**x, "since": W(x["since"]) if x.get("since") else None}
                                           for x in (presence.public() if presence else [])])
                if p == "/api/best":
                    return self.send_json([{**b, "t": W(b["t"])} for b in (best.list() if best else [])])
                if p == "/api/faces":
                    return self.send_json([{**f, "first": W(f["first"]), "last": W(f["last"]), "now": W(time.time())}
                                           for f in (faces.public() if faces else [])])
                if p == "/api/push/key":
                    return self.send_json({"key": push.public_key if push else None})
                m = re.match(r"^/media/(live|saved|faces|best)/(.+)$", p)
                if m:
                    parts = urllib.parse.unquote(m.group(2)).split("/")
                    if not all(SAFE.match(x) for x in parts):
                        return self.send_error(400)
                    root = {"live": live, "saved": saved, "faces": faces.dir if faces else out,
                            "best": os.path.join(out, "best")}[m.group(1)]
                    return self.send_file(os.path.join(root, *parts), cache="max-age=86400"
                                          if m.group(1) != "live" else "no-cache")
                name = "index.html" if p in ("/", "") else p.lstrip("/")
                if SAFE.match(name):
                    return self.send_file(os.path.join(STATIC, name))
                self.send_error(404)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except KeyError:
                self.send_error(400)

        # ---------- POST ----------
        def do_POST(self):
            if self.headers.get("X-App") != "1":            # blocks cross-site form posts
                return self.send_error(403)
            p = urllib.parse.urlparse(self.path).path
            try:
                if not self.gate(p, "POST"):
                    return
                if p.startswith("/api/auth/"):
                    return self.auth_api(p)
                d = self.body()
                if p == "/api/push/subscribe" and push:
                    sub = d.get("sub", d)
                    push.subscribe(sub, role=self.role)
                    if d.get("test"):
                        code, err = push.test_one(sub)
                        return self.send_json({"ok": code in (200, 201), "status": code, "error": err})
                    return self.send_json({"ok": True})
                if p == "/api/push/notify" and push and self.client_address[0] == "127.0.0.1":
                    push.send(d.get("title", "Mission Control"), d.get("body", ""), d.get("image"), d.get("url", "/"))
                    return self.send_json({"ok": True})          # Mission Control's alerts reuse this phone push
                if p == "/api/push/test" and push:
                    push.send("Backyard camera", "Notifications are working.", url="/")
                    return self.send_json({"ok": True})
                m = re.match(r"^/api/faces/([\w\-]+)/(rename|merge|delete|household)$", p)
                if m and faces:
                    gid, act = m.groups()
                    if act == "rename":
                        faces.rename(gid, d.get("name", ""))
                    elif act == "household":
                        faces.set_household(gid, d.get("on"))
                    elif act == "merge":
                        faces.merge(gid, d["into"])
                    else:
                        faces.delete(gid)
                    return self.send_json({"ok": True})
                if p == "/api/presence/set" and presence:          # "that's wrong" from the Who's home card
                    ok = presence.correct(str(d.get("name", "")), bool(d.get("home")))
                    return self.send_json({"ok": ok})
                if p == "/api/zones":
                    def box(b):
                        return [round(min(1, max(0, float(v))), 4) for v in b][:4] if b and len(b) == 4 else None
                    z = {"gate": box(d.get("gate")),
                         "cars": [{"name": str(c.get("name", ""))[:30], "vehicle": str(c.get("vehicle", ""))[:40], "box": box(c.get("box")),
                                   **({"here_now": bool(c["here_now"])} if "here_now" in c else {})}
                                  for c in d.get("cars", [])[:6]]}
                    json.dump(z, open(os.path.join(out, "zones.json"), "w"))
                    return self.send_json({"ok": True, **z})
                if p == "/api/save" and SAFE.match(d.get("file", "")):
                    src = os.path.join(live, d["file"])
                    folder = os.path.join(saved, d["file"][:-4] + "_saved")
                    os.makedirs(folder, exist_ok=True)
                    dst = os.path.join(folder, d["file"])
                    if not os.path.exists(dst):
                        try:
                            os.link(src, dst)
                        except OSError:
                            shutil.copy2(src, dst)
                    return self.send_json({"ok": True})
                self.send_error(404)
            except (KeyError, ValueError) as e:
                self.send_json({"error": str(e)}, 400)

        # ---------- views ----------
        def status(self):
            L = webrtc_cam.LATEST
            files = glob.glob(os.path.join(live, "*.mp4"))
            used = sum(os.path.getsize(f) for f in files)
            free = shutil.disk_usage(out).free
            today = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
            # visits: Google's person events (rare - it sent one in the first day) plus our own gate
            # crossings, counted once per 3 minutes so one walk-by isn't counted twice
            hits = sorted(e["t"] for e in read_jsonl(os.path.join(out, "events.jsonl"), today) if e["kind"] in ("person", "gate"))
            people = [t for i, t in enumerate(hits) if i == 0 or t - hits[i - 1] > 180]
            return {"recording": time.time() - L["t"] < 15, "last_frame": L["t"],
                    "size": [L["w"], L["h"]], "used_gb": round(used / 1e9, 1),
                    "free_gb": round(free / 1e9), "keep_days": round(cfg["keep_hours"] / 24, 1),
                    "people_today": len(people), "faces": len(faces.groups) if faces else 0,
                    "push": bool(push and push.subs)}

        def mjpeg(self, w):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            seq, last = -1, 0.0
            while True:
                with webrtc_cam.LATEST_COND:
                    webrtc_cam.LATEST_COND.wait_for(lambda: webrtc_cam.LATEST["seq"] != seq, timeout=10)
                    seq = webrtc_cam.LATEST["seq"]
                wait = 1 / 10 - (time.time() - last)              # 10 fps is plenty on a phone
                if wait > 0:
                    time.sleep(wait)
                b = jpeg(min(w, 1920))
                if not b:
                    continue
                last = time.time()
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(b)).encode() + b"\r\n\r\n" + b + b"\r\n")

        def live_mp4(self):
            """Init segment, then every new 1 s fragment as it's encoded (Media Source on the page)."""
            L = webrtc_cam.LIVE
            with L.cond:
                if not L.cond.wait_for(lambda: L.init is not None, timeout=15):
                    return self.send_error(503)
                gen, seq, init = L.gen, L.seq - 1, L.init       # start with the newest fragment
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(init)
            while True:
                with L.cond:
                    L.cond.wait_for(lambda: L.seq != seq or L.gen != gen, timeout=20)
                    if L.gen != gen or L.frag is None:
                        return                                  # encoder restarted: client reconnects
                    if L.seq == seq:
                        continue
                    seq, frag = L.seq, L.frag
                self.wfile.write(frag)

        def days(self):
            by = {}
            for f in glob.glob(os.path.join(live, "*.mp4")):
                by.setdefault(os.path.basename(f)[:10], 0)
                by[os.path.basename(f)[:10]] += 1
            return [{"day": d, "segments": n} for d, n in sorted(by.items(), reverse=True)]

        def day(self, d):
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                raise KeyError(d)
            a, b = day_bounds(d)
            segs = []
            for f in sorted(glob.glob(os.path.join(live, d + "_*.mp4"))):
                s = segment_start(f)
                mt = os.path.getmtime(f)
                segs.append({"file": os.path.basename(f), "start": W(s), "end": W(max(s + 1, mt)),
                             "open": time.time() - mt < 30})          # still being written: no seek index yet
            events = read_jsonl(os.path.join(out, "events.jsonl"), a, b)
            seen = read_jsonl(faces.sightings, a, b) if faces else []
            for e in events + seen:
                e["t"] = W(e["t"])
            return {"segments": segs, "events": events, "sightings": seen, "now": W(time.time())}

        def sprite(self, f):
            """Scrub-preview contact sheet for one recording (see sprites.py)."""
            import sprites
            if not SAFE.match(f):
                return self.send_error(400)
            src = os.path.join(live, f)
            path = sprites.sprite_path(thumbs, f)
            if not os.path.isfile(path) and os.path.isfile(src):
                sprites.make(src, thumbs)
            if not os.path.isfile(path):
                return self.send_error(404)
            self.send_file(path, cache="max-age=604800")

        def thumb(self, f):
            if not SAFE.match(f):
                return self.send_error(400)
            src = os.path.join(live, f)
            if not os.path.isfile(src):                         # pruned from live but kept in Saved
                src = next(iter(glob.glob(os.path.join(saved, "*", f))), src)
            dst = os.path.join(thumbs, f[:-4] + ".jpg")
            if not os.path.isfile(dst):
                if not os.path.isfile(src):
                    return self.send_error(404)
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "3", "-i", src, "-frames:v", "1",
                                "-vf", "scale=480:-2", "-q:v", "5", dst], timeout=30)
                if not os.path.isfile(dst):
                    return self.send_error(404)
            self.send_file(dst, cache="max-age=604800")

        def saved_list(self):
            items = []
            for folder in sorted(glob.glob(os.path.join(saved, "*")), reverse=True):
                if not os.path.isdir(folder):
                    continue
                name = os.path.basename(folder)
                files = sorted(os.path.basename(x) for x in glob.glob(os.path.join(folder, "*.mp4")))
                if files:
                    m = re.match(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_?(.*)$", name)
                    t = time.mktime(time.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S")) if m else 0
                    items.append({"id": name, "t": W(t), "kinds": (m.group(2) if m else "").split("+"),
                                  "files": files})
            return items

    return H


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(cfg, faces, push, segment_start, port, best=None, presence=None):
    srv = Server(("127.0.0.1", port), make_handler(cfg, faces, push, segment_start, best, presence))
    log.info("app on http://127.0.0.1:%d", port)
    srv.serve_forever()
