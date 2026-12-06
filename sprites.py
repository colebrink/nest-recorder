"""Scrub previews: one small contact sheet per 5-minute recording, a 320x180 still every 10 s in a
6x5 grid (30 tiles). The timeline shows the right tile instantly while you drag, then plays the real
video where you stop. Built for each finished segment in the background (keyframes only, ~1 s CPU),
or on demand if the app asks first.
"""
import glob
import os
import subprocess
import time

COLS, ROWS, EVERY_S = 6, 5, 10
LOW = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)


def sprite_path(thumbs_dir, seg_file):
    return os.path.join(thumbs_dir, os.path.basename(seg_file)[:-4] + "_sprite.jpg")


def make(seg_path, thumbs_dir):
    out = sprite_path(thumbs_dir, seg_path)
    if os.path.isfile(out):
        return out
    tmp = out[:-4] + ".part.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-skip_frame", "nokey", "-i", seg_path,
                    "-vf", f"fps=1/{EVERY_S},scale=320:180,tile={COLS}x{ROWS}", "-frames:v", "1", "-q:v", "6", tmp],
                   timeout=120, creationflags=LOW)
    if os.path.isfile(tmp):
        os.replace(tmp, out)
        return out
    return None


def backfill(live_dir, thumbs_dir, limit=20):
    """Sprites for finished segments that don't have one yet, newest first (called by housekeeping)."""
    done = 0
    for seg in sorted(glob.glob(os.path.join(live_dir, "*.mp4")), reverse=True):
        if done >= limit:
            break
        if time.time() - os.path.getmtime(seg) < 30:          # still recording
            continue
        if not os.path.isfile(sprite_path(thumbs_dir, seg)):
            make(seg, thumbs_dir)
            done += 1
    # drop sprites whose recording was pruned
    for sp in glob.glob(os.path.join(thumbs_dir, "*_sprite.jpg")):
        if not os.path.isfile(os.path.join(live_dir, os.path.basename(sp)[:-11] + ".mp4")):
            try:
                os.remove(sp)
            except OSError:
                pass
    return done
