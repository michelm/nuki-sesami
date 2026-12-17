from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
from dataclasses import dataclass

WEB_AUTH_FILENAME = "web-auth.json"
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SALT_BYTES = 16


@dataclass(frozen=True)
class WebAuthConfig:
    """Salted scrypt credentials loaded from web-auth.json."""

    username: str
    salt: bytes
    password_hash: bytes
    scrypt_n: int = SCRYPT_N
    scrypt_r: int = SCRYPT_R
    scrypt_p: int = SCRYPT_P

    def verify(self, username: str, password: str) -> bool:
        """Constant-time verification of HTTP Basic Auth credentials."""
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=self.salt,
            n=self.scrypt_n,
            r=self.scrypt_r,
            p=self.scrypt_p,
            dklen=len(self.password_hash),
        )
        user_ok = hmac.compare_digest(username.encode("utf-8"), self.username.encode("utf-8"))
        hash_ok = hmac.compare_digest(derived, self.password_hash)
        return user_ok and hash_ok


def create_web_auth_record(username: str, password: str) -> dict[str, object]:
    """Creates a JSON-serializable scrypt credential record for web-auth.json."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return {
        "username": username,
        "algorithm": "scrypt",
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(digest).decode("ascii"),
    }


def load_web_auth(cpath: str) -> WebAuthConfig | None:
    """Loads web UI credentials from <cpath>/web-auth.json if present."""
    fname = os.path.join(cpath, WEB_AUTH_FILENAME)
    if not os.path.exists(fname):
        return None

    with open(fname) as f:
        data = json.load(f)

    if not isinstance(data, dict):
        err_msg = f"Invalid {WEB_AUTH_FILENAME}: expected JSON object"
        raise TypeError(err_msg)

    algorithm = data.get("algorithm")
    if algorithm != "scrypt":
        err_msg = f"Unsupported web-auth algorithm: {algorithm!r}"
        raise ValueError(err_msg)

    username = data.get("username")
    salt_b64 = data.get("salt")
    hash_b64 = data.get("hash")
    if not isinstance(username, str) or not username or not isinstance(salt_b64, str) or not isinstance(hash_b64, str):
        err_msg = f"Invalid {WEB_AUTH_FILENAME}: missing required fields"
        raise ValueError(err_msg)

    try:
        salt = base64.b64decode(salt_b64, validate=True)
        password_hash = base64.b64decode(hash_b64, validate=True)
    except (binascii.Error, ValueError) as err:
        err_msg = f"Invalid {WEB_AUTH_FILENAME}: malformed base64 data"
        raise ValueError(err_msg) from err

    raw_n = data.get("n", SCRYPT_N)
    raw_r = data.get("r", SCRYPT_R)
    raw_p = data.get("p", SCRYPT_P)
    if (
        isinstance(raw_n, bool)
        or isinstance(raw_r, bool)
        or isinstance(raw_p, bool)
        or not isinstance(raw_n, int)
        or not isinstance(raw_r, int)
        or not isinstance(raw_p, int)
    ):
        err_msg = f"Invalid {WEB_AUTH_FILENAME}: scrypt parameters must be integers"
        raise TypeError(err_msg)

    scrypt_n = raw_n
    scrypt_r = raw_r
    scrypt_p = raw_p
    if (
        scrypt_n <= 1
        or (scrypt_n & (scrypt_n - 1)) != 0
        or scrypt_r <= 0
        or scrypt_p <= 0
        or not salt
        or not password_hash
    ):
        err_msg = f"Invalid {WEB_AUTH_FILENAME}: invalid scrypt parameters"
        raise ValueError(err_msg)

    return WebAuthConfig(
        username=username,
        salt=salt,
        password_hash=password_hash,
        scrypt_n=scrypt_n,
        scrypt_r=scrypt_r,
        scrypt_p=scrypt_p,
    )


def parse_basic_auth_header(header: str | None) -> tuple[str, str] | None:
    """Parses an HTTP Basic Authorization header into (username, password)."""
    if not header:
        return None
    scheme, sep, token = header.partition(" ")
    if not sep or scheme.lower() != "basic" or not token.strip():
        return None
    try:
        decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    username, colon, password = decoded.partition(":")
    if not colon:
        return None
    return username, password
