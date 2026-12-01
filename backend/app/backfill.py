"""One-time re-embedding of old data, in the background.

db/init.sql turns the embedding columns into halfvec(1536) and sets every old vector to NULL (the
384-dimensional vectors of the old local model are useless). This job finds the chunks and
document chunks without a vector, for any student, and embeds them through the same capped client
as ingestion. It never blocks startup or /ask, writes in batches, and resumes after a restart
because "still NULL" is the only state it needs. It does nothing once everything has a vector.

Logs numbers and ids only.
"""

import logging
import threading
import time

from . import db, embeddings

log = logging.getLogger("aic")

# Rows read and written at a time: three full embedding requests (embeddings.BATCH_TEXTS each).
ROWS_PER_ROUND = 288
KINDS = ("chunks", "doc_chunks")

_running = threading.Lock()  # held while a run is in progress: one run at a time
stop_event = threading.Event()  # set at shutdown (and by tests) to end a run early


def start() -> bool:
    """Start a run in a daemon thread (so it never holds up shutdown). False if a run is already
    in progress."""
    if _running.locked():
        return False
    stop_event.clear()
    threading.Thread(target=run, name="backfill", daemon=True).start()
    return True


def run() -> bool:
    """Embed everything that has no vector yet; returns False without doing anything if another
    run is in progress. Never raises."""
    if not _running.acquire(blocking=False):
        return False
    try:
        for user_id, course_id in db.courses_to_backfill():
            if stop_event.is_set():
                break
            _backfill_course(course_id, user_id=user_id)
    except embeddings.ModelLoadError as exc:
        # The same failure would hit every course. Stop; the next start resumes from the NULLs.
        log.error("embedding backfill stopped: embeddings unavailable (%s)", exc.cause)
    except Exception as exc:
        log.error("embedding backfill failed: %s", type(exc).__name__)
    finally:
        _running.release()
    return True


def _backfill_course(course_id: str, *, user_id: str) -> None:
    started = time.monotonic()
    rows_done = 0
    with embeddings.track() as tally:
        for kind in KINDS:
            last_id = 0  # ids only go up, so a row that could not be stored is not retried here
            while not stop_event.is_set():
                rows = db.rows_without_embedding(
                    kind, course_id, last_id, ROWS_PER_ROUND, user_id=user_id
                )
                if not rows:
                    break
                vectors = embeddings.embed([text for _, text in rows])
                db.set_embeddings(kind, [(i, v) for (i, _), v in zip(rows, vectors, strict=True)])
                last_id = rows[-1][0]
                rows_done += len(rows)
    # Lectures whose chunks all have vectors again are current; then `indexed` follows.
    adopted = db.adopt_legacy_hashes(course_id, user_id=user_id)
    if adopted:
        db.refresh_indexed(course_id, user_id=user_id)
    if tally.requests or adopted:
        log.info(
            "embeddings backfill course=%s rows=%d lectures=%d requests=%d tokens=%d "
            "cost_usd=%.4f seconds=%.1f",
            course_id,
            rows_done,
            adopted,
            tally.requests,
            tally.tokens,
            tally.cost_usd,
            time.monotonic() - started,
        )
