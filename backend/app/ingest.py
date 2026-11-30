"""Turn stored captions into embedded chunks. Runs in the background after /sync.

Nothing here may raise out of ingest_course, and nothing logs caption text: failures are logged
as the lecture id (or course id) and the exception type only.

Jobs go to small worker pools instead of one thread per request: at most MAX_COURSE_WORKERS
courses are indexed at once in the whole process and the rest wait in the pool's queue, so twenty
students syncing together cannot take every thread (and database connection) away from /ask.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import db, embeddings, slides
from .chunking import chunk_cues
from .config import settings
from .srt import parse_srt_with_stats

log = logging.getLogger("aic")

MAX_COURSE_WORKERS = 4  # courses indexing at once, process-wide
MAX_DOCUMENT_WORKERS = 2  # documents being embedded at once, process-wide


class EmbeddingDimensionError(ValueError):
    """The embedder returned vectors that do not match the vector column."""


class WorkerPool:
    """A lazily started, bounded thread pool. `submit` returns at once; jobs beyond the worker
    count wait in a queue. Tests replace `submit` with a direct call."""

    def __init__(self, workers: int, name: str):
        self.workers = workers
        self._name = name
        self._executor: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()

    def submit(self, fn, *args, **kwargs) -> None:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(self.workers, thread_name_prefix=self._name)
            executor = self._executor
        executor.submit(fn, *args, **kwargs)

    def shutdown(self) -> None:
        """At app shutdown: drop jobs that have not started (they stay due and are retried by the
        next sync) and do not wait for the running ones."""
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


course_pool = WorkerPool(MAX_COURSE_WORKERS, "ingest")
document_pool = WorkerPool(MAX_DOCUMENT_WORKERS, "embed-doc")

_queued: set[tuple[str, str]] = set()  # (user_id, course_id) waiting for a worker
_queued_lock = threading.Lock()


def submit_course(course_id: str, *, user_id: str) -> None:
    """Queue the indexing of a course. A course already waiting in the queue is not queued twice
    (the waiting job will see everything that is due when it starts); one that is running is,
    because it may already have passed a lecture that was just added."""
    key = (user_id, course_id)
    with _queued_lock:
        if key in _queued:
            return
        _queued.add(key)
    course_pool.submit(_run_queued_course, key)


def _run_queued_course(key: tuple[str, str]) -> None:
    with _queued_lock:
        _queued.discard(key)
    ingest_course(key[1], user_id=key[0])


def submit_document(doc_id: str, *, user_id: str) -> None:
    """Queue the embedding of an uploaded document's chunks."""
    document_pool.submit(slides.embed_document, doc_id, user_id=user_id)


def shutdown() -> None:
    course_pool.shutdown()
    document_pool.shutdown()


def ingest_lecture(entry_id: str, *, user_id: str) -> int:
    """Chunk and embed one lecture; returns the number of chunks stored."""
    captions = db.lecture_captions(entry_id, user_id=user_id)
    if captions is None:
        return 0
    digest = db.captions_hash(captions)
    cues, dropped = parse_srt_with_stats(captions)
    if dropped:
        log.warning("lecture %s: %d malformed caption blocks dropped", entry_id, dropped)
    if not cues:
        log.warning("lecture %s: captions have no cues; stored with 0 chunks", entry_id)
    chunks = chunk_cues(cues)
    # No database transaction is open while the (slow) embedding runs.
    vectors = embeddings.embed([c.text for c in chunks])
    if len(vectors) != len(chunks) or any(len(v) != settings.embedding_dim for v in vectors):
        raise EmbeddingDimensionError
    # One transaction, one batched INSERT for all the lecture's chunks.
    db.replace_chunks(entry_id, digest, chunks, vectors, user_id=user_id)
    return len(chunks)


def ingest_course(course_id: str, *, user_id: str) -> None:
    """Chunk every lecture of the course that is due, then recompute `indexed`. Logs one
    `embeddings course=...` line with what the embedding API was used for (numbers only)."""
    started = time.monotonic()
    lectures = chunks_stored = 0
    try:
        with embeddings.track() as tally:
            for entry_id in db.due_lecture_ids(course_id, user_id=user_id):
                try:
                    chunks_stored += ingest_lecture(entry_id, user_id=user_id)
                    lectures += 1
                except embeddings.ModelLoadError as exc:
                    # The next lecture would fail the same way. Stop; they stay due for the next
                    # sync.
                    log.error("ingestion stopped: embeddings unavailable (%s)", exc.cause)
                    break
                except Exception as exc:
                    log.error("ingestion of lecture %s failed: %s", entry_id, type(exc).__name__)
        db.refresh_indexed(course_id, user_id=user_id)
        if tally.requests:
            log.info(
                "embeddings course=%s lectures=%d chunks=%d requests=%d tokens=%d "
                "cost_usd=%.4f seconds=%.1f",
                course_id,
                lectures,
                chunks_stored,
                tally.requests,
                tally.tokens,
                tally.cost_usd,
                time.monotonic() - started,
            )
    except Exception as exc:
        log.error("ingestion of course %s failed: %s", course_id, type(exc).__name__)
