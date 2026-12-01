"""Background indexing runs in bounded worker pools, so many syncs cannot starve /ask. Also the
per-course usage log line and the batching of database writes. (conftest runs jobs inline in every
other test; these tests use pools of their own.)"""

import json
import logging
import re
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text

from app import chunking, db, embeddings, ingest
from app.main import app

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = json.loads((ROOT / "contracts/fixtures/sync_sample.json").read_text())
CID = "canvas-999999"
client = TestClient(app)


def test_the_pools_have_the_documented_sizes():
    assert ingest.MAX_COURSE_WORKERS == 4
    assert ingest.course_pool.workers == 4
    assert ingest.document_pool.workers == 2


def test_a_pool_runs_at_most_its_worker_count_and_submit_returns_at_once():
    pool = ingest.WorkerPool(3, "test")
    state = {"now": 0, "max": 0, "done": 0}
    lock = threading.Lock()
    release = threading.Event()

    def job():
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        release.wait(timeout=10)
        with lock:
            state["now"] -= 1
            state["done"] += 1

    started = time.monotonic()
    for _ in range(12):
        pool.submit(job)
    assert time.monotonic() - started < 1.0  # nothing waited for a job
    time.sleep(0.2)
    with lock:
        assert state["now"] == 3  # the other nine are queued
    release.set()
    deadline = time.monotonic() + 10
    while state["done"] < 12 and time.monotonic() < deadline:
        time.sleep(0.02)
    pool.shutdown()
    assert state["done"] == 12 and state["max"] == 3


def test_shutdown_drops_queued_jobs():
    pool = ingest.WorkerPool(1, "test")
    release = threading.Event()
    ran = []
    pool.submit(release.wait, 10)
    for i in range(5):
        pool.submit(ran.append, i)
    pool.shutdown()
    release.set()
    time.sleep(0.2)
    assert ran == []


def test_twenty_syncs_run_four_courses_at_a_time_and_all_finish(monkeypatch):
    pool = ingest.WorkerPool(4, "test")
    monkeypatch.setattr(ingest, "course_pool", pool)
    state = {"now": 0, "max": 0, "ran": []}
    lock = threading.Lock()

    def fake_ingest_course(course_id, *, user_id):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.05)
        with lock:
            state["now"] -= 1
            state["ran"].append(course_id)

    monkeypatch.setattr(ingest, "ingest_course", fake_ingest_course)
    for i in range(20):
        ingest.submit_course(f"canvas-{i}", user_id="usr_a")
    deadline = time.monotonic() + 10
    while len(state["ran"]) < 20 and time.monotonic() < deadline:
        time.sleep(0.02)
    pool.shutdown()
    assert sorted(state["ran"]) == sorted(f"canvas-{i}" for i in range(20))
    assert state["max"] == 4


def test_a_course_already_waiting_is_not_queued_twice_but_a_running_one_is(monkeypatch):
    jobs = []

    class Collect:  # a pool that keeps jobs instead of running them
        def submit(self, fn, *args, **kwargs):
            jobs.append((fn, args, kwargs))

    monkeypatch.setattr(ingest, "course_pool", Collect())
    ran = []
    monkeypatch.setattr(ingest, "ingest_course", lambda c, *, user_id: ran.append((user_id, c)))
    ingest.submit_course("canvas-1", user_id="usr_a")
    ingest.submit_course("canvas-1", user_id="usr_a")  # waiting already
    ingest.submit_course("canvas-1", user_id="usr_b")  # another student's course
    assert len(jobs) == 2
    fn, args, kwargs = jobs[0]
    fn(*args, **kwargs)  # it starts (no longer waiting)
    assert ran == [("usr_a", "canvas-1")]
    ingest.submit_course("canvas-1", user_id="usr_a")  # a new lecture may have arrived: queue again
    assert len(jobs) == 3
    for fn, args, kwargs in jobs[1:]:  # leave no state behind
        fn(*args, **kwargs)


def test_twenty_courses_indexing_do_not_slow_a_question(monkeypatch, fake_model):
    """Twenty courses of embedding work in the pool; a question still takes one quick round trip,
    and the ingestion requests in flight never pass the process-wide cap of 8."""
    pool = ingest.WorkerPool(4, "test")
    monkeypatch.setattr(ingest, "course_pool", pool)
    state = {"now": 0, "max": 0}
    lock = threading.Lock()

    def handler(request, body):
        if body["input"] == ["the question"]:
            return None
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.1)
        with lock:
            state["now"] -= 1

    fake_model.handler = handler
    finished = []

    def fake_ingest_course(course_id, *, user_id):
        embeddings.embed([f"{course_id} {i}" for i in range(96 * 3)])
        finished.append(course_id)

    monkeypatch.setattr(ingest, "ingest_course", fake_ingest_course)
    for i in range(20):
        ingest.submit_course(f"canvas-{i}", user_id="usr_a")
    time.sleep(0.3)  # the pool is busy and the API slots are full
    assert len(finished) < 20
    started = time.monotonic()
    embeddings.embed_query("the question")
    assert time.monotonic() - started < 0.5
    deadline = time.monotonic() + 30
    while len(finished) < 20 and time.monotonic() < deadline:
        time.sleep(0.05)
    pool.shutdown()
    assert len(finished) == 20
    assert state["max"] == embeddings.MAX_INGEST_IN_FLIGHT == 8


# --- the usage log line and batched writes (these need Postgres) ---


@pytest.mark.integration
def test_one_info_line_per_course_with_numbers_only(caplog):
    with caplog.at_level(logging.INFO, logger="aic"):
        assert client.post("/sync", json=SAMPLE).status_code == 200
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("embeddings ")]
    assert len(lines) == 1
    assert re.fullmatch(
        rf"embeddings course={CID} lectures=2 chunks=3 requests=\d+ tokens=\d+ "
        r"cost_usd=\d+\.\d{4} seconds=\d+\.\d",
        lines[0],
    ), lines[0]
    assert "derivative" not in caplog.text


@pytest.mark.integration
def test_no_usage_line_when_nothing_was_due(caplog):
    client.post("/sync", json=SAMPLE)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="aic"):
        client.post("/sync", json=SAMPLE)  # unchanged: nothing to embed
    assert not [r for r in caplog.records if r.getMessage().startswith("embeddings ")]


@pytest.mark.integration
def test_a_lectures_chunks_are_written_with_one_insert(fake_model):
    inserts = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO chunks"):
            inserts.append(executemany)

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        client.post("/sync", json=SAMPLE)
    finally:
        event.remove(db.engine, "before_cursor_execute", count)
    assert len(inserts) == 2  # two lectures, three chunks in all: one statement per lecture


@pytest.mark.integration
def test_the_bulk_embedding_update_is_one_statement(fake_model):
    client.post("/sync", json=SAMPLE)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE chunks SET embedding = NULL"))
    rows = db.rows_without_embedding("chunks", CID, 0, 100, user_id=db.LOCAL_USER_ID)
    assert len(rows) == 3
    statements = []

    def count(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE chunks"):
            statements.append(executemany)

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        db.set_embeddings("chunks", [(i, [1.0] + [0.0] * 1535) for i, _ in rows])
    finally:
        event.remove(db.engine, "before_cursor_execute", count)
    assert len(statements) == 1
    assert db.rows_without_embedding("chunks", CID, 0, 100, user_id=db.LOCAL_USER_ID) == []


# --- the re-index hash covers the model and the dimension ---


def test_the_hash_changes_with_the_model_and_the_dimension(monkeypatch):
    base = db.captions_hash("same captions")
    monkeypatch.setattr(db, "settings", replace(db.settings, embedding_model="other/model"))
    assert db.captions_hash("same captions") != base
    monkeypatch.setattr(db, "settings", replace(db.settings, embedding_dim=1024))
    other_dim = db.captions_hash("same captions")
    assert other_dim != base
    monkeypatch.undo()
    assert db.captions_hash("same captions") == base
    assert chunking.CHUNKER_VERSION  # the third ingredient is covered in test_ingest.py
