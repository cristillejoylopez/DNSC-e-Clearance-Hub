import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from functools import wraps

from flask import g, jsonify, request

TOKEN_MINUTES = 60
SLIP_DAYS = 30
PBKDF2_ROUNDS = 200_000

_fallback_keys = {}


def _key(name):
    """Read a secret from the environment. If missing, use a temporary random key."""
    value = os.environ.get(name)
    if value:
        return value.encode("utf-8")
    if name not in _fallback_keys:
        _fallback_keys[name] = secrets.token_hex(32)
        print(f"WARNING: {name} is not set. Using a temporary key (tokens stop working when the server restarts).")
    return _fallback_keys[name].encode("utf-8")


def _b64e(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(key, data):
    return hmac.new(key, data, hashlib.sha256).hexdigest()


# ---------- Passwords (salted PBKDF2) ----------
def hash_password(password, salt_hex=None):
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    return salt.hex(), digest.hex()


def verify_password(password, salt_hex, hash_hex):
    _, digest = hash_password(password, salt_hex)
    return hmac.compare_digest(digest, hash_hex)


# ---------- Login tokens (signed, expire after 60 minutes) ----------
def make_token(username, role, student_id, office):
    payload = {
        "u": username,
        "r": role,
        "sid": student_id,
        "off": office,
        "exp": int(time.time()) + TOKEN_MINUTES * 60,
    }
    body = _b64e(json.dumps(payload).encode("utf-8"))
    return body + "." + _sign(_key("TOKEN_SECRET"), body.encode("ascii"))


def read_token(token):
    try:
        body, sig = token.split(".", 1)
        expected = _sign(_key("TOKEN_SECRET"), body.encode("ascii"))
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(_b64d(body))
        if payload["exp"] < time.time():
            return None
        return payload
    except Exception:
        return None


# ---------- Clearance slip tokens (signed, shown as QR / short code) ----------
def make_slip_token(student_id):
    expires = int(time.time()) + SLIP_DAYS * 86400
    body = _b64e(f"{student_id}|{expires}".encode("utf-8"))
    sig = _sign(_key("SLIP_SECRET"), body.encode("ascii"))[:16]
    return f"{body}.{sig}"


def read_slip_token(token):
    """Returns the student_id if the slip is genuine and not expired, else None."""
    try:
        body, sig = token.split(".", 1)
        expected = _sign(_key("SLIP_SECRET"), body.encode("ascii"))[:16]
        if not hmac.compare_digest(sig, expected):
            return None
        student_id, expires = _b64d(body).decode("utf-8").split("|")
        if int(expires) < time.time():
            return None
        return student_id
    except Exception:
        return None


# ---------- Role-based access ----------
def require_roles(*roles):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            header = request.headers.get("Authorization", "")
            if not header.startswith("Bearer "):
                return jsonify({"error": "Login required", "message": "Login required"}), 401
            claims = read_token(header[7:].strip())
            if claims is None:
                return jsonify({"error": "Invalid or expired token", "message": "Invalid or expired token"}), 401
            if roles and claims["r"] not in roles:
                return jsonify({"error": "You do not have access to this action", "message": "You do not have access to this action"}), 403
            g.user = claims
            return fn(*args, **kwargs)
        return wrapper
    return decorator
