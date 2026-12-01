import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

# .env lives at the repo root, one level above backend/
load_dotenv(Path(__file__).resolve().parents[2] / ".env")


def _warn(setting_name: str) -> None:
    # Names the setting only, never its value.
    logging.getLogger("aic").warning("%s has an unusable value; using the default", setting_name)


def env_bool(name: str, default: bool) -> bool:
    """true/false/1/0/yes/no, case-insensitive. Unset or empty is the default; anything else is
    the default too, with a warning that names the setting."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    cleaned = raw.strip().lower()
    if cleaned in ("true", "1", "yes"):
        return True
    if cleaned in ("false", "0", "no"):
        return False
    _warn(name)
    return default


def env_int(name: str, default: int, low: int, high: int | None = None) -> int:
    """An integer clamped to [low, high]. Unset, empty or not a number is the default (with a
    warning for the last case)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        _warn(name)
        return default
    value = max(low, value)
    return value if high is None else min(high, value)


# The size of the embedding columns in db/init.sql: halfvec(1536). EMBEDDING_DIM must equal it.
SCHEMA_EMBEDDING_DIM = 1536
DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# Plain http is accepted only for these hosts (a local stub server for load tests).
_HTTP_OK_HOSTS = ("localhost", "127.0.0.1")


def parse_openrouter_base_url(value: str | None) -> str:
    """The OpenRouter API base URL (no trailing slash), from OPENROUTER_BASE_URL. The API key is
    sent to this address, so only https is accepted, or http to localhost / 127.0.0.1. Anything
    else (another scheme, http to a remote host, no host, a query or fragment) is ignored with a
    warning that names the setting only, never the value. Unset or empty is the default."""
    if value is None or not value.strip():
        return DEFAULT_OPENROUTER_BASE_URL
    cleaned = value.strip().rstrip("/")
    try:
        parts = urlsplit(cleaned)
        host = parts.hostname  # the real host: "http://localhost@evil.test" gives evil.test
        usable = bool(host) and not parts.query and not parts.fragment and not parts.username
        usable = usable and (
            parts.scheme == "https" or (parts.scheme == "http" and host in _HTTP_OK_HOSTS)
        )
        parts.port  # noqa: B018 (raises ValueError for a bad port)
    except ValueError:
        usable = False
    if not usable:
        _warn("OPENROUTER_BASE_URL")
        return DEFAULT_OPENROUTER_BASE_URL
    return cleaned


def env_float(name: str, default: float, low: float) -> float:
    """A float of at least `low`. Unset, empty or not a number is the default."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        _warn(name)
        return default
    return max(low, value) if value == value else default  # NaN is not a number here


@dataclass(frozen=True)
class Settings:
    # repr=False: a repr of Settings (e.g. in an assertion failure or a log line) must not print
    # the database password or the API key.
    database_url: str = field(
        default=os.getenv("DATABASE_URL", "postgresql://aic:aic@localhost:5432/aic"), repr=False
    )
    openrouter_api_key: str = field(default=os.getenv("OPENROUTER_API_KEY", ""), repr=False)
    openrouter_model: str = os.getenv("OPENROUTER_MODEL", "anthropic/claude-haiku-5.5")
    # Optional: a stronger model for the study tools only (lessons, flashcards, practice
    # problems). Empty uses openrouter_model.
    openrouter_study_model: str = os.getenv("OPENROUTER_STUDY_MODEL", "")
    # The model that works a lesson's problems and the practice problems again to check them. A
    # reasoning model: the writing model gets matrix arithmetic wrong far more often.
    openrouter_check_model: str = os.getenv("OPENROUTER_CHECK_MODEL", "openai/gpt-5.6-luna")
    # Reads scanned PDFs (pages that are pictures of text): a vision model that writes out each
    # page, math as LaTeX. Only used when a PDF has almost no text of its own. The cheap model
    # reads every page first; the fallback model re-reads only a page the cheap one failed on
    # (empty, cut off, garbled or an error). An empty fallback turns the fallback off.
    openrouter_ocr_model: str = os.getenv("OPENROUTER_OCR_MODEL", "google/gemini-3.5-flash-lite")
    openrouter_ocr_fallback_model: str = os.getenv(
        "OPENROUTER_OCR_FALLBACK_MODEL", "google/gemini-3.5-flash"
    )
    # Reasoning for both OCR models (same values as the other *_REASONING settings). Thinking
    # models spend most of an OCR bill on reasoning tokens, so keep it low. The default is
    # `minimal`, not `off`: the Gemini 3.5 flash models answer HTTP 400 ("reasoning is mandatory")
    # to {"enabled": false}. `off` is still accepted for OCR models that allow it.
    openrouter_ocr_reasoning: str = os.getenv("OPENROUTER_OCR_REASONING", "minimal")
    # OCR_ENABLED=false makes no OCR request at all; pages already read (the cache) still count.
    ocr_enabled: bool = env_bool("OCR_ENABLED", True)
    # Render resolution of a page sent to the model (72 dpi = scale 1.0).
    ocr_dpi: int = env_int("OCR_DPI", 150, 72, 300)
    # Hard daily limits on pages sent to OCR (UTC days). 0 means no OCR.
    ocr_pages_per_course_day: int = env_int("OCR_PAGES_PER_COURSE_DAY", 100, 0)
    ocr_pages_per_student_day: int = env_int("OCR_PAGES_PER_STUDENT_DAY", 300, 0)
    # Reasoning per model: empty (default, send nothing), off, or an effort level; see
    # reasoning_payload. Reasoning models can spend the whole token limit thinking and come back
    # cut off, so `off` is the usual fix for the answer model. The default is `off`; getenv only
    # uses it when the variable is unset, so an explicit `OPENROUTER_REASONING=` stays empty
    # (the model's default).
    openrouter_reasoning: str = os.getenv("OPENROUTER_REASONING", "off")  # OPENROUTER_MODEL
    # The study writer. Empty here still means the default; the fallback to openrouter_reasoning
    # when OPENROUTER_STUDY_MODEL is empty is in study._call.
    openrouter_study_reasoning: str = os.getenv("OPENROUTER_STUDY_REASONING", "")
    openrouter_check_reasoning: str = os.getenv("OPENROUTER_CHECK_REASONING", "")
    # Optional proxy for reading YouTube (http://user:pass@host:port). YouTube often refuses
    # caption requests from cloud servers; a residential proxy gets around that. Empty: direct.
    youtube_proxy_url: str = field(default=os.getenv("YOUTUBE_PROXY_URL", ""), repr=False)
    # Where every OpenRouter call goes (chat and embeddings). Override only to point a load test
    # at a local stub; see openrouter_base_url for what is accepted.
    openrouter_base_url: str = parse_openrouter_base_url(os.getenv("OPENROUTER_BASE_URL"))
    # Embeddings come from OpenRouter. The dimension must equal SCHEMA_EMBEDDING_DIM (the column
    # size in db/init.sql); a different value makes embeddings unavailable, with one log line.
    embedding_model: str = (
        os.getenv("EMBEDDING_MODEL", "").strip() or "openai/text-embedding-3-small"
    )
    embedding_dim: int = env_int("EMBEDDING_DIM", SCHEMA_EMBEDDING_DIM, 1)
    # USD per million tokens, used for the cost log line when the API reports no cost.
    embedding_price_per_mtok: float = env_float("EMBEDDING_PRICE_PER_MTOK", 0.02, 0.0)
    # The browser extensions allowed to call us cross-origin (CORS), by Chrome id (32 letters
    # a-p), comma separated: the team build and the Chrome Web Store build. The default is the
    # stable id that the manifest key gives. CORS_ORIGIN_REGEX is gone: a regex could be widened
    # to web pages, and the page is served same-origin.
    # Host names this backend answers to, comma separated (the port is ignored). Any other Host
    # header gets 400 before anything else runs, which stops DNS rebinding: a page on
    # evil.example whose name resolves to 127.0.0.1 would otherwise look "same origin" to the
    # Origin check, because that check trusts the Host header. Keep the default for local use;
    # add the real host name only when the backend is served under one.
    allowed_hosts: str = os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1")
    extension_id: str = os.getenv("EXTENSION_ID", "gdgflcpoijokbdnckcojphfoinhkbbmd")
    # Google OAuth 2.0 (Sign in with UCSD Google). Both id and secret must be set for auth login.
    # Just getting everything from env file
    google_client_id: str = os.getenv("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = field(default=os.getenv("GOOGLE_CLIENT_SECRET", ""), repr=False)
    # Signs the OAuth state cookie. Must be at least 32 characters; there is no fallback, so login
    # answers 503 until it is set. Generate one with `openssl rand -base64 48`.
    session_secret: str = field(default=os.getenv("SESSION_SECRET", ""), repr=False)
    auth_redirect_uri: str = os.getenv(
        "AUTH_REDIRECT_URI", "http://localhost:8000/auth/google/callback"
    )
    allowed_email_domain: str = os.getenv("ALLOWED_EMAIL_DOMAIN", "ucsd.edu").strip().lower()
    session_ttl_days: int = int(os.getenv("SESSION_TTL_DAYS", "30"))
    extension_token_ttl_days: int = int(os.getenv("EXTENSION_TOKEN_TTL_DAYS", "90"))
    cookie_secure: bool = os.getenv("COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")
    # Email + password accounts (any email domain). `false` turns off new sign-ups; existing
    # password accounts can still sign in.
    password_signup: bool = env_bool("PASSWORD_SIGNUP", True)


settings = Settings()


def allowed_host_list(value: str) -> list[str]:
    """The ALLOWED_HOSTS setting as a list: split on commas, trimmed, empty entries dropped. A "*"
    entry is ignored, since it would switch the protection off. An empty result would refuse every
    request, which is the safe way to fail."""
    return [h for h in (part.strip() for part in value.split(",")) if h and h != "*"]


EXTENSION_ID_RE = re.compile(r"[a-p]{32}")


def extension_ids(value: str) -> list[str]:
    """The EXTENSION_ID setting as a list of Chrome extension ids: split on commas, trimmed,
    empty parts dropped, duplicates removed (first one wins). An entry that is not 32 letters a-p
    is ignored; one warning names the setting only, never the value. Valid entries still count."""
    ids: list[str] = []
    invalid = False
    for part in value.split(","):
        entry = part.strip()
        if not entry:
            continue
        if not EXTENSION_ID_RE.fullmatch(entry):
            invalid = True
        elif entry not in ids:
            ids.append(entry)
    if invalid:
        logging.getLogger("aic").warning(
            "EXTENSION_ID has an entry that is not 32 letters a-p; that entry is ignored"
        )
    return ids


def extension_origins(value: str) -> list[str]:
    """`chrome-extension://<id>` for each valid id in the EXTENSION_ID setting, in order."""
    return [f"chrome-extension://{i}" for i in extension_ids(value)]


# Parsed once at import, so a bad entry is warned about once. main.py, origin.py and auth.py read
# these as config.EXTENSION_IDS at call time, so a test can replace them.
EXTENSION_IDS: list[str] = extension_ids(settings.extension_id)
EXTENSION_ORIGINS: list[str] = [f"chrome-extension://{i}" for i in EXTENSION_IDS]


REASONING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
_warned: set[str] = set()  # setting names already warned about


def reasoning_payload(value: str, setting_name: str) -> dict | None:
    """The OpenRouter `reasoning` object for a setting's value, or None to send no such key.
    "" is the default (None), "off" is {"enabled": false}, an effort level is {"effort": level}.
    Case and surrounding spaces are ignored. An unknown value is logged (the setting's name only,
    never the value) and treated as the default."""
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned == "off":
        return {"enabled": False}
    if cleaned in REASONING_EFFORTS:
        return {"effort": cleaned}
    # Once per setting name per process, so a bad value does not fill the log on every request.
    if setting_name not in _warned:
        _warned.add(setting_name)
        logging.getLogger("aic").warning(
            "%s has an unknown value; using the model's default", setting_name
        )
    return None
