"""Text embeddings from OpenRouter's embeddings API (POST {base}/embeddings).

No model runs in this process. Three limits keep many students syncing at once from flooding the
API or starving /ask:
- a call of `embed` sends batches of at most BATCH_TEXTS texts, BATCHES_PER_CALL at a time;
- the whole process has at most MAX_INGEST_IN_FLIGHT requests in flight for `embed`;
- `embed_query` has its own reserved slots (MAX_QUERY_IN_FLIGHT), so a question never waits
  behind ingestion batches: /ask pays one HTTP round trip.
A slot is held only while a request is on the wire, never while sleeping before a retry.

Nothing here logs texts, vectors, the key or a response body: only counts, statuses and error
types.
"""

import contextvars
import logging
import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx

from .config import SCHEMA_EMBEDDING_DIM, settings

log = logging.getLogger("aic")

BATCH_TEXTS = 96  # texts per request
BATCH_CHARS = 250_000  # characters per request (a batch also closes before it would pass this)
BATCHES_PER_CALL = 3  # parallel requests for one call of embed
MAX_INGEST_IN_FLIGHT = 8  # process-wide, for embed
MAX_QUERY_IN_FLIGHT = 4  # process-wide, for embed_query only
MAX_ATTEMPTS = 5
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
BACKOFF_BASE_SEC = 1.0  # waits 1, 2, 4, 8 s (each with jitter) between the 5 attempts
MAX_WAIT_SEC = 30.0  # longest single wait, also the cap on a Retry-After header
TIMEOUT = httpx.Timeout(60.0, connect=10.0)

_ingest_slots = threading.BoundedSemaphore(MAX_INGEST_IN_FLIGHT)
_query_slots = threading.BoundedSemaphore(MAX_QUERY_IN_FLIGHT)

_client: httpx.Client | None = None  # shared and thread-safe; tests replace it
_client_lock = threading.Lock()
_sleep = time.sleep  # tests replace it so retries do not wait
_warned_no_key = False


class ModelLoadError(Exception):
    """Embeddings are unavailable: no API key, the API refused the request (400/401/402/403), or
    it kept failing after every retry, or it sent back something unusable. Retrying the next
    lecture would fail the same way, so callers stop. `cause` is a short label (an HTTP status
    such as "HTTP402", or an error type name); response bodies are dropped on purpose."""

    def __init__(self, cause: str):
        super().__init__(cause)
        self.cause = cause


class EmbeddingResponseError(ModelLoadError):
    """The API answered 200 but the vectors are not what was asked for (count, dimension)."""


# --- usage -----------------------------------------------------------------------------------


class UsageTally:
    """Adds up what embedding requests used. Thread-safe: the batches of one call run in threads.

    cost_usd is the sum of the costs the API reported, plus, for requests that reported none,
    tokens * EMBEDDING_PRICE_PER_MTOK / 1e6."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.tokens = 0
        self._reported_cost = 0.0
        self._unpriced_tokens = 0

    def add(self, tokens: int, cost: float | None) -> None:
        with self._lock:
            self.requests += 1
            self.tokens += tokens
            if cost is None:
                self._unpriced_tokens += tokens
            else:
                self._reported_cost += cost

    @property
    def cost_usd(self) -> float:
        with self._lock:
            estimate = self._unpriced_tokens * settings.embedding_price_per_mtok / 1_000_000
            return self._reported_cost + estimate


_tally_var: contextvars.ContextVar[UsageTally | None] = contextvars.ContextVar(
    "embedding_tally", default=None
)


@contextmanager
def track():
    """Count the usage of every `embed` call made inside the block (in this thread) into the
    yielded UsageTally. Nests: the inner block gets its own tally and the outer one gets nothing
    from it, so use one level per log line."""
    tally = UsageTally()
    token = _tally_var.set(tally)
    try:
        yield tally
    finally:
        _tally_var.reset(token)


# --- one request, with retries ---------------------------------------------------------------


def _get_client() -> httpx.Client:
    global _client
    with _client_lock:
        if _client is None:
            _client = httpx.Client(timeout=TIMEOUT)
        return _client


def _require_key() -> str:
    """The API key, or ModelLoadError when embeddings cannot be used at all: no key, or an
    EMBEDDING_DIM (a stale .env) that does not match the database column. Each is logged once, not
    on every question or lecture."""
    global _warned_no_key
    key = settings.openrouter_api_key
    problem = None
    if not key:
        problem = ("NoApiKey", "OPENROUTER_API_KEY is not set")
    elif settings.embedding_dim != SCHEMA_EMBEDDING_DIM:
        problem = ("DimensionMismatch", f"EMBEDDING_DIM must be {SCHEMA_EMBEDDING_DIM}")
    if problem:
        if not _warned_no_key:
            _warned_no_key = True
            log.error("embeddings unavailable: %s", problem[1])
        raise ModelLoadError(problem[0])
    return key


def warm_up() -> None:
    """Check at startup that embeddings can be used at all (a key is set). Makes no request, so
    there is nothing to load. Raises ModelLoadError like any other use; the caller decides what a
    failure means."""
    _require_key()


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds from a Retry-After header (the number form only), capped; None if absent."""
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return min(max(seconds, 0.0), MAX_WAIT_SEC) if math.isfinite(seconds) else None


def _backoff(attempt: int) -> float:
    """Exponential wait after failed attempt number `attempt` (1-based), with jitter."""
    base = min(BACKOFF_BASE_SEC * 2 ** (attempt - 1), MAX_WAIT_SEC)
    return base * random.uniform(0.5, 1.0)  # noqa: S311 (jitter, not security)


def _error_status(payload) -> int | None:
    """OpenRouter sometimes answers 200 with {"error": {"code": 429, ...}}. Its code, if any."""
    err = payload.get("error") if isinstance(payload, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    return code if isinstance(code, int) else None


def _normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if not math.isfinite(norm) or norm == 0.0:
        raise EmbeddingResponseError("BadVector")
    return [x / norm for x in vector]


def _parse(payload, count: int) -> tuple[list[list[float]], int, float | None]:
    """The vectors (in input order, normalized), prompt tokens and cost from a 200 body. Checks the
    number of vectors and their dimension."""
    try:
        data = sorted(payload["data"], key=lambda d: d["index"])
        vectors = [[float(x) for x in d["embedding"]] for d in data]
    except (KeyError, TypeError, ValueError):
        raise EmbeddingResponseError("BadResponse") from None
    if len(vectors) != count:
        raise EmbeddingResponseError("WrongCount")
    if any(len(v) != settings.embedding_dim for v in vectors):
        raise EmbeddingResponseError("WrongDimension")
    usage = payload.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    tokens = usage.get("prompt_tokens")
    cost = usage.get("cost")
    tokens = tokens if isinstance(tokens, int) and tokens >= 0 else 0
    cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    return [_normalize(v) for v in vectors], tokens, cost


def _send(texts: list[str], slots: threading.BoundedSemaphore) -> list[list[float]]:
    """One batch: POST it, retrying what is worth retrying, and return its vectors."""
    key = _require_key()
    body = {
        "model": settings.embedding_model,
        "input": texts,
        "dimensions": settings.embedding_dim,
        "usage": {"include": True},  # asks OpenRouter to report the cost
    }
    url = settings.openrouter_base_url + "/embeddings"
    headers = {"Authorization": f"Bearer {key}"}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        wait: float | None = None
        try:
            with slots:  # held for the request only, not for the wait below
                response = _get_client().post(url, json=body, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            cause = type(exc).__name__
        else:
            status = response.status_code
            if status == 200:
                try:
                    payload = response.json()
                except ValueError:
                    raise EmbeddingResponseError("BadResponse") from None
                status = _error_status(payload) or 200
                if status == 200:
                    vectors, tokens, cost = _parse(payload, len(texts))
                    tally = _tally_var.get()
                    if tally is not None:
                        tally.add(tokens, cost)
                    return vectors
            if status not in RETRY_STATUSES:
                raise ModelLoadError(f"HTTP{status}")  # 400/401/402/403 ...: retrying is useless
            cause = f"HTTP{status}"
            wait = _retry_after(response)
        if attempt == MAX_ATTEMPTS:
            log.error("embeddings request failed after %d attempts (%s)", attempt, cause)
            raise ModelLoadError(cause)
        _sleep(min(wait, MAX_WAIT_SEC) if wait is not None else _backoff(attempt))
    raise AssertionError("unreachable")  # the loop always returns or raises


# --- public functions ------------------------------------------------------------------------


def _batches(texts: list[str]) -> list[list[str]]:
    """Split in order into batches of at most BATCH_TEXTS texts and about BATCH_CHARS characters.
    A single text longer than the character cap travels alone."""
    batches: list[list[str]] = []
    current: list[str] = []
    chars = 0
    for t in texts:
        if current and (len(current) >= BATCH_TEXTS or chars + len(t) > BATCH_CHARS):
            batches.append(current)
            current, chars = [], 0
        current.append(t)
        chars += len(t)
    if current:
        batches.append(current)
    return batches


def embed(texts: list[str]) -> list[list[float]]:
    """Embed passages: one normalized vector per text, in order. Batches go BATCHES_PER_CALL at a
    time (more calls at once share MAX_INGEST_IN_FLIGHT requests in the whole process). Raises
    ModelLoadError when embeddings are unavailable."""
    if not texts:
        return []
    batches = _batches(texts)
    if len(batches) == 1:
        return _send(batches[0], _ingest_slots)
    # Worker threads do not inherit this thread's context, so hand them the tally explicitly.
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=min(BATCHES_PER_CALL, len(batches))) as pool:
        # map keeps the input order, so vectors line up with texts whichever batch finishes first.
        results = pool.map(lambda b: ctx.copy().run(_send, b, _ingest_slots), batches)
        return [v for batch_vectors in results for v in batch_vectors]


def embed_query(question: str) -> list[float]:
    """Embed a search question (no instruction prefix: text-embedding-3 does not use one). Uses
    the reserved query slots so it never waits behind ingestion."""
    return _send([question], _query_slots)[0]
