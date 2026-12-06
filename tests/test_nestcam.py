"""Retention, segment picking, event windows and parsing (no Google, no camera)."""
import base64
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nestcam  # noqa: E402

T0 = time.mktime((2026, 11, 3, 20, 0, 0, 0, 0, -1))


def touch(d, start, mtime=None):
    p = os.path.join(d, time.strftime(nestcam.NAME_FMT, time.localtime(start)) + ".mp4")
    open(p, "wb").write(b"x")
    os.utime(p, (mtime or start + 300,) * 2)
    return p


class Tests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.live, self.saved = os.path.join(self.root, "live"), os.path.join(self.root, "Saved")
        os.makedirs(self.live)
        os.makedirs(self.saved)
        self.cfg = dict(nestcam.DEFAULTS)

    def test_prune_keeps_48_hours(self):
        old = touch(self.live, T0 - 49 * 3600)
        new = touch(self.live, T0 - 47 * 3600)
        self.assertEqual(nestcam.prune(self.live, 48, now=T0), 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))

    def test_segments_overlapping_a_window(self):
        segs = [touch(self.live, T0 + i * 300) for i in range(4)]       # 20:00 20:05 20:10 20:15
        got = nestcam.segments_for(self.live, T0 + 280, T0 + 320, 300)  # straddles 20:05
        self.assertEqual(got, segs[0:2])

    def test_events_close_together_make_one_clip_that_survives_pruning(self):
        segs = [touch(self.live, T0 + i * 300) for i in range(4)]
        s = nestcam.Saver(self.cfg, self.live, self.saved)
        s.add(T0 + 400, "person")
        s.add(T0 + 520, "person")                                      # clip now runs past 20:10
        self.assertEqual(s.flush(now=T0 + 500), [])                     # segment still recording
        done = s.flush(now=T0 + 1200)
        self.assertEqual(len(done), 1)
        self.assertTrue(done[0].endswith("_person"))
        files = sorted(os.listdir(done[0]))
        self.assertEqual(files, [os.path.basename(p) for p in segs[1:3]])
        nestcam.prune(self.live, 0, now=T0 + 10 ** 6)
        self.assertEqual(len(os.listdir(done[0])), 2)                   # hardlinks outlive the live copies

    def test_parse_google_event(self):
        msg = {"timestamp": "2026-11-04T03:00:00.000Z", "resourceUpdate": {"events": {
            "sdm.devices.events.CameraPerson.Person": {}, "sdm.devices.events.CameraMotion.Motion": {}}}}
        got = nestcam.parse_event(base64.b64encode(json.dumps(msg).encode()))
        self.assertEqual(sorted(k for _, k in got), ["motion", "person"])
        self.assertEqual(got[0][0], 1793761200.0)


if __name__ == "__main__":
    unittest.main()
