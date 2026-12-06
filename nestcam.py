"""Nest Cam IQ Outdoor -> local disk recorder.

  python nestcam.py login   one-time Google sign-in (saves token.json)
  python nestcam.py run     record 24/7 in 5-min MP4s, keep 48 h, keep person clips forever

The camera's RTSP stream comes from Google's Smart Device Management API; Google's own
person detection arrives over Pub/Sub and marks which segments get copied into Saved\\.
"""
import base64
import datetime as dt
import email.utils
import glob
import http.server
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
SECRET = os.path.join(HERE, "client_secret.json")
TOKEN = os.path.join(HERE, "token.json")

SDM = "https://smartdevicemanagement.googleapis.com/v1"
PUBSUB = "https://pubsub.googleapis.com/v1"
SCOPES = "https://www.googleapis.com/auth/sdm.service https://www.googleapis.com/auth/pubsub"
NAME_FMT = "%Y-%m-%d_%H-%M-%S"          # segment file names, local time

DEFAULTS = {
    "device_access_project": "",        # UUID from console.nest.google.com/device-access
    "gcp_project": "",                  # Google Cloud project id (for the Pub/Sub subscription)
    "topic": "",                        # projects/sdm-prod/topics/... shown on the Device Access project
    "subscription": "nest-recorder",
    "camera": "",                       # part of the camera's name; empty = first camera
    "out_dir": "D:\\NestCam",
    "segment_s": 300,
    "keep_hours": 48,
    "save_on": ["person"],              # event kinds that get kept: person, motion, sound
    "save_before_s": 60,
    "save_after_s": 120,
    "port": 4400,                       # OAuth sign-in callback
    "app_port": 4500,                   # the app (127.0.0.1; tailscale serve publishes it)
    "app_url": "https://my-pc.tail0000.ts.net",
    "source": "",                       # testing only: an ffmpeg input instead of the camera
}

log = logging.getLogger("nestcam")


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.isfile(CONFIG):
        cfg.update(json.load(open(CONFIG, encoding="utf-8")))
    return cfg


# ---------- Google sign-in ----------

def client():
    d = json.load(open(SECRET, encoding="utf-8"))
    d = d.get("web") or d.get("installed") or d
    return d["client_id"], d["client_secret"]


def redirect_uri(cfg):
    return f"http://localhost:{cfg['port']}/callback"


def login(cfg):
    cid, secret = client()
    url = (f"https://nestservices.google.com/partnerconnections/{cfg['device_access_project']}/auth?"
           + urllib.parse.urlencode({"redirect_uri": redirect_uri(cfg), "access_type": "offline",
                                     "prompt": "consent", "client_id": cid,
                                     "response_type": "code", "scope": SCOPES}))
    got = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            msg = "Signed in. You can close this tab." if "code" in got else f"Failed: {got}"
            self.wfile.write(msg.encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", cfg["port"]), Handler)
    print("Opening the Google sign-in page. Pick your account, tick the camera, allow.")
    webbrowser.open(url)
    while "code" not in got and "error" not in got:
        srv.handle_request()
    if "code" not in got:
        sys.exit(f"Sign-in failed: {got.get('error')}")
    r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
        "client_id": cid, "client_secret": secret, "code": got["code"],
        "grant_type": "authorization_code", "redirect_uri": redirect_uri(cfg)})
    r.raise_for_status()
    tok = r.json()
    if "refresh_token" not in tok:
        sys.exit("Google gave no refresh token; run login again.")
    json.dump({"refresh_token": tok["refresh_token"]}, open(TOKEN, "w"))
    print("Saved token.json. Now run: python nestcam.py run")


class Auth:
    """Access tokens from the saved refresh token, renewed 5 min before they expire."""

    def __init__(self):
        self.cid, self.secret = client()
        self.refresh = json.load(open(TOKEN))["refresh_token"]
        self.token, self.expires = None, 0
        self.lock = threading.Lock()

    def headers(self):
        with self.lock:
            if time.time() > self.expires - 300:
                r = requests.post("https://oauth2.googleapis.com/token", timeout=30, data={
                    "client_id": self.cid, "client_secret": self.secret,
                    "refresh_token": self.refresh, "grant_type": "refresh_token"})
                r.raise_for_status()
                d = r.json()
                self.token, self.expires = d["access_token"], time.time() + d.get("expires_in", 3600)
            return {"Authorization": f"Bearer {self.token}"}


# ---------- camera stream ----------

def find_camera(cfg, auth):
    r = requests.get(f"{SDM}/enterprises/{cfg['device_access_project']}/devices",
                     headers=auth.headers(), timeout=30)
    r.raise_for_status()
    for d in r.json().get("devices", []):
        live = d.get("traits", {}).get("sdm.devices.traits.CameraLiveStream")
        name = d.get("traits", {}).get("sdm.devices.traits.Info", {}).get("customName", "")
        if live and cfg["camera"].lower() in name.lower():
            return d["name"], live.get("supportedProtocols", [])
    raise RuntimeError("no streaming camera found on this Google account")


def command(auth, device, cmd, params=None):
    r = requests.post(f"{SDM}/{device}:executeCommand", headers=auth.headers(), timeout=30,
                      json={"command": f"sdm.devices.commands.CameraLiveStream.{cmd}",
                            "params": params or {}})
    r.raise_for_status()
    return r.json().get("results", {})


def expiry(res):
    """Local time the stream expires. Streams last 5 min; if the PC clock disagrees with Google's
    expiresAt (seen: off by an hour), trust the 5 minutes rather than the clock."""
    left = dt.datetime.fromisoformat(res["expiresAt"].replace("Z", "+00:00")).timestamp() - time.time()
    return time.time() + (left if 30 < left < 600 else 300)


def ffmpeg_cmd(cfg, live_dir, source):
    if source.startswith("lavfi:"):     # test pattern: needs encoding
        inp, codec = ["-re", "-f", "lavfi", "-i", source[6:]], ["-c:v", "libx264", "-g", "30"]
    else:                               # camera: store its H.264 as-is, ~no CPU
        inp, codec = ["-rtsp_transport", "tcp", "-i", source], ["-c", "copy"]
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *inp, "-map", "0", *codec,
            "-f", "segment", "-segment_time", str(cfg["segment_s"]), "-reset_timestamps", "1",
            "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
            "-strftime", "1", os.path.join(live_dir, NAME_FMT + ".mp4")]


# ---------- disk: retention and saving ----------

def segment_start(path):
    try:
        return time.mktime(time.strptime(os.path.basename(path)[:-4], NAME_FMT))
    except ValueError:
        return None


def prune(live_dir, keep_hours, now=None):
    cutoff = (now or time.time()) - keep_hours * 3600
    gone = 0
    for p in glob.glob(os.path.join(live_dir, "*.mp4")):
        if os.path.getmtime(p) < cutoff:
            try:
                os.remove(p)
                gone += 1
            except OSError:
                pass
    return gone


def segments_for(live_dir, start, end, segment_s):
    """Segment files that overlap [start, end] (a segment runs from its name time for segment_s)."""
    out = []
    for p in sorted(glob.glob(os.path.join(live_dir, "*.mp4"))):
        s = segment_start(p)
        if s is not None and s <= end and s + segment_s >= start:
            out.append(p)
    return out


class Saver:
    """Collects detection events into windows and links their segments into Saved\\ once closed."""

    def __init__(self, cfg, live_dir, saved_dir):
        self.cfg, self.live, self.saved = cfg, live_dir, saved_dir
        self.windows = []          # [start, end, kinds]
        self.lock = threading.Lock()

    def add(self, t, kind):
        start, end = t - self.cfg["save_before_s"], t + self.cfg["save_after_s"]
        with self.lock:
            for w in self.windows:
                if start <= w[1] and end >= w[0]:      # overlapping: one clip, longer
                    w[0], w[1] = min(w[0], start), max(w[1], end)
                    w[2].add(kind)
                    return
            self.windows.append([start, end, {kind}])

    def flush(self, now=None):
        now = now or time.time()
        done = []
        with self.lock:
            ready = [w for w in self.windows if now > w[1] + self.cfg["segment_s"] + 15]
            self.windows = [w for w in self.windows if w not in ready]
        for start, end, kinds in ready:
            segs = segments_for(self.live, start, end, self.cfg["segment_s"])
            if not segs:
                continue
            name = time.strftime(NAME_FMT, time.localtime(start + self.cfg["save_before_s"]))
            folder = os.path.join(self.saved, f"{name}_{'+'.join(sorted(kinds))}")
            os.makedirs(folder, exist_ok=True)
            for p in segs:
                dst = os.path.join(folder, os.path.basename(p))
                if not os.path.exists(dst):
                    try:
                        os.link(p, dst)              # same drive: no extra space, survives pruning
                    except OSError:
                        shutil.copy2(p, dst)
            done.append(folder)
        return done


# ---------- Google's detection events (Pub/Sub) ----------

KINDS = {"CameraPerson": "person", "CameraMotion": "motion", "CameraSound": "sound"}


def parse_event(data):
    """Pub/Sub message data -> [(epoch, kind)] for the kinds we know."""
    msg = json.loads(base64.b64decode(data))
    t = dt.datetime.fromisoformat(msg["timestamp"].replace("Z", "+00:00")).timestamp()
    out = []
    for key in msg.get("resourceUpdate", {}).get("events", {}):
        for tag, kind in KINDS.items():
            if f".{tag}." in key:
                out.append((t, kind))
    return out


def ensure_topic(cfg, auth):
    """Create our own topic and let Google's SDM publisher post to it (Device Access needs one)."""
    url = f"{PUBSUB}/{cfg['topic']}"
    r = requests.put(url, headers=auth.headers(), timeout=30, json={})
    if r.status_code not in (200, 409):
        raise RuntimeError(f"topic: {r.status_code} {r.text[:300]}")
    policy = {"bindings": [{"role": "roles/pubsub.publisher",
                            "members": ["group:sdm-publisher@googlegroups.com"]}]}
    r = requests.post(f"{url}:setIamPolicy", headers=auth.headers(), timeout=30, json={"policy": policy})
    r.raise_for_status()


_skew = 0.0


def clock_skew(resp):
    """Seconds to add to a Google timestamp to get this PC's clock. My PC ran an hour fast
    (time sync off); recordings are named by the PC clock, so events must be shifted to match."""
    global _skew
    try:
        g = email.utils.parsedate_to_datetime(resp.headers["Date"]).timestamp()
        s = time.time() - g
        _skew = s if abs(s - _skew) > 5 else _skew           # Date has 1 s resolution: ignore jitter
    except Exception:
        pass
    return _skew


BEST = None
PUSH = None
FACES = None
_visit = {"start": 0.0, "last": 0.0, "alerted": False}
LINGER_S = 60          # a person in view this long gets an urgent alert
VISIT_GAP_S = 45       # person events closer than this are the same visit


def on_gate(t):
    """Someone crossed the gate box: alert right away (a best shot follows in its own notification)."""
    if PUSH and not household(t):
        PUSH.send(title="Someone at the gate", body=time.strftime("%#I:%M %p", time.localtime(t)), url="/#timeline", kind="gate")
    if BEST:
        BEST.add(t, notify=False)


def household(t):
    """Someone marked "Lives here" in Faces was seen around t: stay quiet."""
    return bool(FACES and FACES.household_seen(t))


def linger(t):
    v = _visit
    if t - v["last"] > VISIT_GAP_S:
        v.update(start=t, alerted=False)
    v["last"] = t
    if not v["alerted"] and t - v["start"] >= LINGER_S and PUSH and not household(t):
        v["alerted"] = True
        mins = max(1, round((t - v["start"]) / 60))
        PUSH.send(title="Someone is lingering in the backyard",
                  body=f"In view for {mins} min and counting", url="/#live")


def watch_events(cfg, auth, saver, stop):
    sub = f"{PUBSUB}/projects/{cfg['gcp_project']}/subscriptions/{cfg['subscription']}"
    if cfg["topic"].startswith(f"projects/{cfg['gcp_project']}/"):
        try:
            ensure_topic(cfg, auth)
        except Exception as e:
            log.error("pub/sub topic setup failed: %s", e)
            return
    r = requests.put(sub, headers=auth.headers(), timeout=30,
                     json={"topic": cfg["topic"], "ackDeadlineSeconds": 30,
                           "messageRetentionDuration": "3600s"})
    if r.status_code not in (200, 409):
        log.error("pub/sub subscription failed: %s %s", r.status_code, r.text[:300])
        return
    log.info("listening for detection events")
    while not stop.is_set():
        try:
            r = requests.post(f"{sub}:pull", headers=auth.headers(), timeout=60, json={"maxMessages": 50})
            r.raise_for_status()
            skew = clock_skew(r)
            msgs = r.json().get("receivedMessages", [])
            for m in msgs:
                for t, kind in parse_event(m["message"]["data"]):
                    t += skew                                # Google's clock -> this PC's (segment names)
                    log.info("event: %s at %s", kind, time.strftime("%H:%M:%S", time.localtime(t)))
                    with open(os.path.join(cfg["out_dir"], "events.jsonl"), "a") as f:   # the app's timeline
                        f.write(json.dumps({"t": t, "kind": kind}) + "\n")
                    if kind in cfg["save_on"]:
                        saver.add(t, kind)
                    if kind == "person":
                        if BEST:
                            BEST.add(t)
                        linger(t)
            if msgs:
                requests.post(f"{sub}:acknowledge", headers=auth.headers(), timeout=30,
                              json={"ackIds": [m["ackId"] for m in msgs]})
        except Exception as e:                       # network blips: keep listening
            log.warning("events: %s", e)
            stop.wait(15)


# ---------- main loop ----------

def run(cfg):
    live = os.path.join(cfg["out_dir"], "live")
    saved = os.path.join(cfg["out_dir"], "Saved")
    os.makedirs(live, exist_ok=True)
    os.makedirs(saved, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[
        logging.StreamHandler(), logging.FileHandler(os.path.join(cfg["out_dir"], "recorder.log"))])
    for noisy in ("aioice", "aiortc"):                   # ICE chatter + per-packet decode warnings
        logging.getLogger(noisy).setLevel(logging.ERROR)
    saver, stop = Saver(cfg, live, saved), threading.Event()
    auth = None if cfg["source"] else Auth()
    if auth and cfg["topic"] and cfg["gcp_project"]:
        threading.Thread(target=watch_events, args=(cfg, auth, saver, stop), daemon=True).start()
    threading.Thread(target=housekeeping, args=(cfg, live, saver, stop), daemon=True).start()
    start_app(cfg, stop)
    backoff = 10
    while True:
        started = time.time()
        try:
            if cfg["source"]:
                record_url(cfg, live, cfg["source"])
            else:
                device, protocols = find_camera(cfg, auth)
                if "RTSP" in protocols:
                    record_rtsp(cfg, auth, device, live)
                else:
                    import webrtc_cam
                    webrtc_cam.record(cfg, auth, device, live, command, expiry)
            log.warning("stream ended")
        except Exception as e:
            log.warning("stream: %s", e or type(e).__name__)
        if time.time() - started > 120:
            backoff = 10
        time.sleep(backoff)
        backoff = min(backoff * 2, 120)


def start_app(cfg, stop):
    """Phone/PC app server, push notifications and the face finder; each is optional."""
    import server
    push = faces = None
    try:
        import push as push_mod
        push = push_mod.Push(cfg["app_url"])
    except Exception as e:
        log.warning("push off: %s", e)
    try:
        import faces as faces_mod
        if os.path.isfile(faces_mod.REC):
            faces = faces_mod.Faces(cfg["out_dir"], notify=push.send if push else None)
            threading.Thread(target=faces.run, args=(stop,), daemon=True).start()
    except Exception as e:
        log.warning("faces off: %s", e)
    global BEST, PUSH, FACES
    PUSH, FACES = push, faces
    PRESENCE = None
    try:
        import bestshot
        BEST = bestshot.BestShot(cfg, os.path.join(cfg["out_dir"], "live"), segments_for, segment_start,
                                 notify=push.send if push else None, quiet=household)
        threading.Thread(target=BEST.run, args=(stop,), daemon=True).start()
        import motion
        threading.Thread(target=motion.run, args=(cfg, stop, lambda t: BEST.add(t, notify=False), on_gate), daemon=True).start()
        import presence as presence_mod
        PRESENCE = presence_mod.Presence(cfg, notify=push.send if push else None)
        threading.Thread(target=PRESENCE.run, args=(stop,), daemon=True).start()
        import recap
        threading.Thread(target=recap.loop, args=(cfg, os.path.join(cfg["out_dir"], "live"), segments_for, segment_start, stop),
                         kwargs={"notify": push.send if push else None, "quiet": household}, daemon=True).start()
        log.info("best shot on (%s)", "AI enhance" if BEST.ready else "raw stills")
    except Exception as e:
        log.warning("best shot off: %s", e)
    threading.Thread(target=server.serve, args=(cfg, faces, push, segment_start, cfg["app_port"], BEST, PRESENCE),
                     daemon=True).start()


def housekeeping(cfg, live, saver, stop):
    while not stop.wait(30):
        try:
            n = prune(live, cfg["keep_hours"])
            if n:
                log.info("pruned %d old segments", n)
            for f in saver.flush():
                log.info("saved %s", f)
            import sprites
            sprites.backfill(live, os.path.join(cfg["out_dir"], "thumbs"))
        except Exception as e:
            log.warning("housekeeping: %s", e)


def record_url(cfg, live, url):
    proc = subprocess.Popen(ffmpeg_cmd(cfg, live, url))
    log.info("recording")
    try:
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()


def record_rtsp(cfg, auth, device, live):
    res = command(auth, device, "GenerateRtspStream")
    ext, expires = res["streamExtensionToken"], expiry(res)
    proc = subprocess.Popen(ffmpeg_cmd(cfg, live, res["streamUrls"]["rtspUrl"]))
    log.info("recording (rtsp)")
    try:
        while proc.poll() is None:
            time.sleep(2)
            if time.time() > expires - 60:          # streams die after 5 min unless extended
                res = command(auth, device, "ExtendRtspStream", {"streamExtensionToken": ext})
                ext, expires = res["streamExtensionToken"], expiry(res)
    finally:
        if proc.poll() is None:
            proc.kill()


if __name__ == "__main__":
    cfg = load_config()
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        login(cfg)
    elif len(sys.argv) > 1 and sys.argv[1] == "run":
        run(cfg)
    else:
        print(__doc__)
