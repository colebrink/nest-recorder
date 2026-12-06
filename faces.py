"""Face finder: once a second, look for faces in the newest frame, group them by who they are, and
alert on a face it has never seen before.

YuNet finds faces, SFace turns each into a 128-number fingerprint; a face joins the group whose
average fingerprint it matches best (cosine >= MATCH), otherwise it starts a new group. Groups live
in <out_dir>/faces/faces.json with up to KEEP sample crops each; I name or merges them in the app.
Night footage behind glass gives few usable faces, so expect most groups from daylight.
"""
import json
import logging
import os
import threading
import time

import cv2
import numpy as np

import webrtc_cam

log = logging.getLogger("nestcam")
HERE = os.path.dirname(os.path.abspath(__file__))
DET = os.path.join(HERE, "models", "face_detection_yunet_2023mar.onnx")
REC = os.path.join(HERE, "models", "face_recognition_sface_2021dec.onnx")

MATCH = 0.40          # SFace's own same-person threshold is 0.363; a little stricter avoids merging strangers
MIN_FACE = 48         # px (full-res) — smaller faces fingerprint badly
MIN_SCORE = 0.85
KEEP = 12             # sample crops per group
SIGHTING_GAP = 60     # s between logged sightings of the same group
DETECT_W = 1280


def to_bgr(yuv, w, h):
    return cv2.cvtColor(yuv.reshape(h * 3 // 2, w), cv2.COLOR_YUV2BGR_I420)


class Faces:
    def __init__(self, out_dir, notify=None):
        self.dir = os.path.join(out_dir, "faces")
        os.makedirs(self.dir, exist_ok=True)
        self.db_path = os.path.join(self.dir, "faces.json")
        self.sightings = os.path.join(self.dir, "sightings.jsonl")
        self.notify = notify or (lambda **k: None)
        self.lock = threading.Lock()
        self.groups = json.load(open(self.db_path)) if os.path.isfile(self.db_path) else {}
        self.last_seen_logged = {}

    # ---------- storage ----------

    def save(self):
        tmp = self.db_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.groups, f)
        os.replace(tmp, self.db_path)

    def public(self):
        with self.lock:
            out = [{"id": gid, "name": g.get("name", ""), "count": g["n"], "first": g["first"],
                    "last": g["last"], "samples": g["samples"], "household": bool(g.get("household"))}
                   for gid, g in self.groups.items()]
        return sorted(out, key=lambda g: -g["last"])

    def set_household(self, gid, on):
        with self.lock:
            self.groups[gid]["household"] = bool(on)
            self.save()

    def household_seen(self, t, window=120):
        """True if someone marked "Lives here" was seen within `window` s of t (alerts stay quiet)."""
        with self.lock:
            return any(g.get("household") and abs(g["last"] - t) < window for g in self.groups.values())

    def rename(self, gid, name):
        with self.lock:
            self.groups[gid]["name"] = name.strip()[:40]
            self.save()

    def merge(self, gid, into):
        with self.lock:
            a, b = self.groups.pop(gid), self.groups[into]
            total = a["n"] + b["n"]
            c = (np.array(a["centroid"]) * a["n"] + np.array(b["centroid"]) * b["n"]) / total
            b.update(centroid=(c / np.linalg.norm(c)).tolist(), n=total, first=min(a["first"], b["first"]),
                     last=max(a["last"], b["last"]))
            for s in a["samples"]:
                os.replace(os.path.join(self.dir, gid, s), os.path.join(self.dir, into, s))
            b["samples"] = (b["samples"] + a["samples"])[-KEEP:]
            os.rmdir(os.path.join(self.dir, gid)) if not os.listdir(os.path.join(self.dir, gid)) else None
            self.save()

    def delete(self, gid):
        with self.lock:
            self.groups.pop(gid, None)
            folder = os.path.join(self.dir, gid)
            for f in os.listdir(folder) if os.path.isdir(folder) else []:
                os.remove(os.path.join(folder, f))
            if os.path.isdir(folder):
                os.rmdir(folder)
            self.save()

    # ---------- matching ----------

    def assign(self, feat, crop, t):
        """Put one fingerprint in a group; returns (group id, is_new)."""
        with self.lock:
            best, score = None, -1.0
            for gid, g in self.groups.items():
                s = float(np.dot(feat, g["centroid"]))
                if s > score:
                    best, score = gid, s
            new = best is None or score < MATCH
            if new:
                best = time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + f"-{len(self.groups)}"
                self.groups[best] = {"centroid": feat.tolist(), "n": 0, "first": t, "last": t, "samples": []}
            g = self.groups[best]
            c = (np.array(g["centroid"]) * g["n"] + feat) / (g["n"] + 1)
            g.update(centroid=(c / np.linalg.norm(c)).tolist(), n=g["n"] + 1, last=t)
            folder = os.path.join(self.dir, best)
            os.makedirs(folder, exist_ok=True)
            if new or t - g.get("last_sample", 0) > 20:        # a fresh angle every 20 s at most
                name = f"{int(t * 1000)}.jpg"
                cv2.imwrite(os.path.join(folder, name), crop, [cv2.IMWRITE_JPEG_QUALITY, 88])
                g["samples"].append(name)
                g["last_sample"] = t
                while len(g["samples"]) > KEEP:
                    old = g["samples"].pop(0)
                    try:
                        os.remove(os.path.join(folder, old))
                    except OSError:
                        pass
            self.save()
        if t - self.last_seen_logged.get(best, 0) > SIGHTING_GAP:
            self.last_seen_logged[best] = t
            with open(self.sightings, "a") as f:
                f.write(json.dumps({"t": t, "id": best}) + "\n")
        return best, new

    # ---------- loop ----------

    def run(self, stop):
        det = cv2.FaceDetectorYN.create(DET, "", (320, 320), MIN_SCORE, 0.3, 50)
        rec = cv2.FaceRecognizerSF.create(REC, "")
        log.info("face finder on")
        seen = 0
        while not stop.wait(1.0):
            try:
                L = webrtc_cam.LATEST
                if L["yuv"] is None or L["seq"] == seen:
                    continue
                seen, t = L["seq"], L["t"]
                full = to_bgr(L["yuv"], L["w"], L["h"])
                k = DETECT_W / L["w"]
                small = cv2.resize(full, (DETECT_W, int(L["h"] * k)))
                det.setInputSize((small.shape[1], small.shape[0]))
                _, found = det.detect(small)
                for row in found if found is not None else []:
                    row = row.copy()
                    row[:14] /= k                                   # box + 5 landmarks back to full-res
                    if min(row[2], row[3]) < MIN_FACE:
                        continue
                    aligned = rec.alignCrop(full, row)
                    feat = rec.feature(aligned).flatten()
                    feat /= np.linalg.norm(feat)
                    x, y, w, h = [int(v) for v in row[:4]]
                    pad = int(0.35 * max(w, h))
                    crop = full[max(0, y - pad):y + h + pad, max(0, x - pad):x + w + pad]
                    gid, new = self.assign(feat, crop, t)
                    if new:
                        log.info("new face %s", gid)
                        self.notify(title="New face in the backyard",
                                    body=time.strftime("Seen at %#I:%M %p", time.localtime(t)),
                                    image=f"/media/faces/{gid}/{self.groups[gid]['samples'][-1]}",
                                    url="/#faces")
            except Exception as e:
                log.warning("faces: %s", e)
                stop.wait(10)
