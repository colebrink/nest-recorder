"""Our own motion events, because Google's person detection misses people at night (it missed a
visitor on 2026-11-03). Twice a second the newest frame is compared with a slowly-updating
background; a person-sized moving blob that persists >= 2 s becomes a "motion" event: a yellow mark
on the timeline and a best shot. Small blobs (noise, branches, rain) and whole-frame changes
(headlights, the camera re-exposing) are ignored.
"""
import json
import logging
import os
import time

import cv2
import numpy as np

import webrtc_cam

log = logging.getLogger("nestcam")
W, H = 480, 270
MIN_AREA = 0.004 * W * H        # ~0.4% of the frame: a person across the yard
MAX_AREA = 0.35 * W * H         # more than a third of the frame changing = lighting, not a visitor
PERSIST_S = 2.0
QUIET_S = 20.0                  # a new event needs this long with no motion first
GATE_PERSIST_S = 1.0            # someone in the gate box this long = "at the gate"
GATE_QUIET_S = 90.0             # one gate alert per pass, not one per step


def load_zones(out_dir, cache={}):
    """zones.json (drawn in the app): {"gate": [x, y, w, h], "cars": [...]}, all 0..1 of the frame."""
    p = os.path.join(out_dir, "zones.json")
    try:
        mt = os.path.getmtime(p)
        if cache.get("mt") != mt:
            cache.update(mt=mt, z=json.load(open(p)))
    except (OSError, ValueError):
        cache.update(mt=None, z={})
    return cache["z"]


def run(cfg, stop, on_event, on_gate=None):
    bg, seq, since, last_motion, active = None, -1, None, 0.0, False
    g_since, g_last = None, 0.0
    path = os.path.join(cfg["out_dir"], "events.jsonl")
    while not stop.wait(0.5):
        try:
            L = webrtc_cam.LATEST
            if L["yuv"] is None or L["seq"] == seq:
                continue
            seq, t = L["seq"], L["t"]
            y = L["yuv"][: L["w"] * L["h"]].reshape(L["h"], L["w"])        # luma only
            g = cv2.GaussianBlur(cv2.resize(y, (W, H), interpolation=cv2.INTER_AREA), (5, 5), 0).astype(np.float32)
            if bg is None or bg.shape != g.shape:
                bg = g.copy()
                continue
            diff = cv2.absdiff(g, bg)
            cv2.accumulateWeighted(g, bg, 0.03)                         # background adapts over ~30 s
            m = (diff > 20).astype(np.uint8)
            m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
            total = int(m.sum())
            n, _, stats, _ = cv2.connectedComponentsWithStats(m)
            big = max((s[4] for s in stats[1:]), default=0)
            moving = MIN_AREA <= big and total <= MAX_AREA
            if moving:
                since = since or t
                if not active and t - since >= PERSIST_S and t - last_motion >= QUIET_S:
                    active = True
                    log.info("motion at %s", time.strftime("%H:%M:%S", time.localtime(since)))
                    with open(path, "a") as f:
                        f.write(json.dumps({"t": since, "kind": "motion"}) + "\n")
                    on_event(since)
                last_motion = t
            elif t - last_motion > 3:
                since, active = None, False
            gate = load_zones(cfg["out_dir"]).get("gate")
            if gate and on_gate and total <= MAX_AREA:
                x, y, w, h = gate
                gm = m[int(y * H):int((y + h) * H), int(x * W):int((x + w) * W)]
                if gm.size and gm.sum() >= max(40, 0.03 * gm.size):
                    g_since = g_since or t
                    if t - g_since >= GATE_PERSIST_S and t - g_last >= GATE_QUIET_S:
                        g_last = t
                        log.info("gate at %s", time.strftime("%H:%M:%S", time.localtime(g_since)))
                        with open(path, "a") as f:
                            f.write(json.dumps({"t": g_since, "kind": "gate"}) + "\n")
                        on_gate(g_since)
                else:
                    g_since = None
        except Exception as e:
            log.warning("motion: %s", e)
            stop.wait(5)
