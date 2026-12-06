# Nest Recorder

Records a Google Nest outdoor camera 24/7 to my own disk, with no Nest Aware subscription, and serves a phone web app to watch it live, scrub the timeline and get alerts.

## What it does

- **24/7 recording.** It pulls the camera stream through Google's Smart Device Management API. The camera only speaks WebRTC, so I wrote a client with aiortc. Google kills WebRTC sessions after 5 minutes, so it extends them at 4. Frames go through ffmpeg into 5-minute MP4 segments, and old footage is pruned automatically.
- **Events.** It takes Google's person detection over Pub/Sub, plus its own motion detector for night time, when Google's detection misses people. Event clips are kept after the 24/7 footage rolls off.
- **Best shot.** For each event it finds the sharpest frame (variance of the Laplacian inside the moving region) and enhances it on the GPU.
- **Face grouping.** YuNet finds faces and SFace turns each into an embedding. Faces are clustered by cosine similarity, and it alerts on a face it hasn't seen before. All of it runs locally; nothing leaves the PC.
- **Driveway presence.** Shows which cars are home, using per-spot appearance models plus a YOLOX detector.
- **Nightly recap.** Stitches the overnight visits into one short video.
- **Phone app.** An installable PWA with live view, a timeline, clips, zones and web push notifications. It's PIN-protected (salted PBKDF2) and reached over Tailscale only.

## Stack

Python (aiortc, OpenCV, ffmpeg), vanilla JS PWA, Google SDM API + Pub/Sub, Web Push (VAPID).

| File | Role |
|---|---|
| `nestcam.py` | Main recorder, Google auth, Pub/Sub events, pruning |
| `webrtc_cam.py` | WebRTC stream → ffmpeg segments |
| `server.py` | HTTP API + PWA |
| `motion.py`, `faces.py`, `presence.py`, `bestshot.py`, `recap.py` | Detection and processing |
| `auth.py`, `push.py` | PIN login, push notifications |
| `static/` | Phone app |

## Running it

0. `pip install -r requirements.txt` (Python 3.14).
1. Create a Device Access project and a Google Cloud OAuth client. Save the client as `client_secret.json`.
2. Copy `config.example.json` to `config.json` and fill in your IDs.
3. Run `python nestcam.py login` once, then `python nestcam.py run`.

The model files (YOLOX, YuNet, SFace and the enhancement models) aren't included; they come from the OpenCV model zoo and the projects' own releases.

Tests: `python -m unittest discover -s tests`

## License

MIT
