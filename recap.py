"""Nightly recap: at 7:00 every morning, stitch every overnight visit (18:00 -> 07:00) into one short
video in Saved\\<date>_07-00-00_recap\\, so it shows up in Clips, and send one notification.

A visit = person events less than 45 s apart; each becomes a clip from 3 s before the first event to
5 s after the last, capped at 15 s. Re-encoded to 720p so it's quick to load on the phone.
"""
import json
import logging
import os
import subprocess
import tempfile
import time

log = logging.getLogger("nestcam")
RECAP_HOUR = 7
NIGHT_START_HOUR = 18


def visits(events, gap=45):
    out = []
    for t in sorted(events):
        if out and t - out[-1][1] <= gap:
            out[-1][1] = t
        else:
            out.append([t, t])
    return out


def make(cfg, live_dir, segments_for, segment_start, day=None, quiet=lambda t: False):
    """Builds the recap for the night ending on `day` (a time.struct_time date; default today).
    Returns (path, number of visits) or (None, 0)."""
    day = day or time.localtime()
    end = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, RECAP_HOUR, 0, 0, 0, 0, -1))
    start = end - (24 - NIGHT_START_HOUR + RECAP_HOUR) * 3600
    path = os.path.join(cfg["out_dir"], "events.jsonl")
    people = []
    if os.path.isfile(path):
        for line in open(path):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("kind") in ("person", "motion") and start <= e["t"] < end and not quiet(e["t"]):
                people.append(e["t"])
    vs = visits(people)
    if not vs:
        return None, 0
    folder = os.path.join(cfg["out_dir"], "Saved", time.strftime("%Y-%m-%d_07-00-00_recap", day))
    os.makedirs(folder, exist_ok=True)
    out = os.path.join(folder, time.strftime("%Y-%m-%d_07-00-00", day) + ".mp4")
    with tempfile.TemporaryDirectory() as tmp:
        lst = os.path.join(tmp, "list.txt")
        with open(lst, "w") as f:
            for a, b in vs:
                a, b = a - 3, min(b + 5, a - 3 + 15)
                for seg in segments_for(live_dir, a, b, cfg["segment_s"]):
                    s = segment_start(seg)
                    f.write(f"file '{seg.replace(chr(92), '/')}'\n")
                    f.write(f"inpoint {max(0, a - s):.2f}\noutpoint {max(0.5, min(b - s, cfg['segment_s'] + 5)):.2f}\n")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                        "-vf", "scale=1280:-2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                        "-an", "-movflags", "+faststart", out], check=True, timeout=900,
                       creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    return out, len(vs)


def loop(cfg, live_dir, segments_for, segment_start, stop, notify=None, quiet=lambda t: False):
    done = None
    while not stop.wait(60):
        now = time.localtime()
        key = time.strftime("%Y-%m-%d", now)
        if now.tm_hour == RECAP_HOUR and now.tm_min < 30 and done != key:
            done = key
            try:
                path, n = make(cfg, live_dir, segments_for, segment_start, now, quiet)
                if path:
                    log.info("recap: %d visits -> %s", n, path)
                    if notify:
                        notify(title="Last night in the backyard", body=f"{n} visit{'s' if n != 1 else ''}. Your recap is in Clips.",
                               url="/#clips")
            except Exception as e:
                log.warning("recap: %s", e)
