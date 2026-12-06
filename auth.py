"""PIN logins for the camera app.

Two roles: "owner" (me: everything) and "viewer" (guest: live, timeline, clips, gate alerts - no faces,
who's home, zones, saving or settings). Requests that come straight from this PC (Mission Control's /c/ proxy,
scripts) are owner without a PIN; requests through `tailscale serve` (Host *.ts.net or any forwarded request)
need a session cookie from a PIN login. PINs are stored as salted PBKDF2 hashes in auth.json; only the owner
(from Mission Control or a logged-in owner session) can set them. 5 wrong PINs locks logins for 15 minutes.
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "auth.json")
COOKIE = "bk_session"
SESSION_DAYS = 365
LOCK_AFTER, LOCK_S = 5, 15 * 60

_lock = threading.Lock()


def _load():
    try:
        return json.load(open(PATH))
    except (OSError, ValueError):
        return {"pins": {}, "sessions": {}}


def _save(d):
    tmp = PATH + ".tmp"
    json.dump(d, open(tmp, "w"))
    os.replace(tmp, PATH)


def _hash(pin, salt=None):
    salt = salt or secrets.token_hex(16)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()


def _check(pin, stored):
    salt, _ = stored.split("$", 1)
    return hmac.compare_digest(_hash(pin, salt), stored)


_fails = []   # timestamps of wrong PINs (all sources: tailscale serve hides the real address)


def is_local(headers):
    host = (headers.get("Host") or "").split(":")[0].lower()
    return host in ("127.0.0.1", "localhost") and not headers.get("X-Forwarded-For")


def session_role(headers):
    raw = headers.get("Cookie") or ""
    tok = next((c.split("=", 1)[1].strip() for c in raw.split(";") if c.strip().startswith(COOKIE + "=")), None)
    if not tok:
        return None
    with _lock:
        d = _load()
        s = d["sessions"].get(hashlib.sha256(tok.encode()).hexdigest())
    if not s or time.time() - s["t"] > SESSION_DAYS * 86400:
        return None
    if s["role"] not in d["pins"]:          # that PIN was removed: its sessions die with it
        return None
    return s["role"]


def role_for(headers):
    if is_local(headers):
        return "owner"
    return session_role(headers)


def status():
    d = _load()
    return {"owner_pin": "owner" in d["pins"], "viewer_pin": "viewer" in d["pins"],
            "viewer_sessions": sum(1 for s in d["sessions"].values() if s["role"] == "viewer")}


def login(pin):
    """-> (role, cookie_token) or raises ValueError with a message for the user."""
    pin = str(pin or "").strip()
    now = time.time()
    with _lock:
        _fails[:] = [t for t in _fails if now - t < LOCK_S]
        if len(_fails) >= LOCK_AFTER:
            wait = int(LOCK_S - (now - _fails[0])) // 60 + 1
            raise ValueError(f"Too many wrong PINs. Try again in {wait} min.")
        d = _load()
        role = next((r for r in ("owner", "viewer") if r in d["pins"] and _check(pin, d["pins"][r])), None)
        if not role:
            _fails.append(now)
            raise ValueError("Wrong PIN.")
        tok = secrets.token_urlsafe(32)
        d["sessions"][hashlib.sha256(tok.encode()).hexdigest()] = {"role": role, "t": now}
        _save(d)
        return role, tok


def logout(headers):
    raw = headers.get("Cookie") or ""
    tok = next((c.split("=", 1)[1].strip() for c in raw.split(";") if c.strip().startswith(COOKIE + "=")), None)
    if tok:
        with _lock:
            d = _load()
            d["sessions"].pop(hashlib.sha256(tok.encode()).hexdigest(), None)
            _save(d)


def set_pin(role, pin):
    """Owner only. pin None/"" removes it (and ends that role's sessions)."""
    if role not in ("owner", "viewer"):
        raise ValueError("bad role")
    pin = str(pin or "").strip()
    with _lock:
        d = _load()
        if not pin:
            if role == "owner":
                raise ValueError("The owner PIN can be changed, not removed.")
            d["pins"].pop(role, None)
            d["sessions"] = {k: s for k, s in d["sessions"].items() if s["role"] != role}
        else:
            if not (pin.isdigit() and 4 <= len(pin) <= 12):
                raise ValueError("Use 4 to 12 digits.")
            other = "viewer" if role == "owner" else "owner"
            if other in d["pins"] and _check(pin, d["pins"][other]):
                raise ValueError("The two PINs must be different.")
            d["pins"][role] = _hash(pin)
            d["sessions"] = {k: s for k, s in d["sessions"].items() if s["role"] != role}   # old logins out
        _save(d)


def cookie_header(tok, clear=False):
    if clear:
        return f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict"
    return f"{COOKIE}={tok}; Path=/; Max-Age={SESSION_DAYS * 86400}; HttpOnly; Secure; SameSite=Strict"
