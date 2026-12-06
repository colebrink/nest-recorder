"""Best shot: for every person Google detects, find the sharpest frame of them and make an
AI-enhanced still. Night video smears moving people (long exposure); a still from the moment they
were most still, cleaned up, identifies them far better than the video can.

  1. read the event's footage (-4 s .. +16 s) at 5 fps
  2. find the moving region against a median background; score each frame by edge sharpness
     inside it (variance of the Laplacian) - the least motion-blurred moment wins
  3. crop around the person, then on the RTX 3060 (enhance_worker.py in ComfyUI's Python):
     SCUNet denoise -> Real-ESRGAN 2x -> GFPGAN on any face, pasted back
Results: <out_dir>/best/<event time>.jpg (+ _raw.jpg), listed by server.py, pushed to the phone.
"""
import json
import logging
import os
import subprocess
import tempfile
import threading
import time

import cv2
import numpy as np

import faces as faces_mod
import motion

log = logging.getLogger("nestcam")
HERE = os.path.dirname(os.path.abspath(__file__))
COMFY_PY = os.path.expanduser("~") + r"\ComfyUI\ComfyUI_windows_portable\python_embeded\python.exe"
FFHQ = np.array([[192.98, 239.95], [318.90, 240.19], [256.63, 314.02], [201.26, 371.41], [313.09, 371.15]], np.float32)
MODELS = ["scunet_color_real_psnr.pth", "RealESRGAN_x2plus.pth", "GFPGANv1.4.pth"]


def read_frames(segs, start, t0, t1, fps=5, w=1920, h=1080):
    """Frames between t0 and t1 (epoch) from consecutive segment files; returns [(t, bgr)].
    ffmpeg does the seeking: OpenCV can't seek fragmented MP4 and silently reads from the start."""
    out = []
    for path in segs:
        s = start(path)
        a, b = max(0.0, t0 - s), t1 - s
        if b <= 0:
            continue
        p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", path,
                            "-vf", f"fps={fps},scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"],
                           capture_output=True, timeout=120)
        n = len(p.stdout) // (w * h * 3)
        for i in range(n):
            f = np.frombuffer(p.stdout, np.uint8, w * h * 3, i * w * h * 3).reshape(h, w, 3)
            out.append((s + a + i / fps, f.copy()))
    return out


def pick_best(frames, prefer=None):
    """(t, frame, box) of the sharpest moving subject, or None if nothing moved.
    prefer: a 0..1 [x, y, w, h] box (the gate side) - moving blobs that reach into it win over
    bigger ones elsewhere (a whole-frame exposure shift once beat a person walking to the gate)."""
    if len(frames) < 4:
        return None
    small = [cv2.resize(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (480, 270)) for _, f in frames]
    bg = np.median(np.stack(small), axis=0).astype(np.uint8)
    k = frames[0][1].shape[1] / 480
    best, best_score = None, 0
    for (t, f), g in zip(frames, small):
        diff = cv2.GaussianBlur(cv2.absdiff(g, bg), (5, 5), 0)
        _, m = cv2.threshold(diff, 18, 255, cv2.THRESH_BINARY)
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        n, _, stats, _ = cv2.connectedComponentsWithStats(m)
        if n < 2:
            continue
        blobs = [s for s in stats[1:] if 150 <= s[4] <= 0.35 * 480 * 270]   # person-sized, not lighting
        if not blobs:
            continue

        def near_gate(s):
            if not prefer:
                return False
            px, py, pw, ph = prefer[0] * 480, prefer[1] * 270, prefer[2] * 480, prefer[3] * 270
            return s[0] < px + pw and s[0] + s[2] > px and s[1] < py + ph and s[1] + s[3] > py

        x, y, w, h, area = max(blobs, key=lambda s: (near_gate(s), s[4]))
        X, Y, W, H = [int(v * k) for v in (x, y, w, h)]
        roi = cv2.cvtColor(f[Y:Y + H, X:X + W], cv2.COLOR_BGR2GRAY)
        sharp = cv2.Laplacian(roi, cv2.CV_64F).var()
        score = sharp * np.sqrt(area) * (3 if near_gate((x, y, w, h)) else 1)
        if score > best_score:
            best, best_score = (t, f, (X, Y, W, H)), score
    return best


def crop_box(frame, box, pad=0.45, min_side=320):
    H, W = frame.shape[:2]
    x, y, w, h = box
    side = min(H, W, max(min_side, int(max(w, h) * (1 + pad))))
    cx, cy = x + w // 2, y + h // 2
    x0, y0 = max(0, min(W - side, cx - side // 2)), max(0, min(H - side, cy - side // 2))
    return frame[y0:y0 + side, x0:x0 + side]


class BestShot:
    def __init__(self, cfg, live_dir, segments_for, segment_start, notify=None, quiet=None):
        self.cfg, self.live, self.segments_for, self.start = cfg, live_dir, segments_for, segment_start
        self.dir = os.path.join(cfg["out_dir"], "best")
        os.makedirs(self.dir, exist_ok=True)
        self.notify = notify or (lambda **k: None)
        self.quiet = quiet or (lambda t: False)
        self.queue, self.lock = [], threading.Lock()
        self.last_push = 0
        self.ready = cfg.get("enhance", True) and os.path.isfile(COMFY_PY) and all(os.path.isfile(os.path.join(HERE, "models", m)) for m in MODELS)

    def add(self, t, notify=True):
        with self.lock:
            if not any(abs(t - q) < 30 for q, _ in self.queue):      # one shot per visit
                self.queue.append((t, notify))

    def run(self, stop):
        while not stop.wait(15):
            with self.lock:
                due = [q for q in self.queue if time.time() > q[0] + self.cfg["segment_s"] + 30]
                self.queue = [q for q in self.queue if q not in due]
            for t, notify in due:
                try:
                    self.make(t, notify)
                except Exception as e:
                    log.warning("best shot %s: %s", time.strftime("%H:%M:%S", time.localtime(t)), e)

    def make(self, t, notify=True):
        segs = self.segments_for(self.live, t - 4, t + 16, self.cfg["segment_s"])
        frames = read_frames(segs, self.start, t - 4, t + 16)
        # the gate side matters most: widen the drawn gate box leftward to cover the approach to it
        gate = motion.load_zones(self.cfg["out_dir"]).get("gate")
        prefer = [max(0, gate[0] - 0.25), max(0, gate[1] - 0.3), gate[2] + 0.25, min(1, gate[3] + 0.3)] if gate else None
        best = pick_best(frames, prefer)
        if not best:
            return
        bt, frame, box = best
        name = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(bt))
        crop = crop_box(frame, box)
        raw = os.path.join(self.dir, name + "_raw.jpg")
        cv2.imwrite(raw, crop, [cv2.IMWRITE_JPEG_QUALITY, 92])
        final = os.path.join(self.dir, name + ".jpg")
        if self.ready:
            self.enhance(raw, final)
        else:
            cv2.imwrite(final, crop, [cv2.IMWRITE_JPEG_QUALITY, 92])
        log.info("best shot %s", name)
        if notify and time.time() - self.last_push > 300 and not self.quiet(bt):
            self.last_push = time.time()
            self.notify(title="Someone in the backyard", body=time.strftime("Best shot from %#I:%M %p", time.localtime(bt)),
                        image=f"/media/best/{name}.jpg", url="/#timeline")

    def enhance(self, src, dst):
        with tempfile.TemporaryDirectory() as tmp:
            up = os.path.join(tmp, "up.png")
            subprocess.run([COMFY_PY, os.path.join(HERE, "enhance_worker.py"), "crop", src, up],
                           check=True, timeout=300, capture_output=True)
            img = cv2.imread(up)
            # faces on the enhanced crop -> aligned 512 crops -> GFPGAN -> pasted back with a soft edge
            det = cv2.FaceDetectorYN.create(faces_mod.DET, "", (img.shape[1], img.shape[0]), 0.7, 0.3, 20)
            _, found = det.detect(img)
            mats, ins, outs = [], [], []
            for i, row in enumerate(found if found is not None else []):
                lm = row[4:14].reshape(5, 2).astype(np.float32)
                M, _ = cv2.estimateAffinePartial2D(lm, FFHQ, method=cv2.LMEDS)
                face = cv2.warpAffine(img, M, (512, 512), borderMode=cv2.BORDER_REFLECT)
                p_in, p_out = os.path.join(tmp, f"f{i}.png"), os.path.join(tmp, f"g{i}.png")
                cv2.imwrite(p_in, face)
                mats.append(M); ins.append(p_in); outs.append(p_out)
            if ins:
                subprocess.run([COMFY_PY, os.path.join(HERE, "enhance_worker.py"), "faces", *ins, *outs],
                               check=True, timeout=300, capture_output=True)
                mask = np.zeros((512, 512), np.float32)
                cv2.circle(mask, (256, 290), 200, 1, -1)
                mask = cv2.GaussianBlur(mask, (0, 0), 25)
                for M, p in zip(mats, outs):
                    inv = cv2.invertAffineTransform(M)
                    face = cv2.warpAffine(cv2.imread(p), inv, (img.shape[1], img.shape[0]))
                    m = cv2.warpAffine(mask, inv, (img.shape[1], img.shape[0]))[..., None]
                    img = (face * m + img * (1 - m)).astype(np.uint8)
            cv2.imwrite(dst, img, [cv2.IMWRITE_JPEG_QUALITY, 92])

    def list(self):
        out = []
        for f in sorted(os.listdir(self.dir), reverse=True):
            if f.endswith(".jpg") and not f.endswith("_raw.jpg"):
                try:
                    out.append({"t": time.mktime(time.strptime(f[:19], "%Y-%m-%d_%H-%M-%S")), "img": f, "raw": f[:-4] + "_raw.jpg"})
                except ValueError:
                    pass
        return out
