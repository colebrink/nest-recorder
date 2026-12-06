"""Phone notifications via Web Push (the app installs as a PWA; Chrome on Android delivers them).

The VAPID key pair is made on first use and kept next to the code (C:\\Dev, not OneDrive).
Subscriptions that the push service reports gone (404/410) are dropped.
"""
import base64
import json
import logging
import os
import threading

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

log = logging.getLogger("nestcam")
HERE = os.path.dirname(os.path.abspath(__file__))
KEY = os.path.join(HERE, "vapid_private.pem")
SUBS = os.path.join(HERE, "push_subscriptions.json")
CLAIM = "https://my-pc.tail0000.ts.net"


class Push:
    def __init__(self, base_url):
        self.base = base_url.rstrip("/")
        self.lock = threading.Lock()
        if not os.path.isfile(KEY):
            pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            open(KEY, "wb").write(pem)
        priv = serialization.load_pem_private_key(open(KEY, "rb").read(), None)
        raw = priv.public_key().public_bytes(serialization.Encoding.X962,
                                             serialization.PublicFormat.UncompressedPoint)
        self.public_key = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
        self.subs = json.load(open(SUBS)) if os.path.isfile(SUBS) else []

    def subscribe(self, sub, role="owner"):
        """role "viewer" (guest) only gets gate alerts; re-subscribing a device updates its role."""
        with self.lock:
            if sub.get("endpoint"):
                self.subs = [s for s in self.subs if s["endpoint"] != sub["endpoint"]]
                self.subs = (self.subs + [{**sub, "_role": role}])[-8:]   # a few devices each: drop stale ones
                json.dump(self.subs, open(SUBS, "w"))

    def test_one(self, sub):
        """Send straight to one subscription and report Google's answer (for the app's test button)."""
        from pywebpush import WebPushException, webpush
        try:
            r = webpush(sub, json.dumps({"title": "Backyard test", "body": "Notifications work on this phone.", "url": "./"}),
                        vapid_private_key=KEY, vapid_claims={"sub": CLAIM}, ttl=600)
            return r.status_code, ""
        except WebPushException as e:
            return getattr(e.response, "status_code", 0), str(e)[:200]

    def send(self, title, body, image=None, url="/", kind="owner"):
        """kind "gate" also goes to viewer devices; everything else (faces, cars, Mission Control) is owner-only."""
        threading.Thread(target=self._send, args=(title, body, image, url, kind), daemon=True).start()

    def _send(self, title, body, image, url, kind="owner"):
        from pywebpush import WebPushException, webpush
        data = json.dumps({"title": title, "body": body, "url": url,
                           "image": self.base + image if image else None})
        dead = []
        for s in list(self.subs):
            if s.get("_role", "owner") != "owner" and kind != "gate":
                continue
            try:
                webpush({k: v for k, v in s.items() if not k.startswith("_")}, data, vapid_private_key=KEY, vapid_claims={"sub": CLAIM}, ttl=3600)
            except WebPushException as e:
                code = getattr(e.response, "status_code", None)
                if code in (404, 410):
                    dead.append(s)
                else:
                    log.warning("push: %s", e)
            except Exception as e:
                log.warning("push: %s", e)
        if dead:
            with self.lock:
                self.subs = [s for s in self.subs if s not in dead]
                json.dump(self.subs, open(SUBS, "w"))
