"""Password hashing and the rules for email + password accounts.

Hashes use scrypt from the standard library (no new dependency), stored as
`scrypt$<n>$<r>$<p>$<salt b64>$<hash b64>` so the cost can be raised later without breaking
existing hashes. Only the hash is stored; the password itself is never logged or kept."""

import base64
import hashlib
import hmac
import re
import secrets

N, R, P = 2**14, 8, 1  # about 16 MB and a few tens of ms per hash
DKLEN = 32
MAX_MEM = 64 * 1024 * 1024

MIN_LENGTH = 10
MAX_LENGTH = 256  # scrypt cost does not depend on length, but a cap keeps bodies small

# One @, something before it, a dot in the domain, no spaces. Real validation is the student
# being able to sign in again with what they typed; this only refuses obvious typos.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_EMAIL = 254


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=N, r=R, p=P, dklen=DKLEN, maxmem=MAX_MEM
    )
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    """True when `password` matches `stored`. A malformed stored value is False, never an error."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        got = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=MAX_MEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)


# Verified against when the email is unknown, so a wrong email takes as long as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def burn_time(password: str) -> None:
    verify_password(password, _DUMMY_HASH)


def normalize_email(value: str) -> str | None:
    email = value.strip().lower()
    if len(email) > MAX_EMAIL or not email.isprintable() or not EMAIL_RE.fullmatch(email):
        return None
    return email


def password_problem(password: str) -> str | None:
    """Why the password can't be used, or None."""
    if len(password) < MIN_LENGTH:
        return f"Use at least {MIN_LENGTH} characters."
    if len(password) > MAX_LENGTH:
        return f"Use at most {MAX_LENGTH} characters."
    return None
