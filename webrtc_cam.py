"""WebRTC-only Nest cameras: pull the stream with aiortc, pipe frames into ffmpeg's segment muxer.

Google's WebRTC sessions die after 5 minutes unless extended; this extends at 4. Video is decoded
and re-encoded (libx264, CRF 20, light temporal denoise), one 1080p stream, a few % of one core.
The newest frame is kept in LATEST for the app's live view and the face finder.
"""
import asyncio
import logging
import os
import subprocess
import threading
import time

import numpy as np
from aiortc import RTCPeerConnection, RTCRtpReceiver, RTCSessionDescription

log = logging.getLogger("nestcam")

LATEST = {"yuv": None, "w": 0, "h": 0, "t": 0.0, "seq": 0}
LATEST_COND = threading.Condition()


def publish(yuv, w, h):
    with LATEST_COND:
        LATEST.update(yuv=yuv, w=w, h=h, t=time.time(), seq=LATEST["seq"] + 1)
        LATEST_COND.notify_all()

# Night boost: the camera sits behind glass with night vision off, so dark frames get a shadow-lifting
# curve on the luma plane (gamma 0.55 + a soft shoulder so lights don't blow out). Daylight is untouched.
_x = np.arange(256) / 255.0
NIGHT_LUT = np.clip(255 * (_x ** 0.55) * (1 - 0.15 * _x), 0, 255).astype(np.uint8)
DARK_MEAN = 60          # average luma below this = night


_BOOST = {"on": False, "sat": None, "luma": None}


def brighten(yuv, w, h):
    """yuv420p bytes as an array; boosts only the Y plane, in place, when the scene is dark.
    Skipped in night-vision (IR, black-and-white) mode: the camera already exposes for it and the
    boost only lifts window glare.
    The on/off decision is smoothed (~10 s average) with hysteresis. Deciding per frame made the boost
    flicker every few seconds on borderline night colour (2026-11-09: 'white haze flashing')."""
    y = yuv[: w * h]
    sat = float(np.abs(yuv[w * h:: 61].astype(np.int16) - 128).mean())
    luma = float(y[:: 97].mean())                # raw (pre-boost) luma
    s = _BOOST
    s["sat"] = sat if s["sat"] is None else s["sat"] * 0.996 + sat * 0.004    # ~250 frames = ~10 s
    s["luma"] = luma if s["luma"] is None else s["luma"] * 0.996 + luma * 0.004
    if s["on"]:
        if s["luma"] > DARK_MEAN + 10 or s["sat"] < 1.0:      # clearly daylight, or clearly mono IR
            s["on"] = False
    elif s["luma"] < DARK_MEAN - 10 and s["sat"] > 2.0:     # colour night measures ~3.0 (was the old cutoff)
        s["on"] = True
    if s["on"]:
        yuv[: w * h] = NIGHT_LUT[y]
    return yuv


LIVE_CODEC = 'video/mp4; codecs="avc1.640028"'      # H.264 High@4.0, matches -profile/-level below


def encoder_cmd(cfg, live_dir, w, h):
    """One encode, two outputs (tee): the 5-min segment files, and a fragmented MP4 on stdout that
    the app plays live (one fragment per 1 s GOP)."""
    from nestcam import NAME_FMT
    seg_path = os.path.join(live_dir, NAME_FMT + ".mp4").replace("\\", "/").replace(":", "\\:")
    frag = "movflags=+frag_keyframe+empty_moov+default_base_moof"
    # +global_sidx writes a seek index when each file closes: without it the browser can't jump
    # into the middle of a recording (the timeline scrubber); the live pipe can't take it (not seekable)
    seg_opts = (frag + "+global_sidx").replace(":", "\\:")
    tee = (f"[f=segment:segment_time={cfg['segment_s']}:reset_timestamps=1:strftime=1:"
           f"segment_format_options={seg_opts}]{seg_path}"
           f"|[f=mp4:{frag}]pipe\\:1")
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}",
            "-use_wallclock_as_timestamps", "1", "-i", "-",
            # light spatial + weak temporal denoise: 6:6 temporal left ghost trails behind walkers
            "-vf", "hqdn3d=2:1.5:1.5:1.5",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-g", "15",
            "-profile:v", "high", "-level:v", "4.0", "-fps_mode", "vfr",
            "-flags:v", "+global_header",                    # tee can't tell the encoder MP4 needs avcC
            "-map", "0:v", "-f", "tee", tee]


class LiveMux:
    """Splits the encoder's fragmented-MP4 stdout into the init segment (ftyp+moov) and
    moof+mdat fragments, and hands them to app clients. A new encoder means a new init: clients
    get dropped and reconnect."""

    def __init__(self):
        self.cond = threading.Condition()
        self.init, self.frag, self.seq, self.gen = None, None, 0, 0

    def feed(self, stdout):
        with self.cond:
            self.init, self.frag, self.gen = None, None, self.gen + 1
            self.cond.notify_all()
        head, pending = b"", b""
        while True:
            hdr = stdout.read(8)
            if len(hdr) < 8:
                return
            size, kind = int.from_bytes(hdr[:4], "big"), hdr[4:8]
            box = hdr + stdout.read(size - 8)
            if kind in (b"ftyp", b"moov"):
                head += box
                if kind == b"moov":
                    with self.cond:
                        self.init = head
                        self.cond.notify_all()
            elif kind == b"moof":
                pending = box
            elif kind == b"mdat" and pending:
                with self.cond:
                    self.frag, self.seq = pending + box, self.seq + 1
                    self.cond.notify_all()
                pending = b""


LIVE = LiveMux()


def clean_answer(sdp):
    """Google's answer has empty candidate foundations ("a=candidate: 1 udp ...") and lists the
    video payload types twice ("99 100 99 100"); both trip strict parsers, so normalise them."""
    out, seen = [], set()
    for line in sdp.splitlines():
        if line.startswith("m="):
            seen = set()
            head, pts = line.split(" ")[:3], line.split(" ")[3:]
            line = " ".join(head + list(dict.fromkeys(pts)))
        elif line.startswith("a=candidate: "):
            line = "a=candidate:1 " + line[len("a=candidate: "):]
        elif line.startswith("a=") and not line.startswith("a=candidate"):
            if line in seen:
                continue
            seen.add(line)
        out.append(line)
    return "\r\n".join(out) + "\r\n"


async def _session(cfg, auth, device, live_dir, command, expiry, stop_after=None):
    pc = RTCPeerConnection()
    pc.addTransceiver("audio", direction="recvonly")      # Google requires audio, video, data, in that order
    video = pc.addTransceiver("video", direction="recvonly")
    # offer only the H.264 profile Google answers with; with VP8/42001f first the camera never sends video
    caps = RTCRtpReceiver.getCapabilities("video").codecs
    video.setCodecPreferences([c for c in caps if c.mimeType == "video/H264" and "42e01f" in str(c.parameters)]
                              + [c for c in caps if c.mimeType == "video/rtx"])
    pc.createDataChannel("dataSendChannel")
    track_ready = asyncio.get_running_loop().create_future()

    @pc.on("track")
    def on_track(track):
        if track.kind == "video" and not track_ready.done():
            track_ready.set_result(track)

    await pc.setLocalDescription(await pc.createOffer())
    res = await asyncio.to_thread(command, auth, device, "GenerateWebRtcStream",
                                  {"offerSdp": pc.localDescription.sdp})
    session, expires = res["mediaSessionId"], expiry(res)
    log.info("webrtc session for %.0f s (expiresAt %s)", expires - time.time(), res.get("expiresAt"))
    await pc.setRemoteDescription(RTCSessionDescription(clean_answer(res["answerSdp"]), "answer"))
    enc, size, started, last_extend = None, None, time.time(), 0
    try:
        track = await asyncio.wait_for(track_ready, 30)
        log.info("recording (webrtc)")
        while stop_after is None or time.time() - started < stop_after:
            # extend 60 s before expiry, at most once a minute; a failed extend isn't fatal yet
            if time.time() > expires - 60 and time.time() - last_extend > 60:
                last_extend = time.time()
                try:
                    res = await asyncio.to_thread(command, auth, device, "ExtendWebRtcStream",
                                                  {"mediaSessionId": session})
                    session, expires = res.get("mediaSessionId", session), expiry(res)
                    log.info("extended, %.0f s left", expires - time.time())
                except Exception as e:
                    log.warning("extend failed: %s", e)
            frame = await asyncio.wait_for(track.recv(), 20)
            if (frame.width, frame.height) != size:        # first frame, or the camera changed resolution
                if enc:
                    enc.stdin.close()
                    enc.wait(10)
                size = (frame.width, frame.height)
                enc = subprocess.Popen(encoder_cmd(cfg, live_dir, *size), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE)
                threading.Thread(target=LIVE.feed, args=(enc.stdout,), daemon=True).start()
            yuv = brighten(frame.to_ndarray(format="yuv420p").reshape(-1), *size)
            publish(yuv, *size)
            await asyncio.to_thread(enc.stdin.write, yuv.tobytes())
    finally:
        if enc:
            try:
                enc.stdin.close()
                enc.wait(15)
            except Exception:
                enc.kill()
        try:
            await asyncio.to_thread(command, auth, device, "StopWebRtcStream", {"mediaSessionId": session})
        except Exception:
            pass
        await pc.close()


def record(cfg, auth, device, live_dir, command, expiry, stop_after=None):
    """Blocks while recording; returns or raises when the stream ends (the caller reconnects)."""
    asyncio.run(_session(cfg, auth, device, live_dir, command, expiry, stop_after))
