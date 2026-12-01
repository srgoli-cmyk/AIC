"""The one-time re-embedding of chunks and document chunks that have no vector (after the move to
halfvec(1536)). Postgres is needed; the embedding API is the fake one from conftest."""

import json
import logging
import re
import threading
from pathlib import Path

import httpx
import pytest
from conftest import fake_vector
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import backfill, chunking, db
from app.main import app

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = json.loads((ROOT / "contracts/fixtures/sync_sample.json").read_text())
CID = "canvas-999999"
UID = db.LOCAL_USER_ID
real_start = backfill.start  # conftest replaces backfill.start in every test
client = TestClient(app)


def _query(sql, params=None):
    with db.engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(sql), params or {}).all()]


def _exec(sql, params=None):
    with db.engine.begin() as conn:
        conn.execute(text(sql), params or {})


def _null_embeddings() -> int:
    return _query(
        "SELECT (SELECT count(*) FROM chunks WHERE embedding IS NULL)"
        " + (SELECT count(*) FROM doc_chunks WHERE embedding IS NULL)"
    )[0][0]


def _add_document(user_id=UID, course_id=CID, doc_id="canvas-file-7", pages=3):
    _exec(
        "INSERT INTO documents (user_id, doc_id, course_id, source, name, url, version,"
        " content_hash, pages, synced_at) VALUES (:u, :d, :c, 'canvas', 'a.pdf', 'https://x',"
        " 'v1', 'h', :p, now())",
        {"u": user_id, "d": doc_id, "c": course_id, "p": pages},
    )
    for page in range(1, pages + 1):
        _exec(
            "INSERT INTO doc_chunks (user_id, doc_id, page, text) VALUES (:u, :d, :p, :t)",
            {"u": user_id, "d": doc_id, "p": page, "t": f"slide text {doc_id} {page}"},
        )


@pytest.fixture
def old_data():
    """A synced, indexed course, then put back the way the schema conversion leaves it: no
    vectors, lectures carrying the hash made before OpenRouter embeddings, course not indexed."""
    assert client.post("/sync", json=SAMPLE).status_code == 200
    _add_document()
    _exec("UPDATE chunks SET embedding = NULL")
    legacy = f"{chunking.CHUNKER_VERSION}\n{db.LEGACY_EMBEDDING_MODEL}\n"
    _exec(
        "UPDATE lectures SET chunked_hash ="
        " encode(sha256(convert_to(CAST(:p AS text) || captions_srt, 'UTF8')), 'hex')",
        {"p": legacy},
    )
    _exec("UPDATE courses SET indexed = false")
    assert _null_embeddings() > 0
    assert len(db.due_lecture_ids(CID, user_id=UID)) == 2


def _indexed() -> bool:
    return _query("SELECT indexed FROM courses WHERE course_id = :c", {"c": CID})[0][0]


def test_fills_every_null_and_logs_numbers_only(old_data, fake_model, caplog):
    fake_model.calls.clear()
    fake_model.texts.clear()
    with caplog.at_level(logging.INFO, logger="aic"):
        assert backfill.run() is True
    assert _null_embeddings() == 0
    sent = set(fake_model.texts)
    assert any(t.startswith("slide text") for t in sent) and len(sent) > 3
    row = _query("SELECT text, embedding FROM chunks ORDER BY id LIMIT 1")[0]
    assert row[1] is not None and len(json.loads(row[1])) == 1536
    lines = [r.getMessage() for r in caplog.records if "embeddings backfill" in r.getMessage()]
    assert len(lines) == 1
    assert re.fullmatch(
        rf"embeddings backfill course={CID} rows=\d+ lectures=2 requests=\d+ tokens=\d+ "
        r"cost_usd=\d+\.\d{4} seconds=\d+\.\d",
        lines[0],
    ), lines[0]
    assert "slide text" not in caplog.text


def test_lectures_with_the_old_hash_become_current_so_the_course_is_indexed_again(old_data):
    assert _indexed() is False
    backfill.run()
    assert db.due_lecture_ids(CID, user_id=UID) == []  # not embedded a second time by a sync
    assert _indexed() is True


def test_a_lecture_whose_captions_changed_stays_due(old_data):
    _exec(
        "UPDATE lectures SET captions_srt = captions_srt || ' changed' WHERE entry_id = :e",
        {"e": SAMPLE["lectures"][0]["entry_id"]},
    )
    backfill.run()
    assert db.due_lecture_ids(CID, user_id=UID) == [SAMPLE["lectures"][0]["entry_id"]]
    assert _indexed() is False


def test_the_course_stays_not_indexed_while_a_lecture_still_has_no_vectors(old_data, fake_model):
    fake_model.handler = lambda request, body: httpx.Response(402)  # the API refuses everything
    backfill.run()
    assert _null_embeddings() > 0
    assert _indexed() is False
    assert len(db.due_lecture_ids(CID, user_id=UID)) == 2


def test_ask_style_search_skips_chunks_without_vectors(old_data):
    query = fake_vector("anything")
    assert db.search_chunks(CID, query, 5, user_id=UID) == []
    backfill.run()
    assert db.search_chunks(CID, query, 5, user_id=UID) != []


def test_it_resumes_from_the_nulls_after_a_failure(old_data, fake_model, monkeypatch, caplog):
    monkeypatch.setattr(backfill, "ROWS_PER_ROUND", 2)
    healthy = fake_model.handler
    served = []

    def flaky(request, body):
        if len(served) >= 1:  # the second request onwards fails for good
            return httpx.Response(401, text="BODY-SECRET")
        served.append(1)
        return healthy and healthy(request, body)

    fake_model.handler = flaky
    with caplog.at_level(logging.ERROR, logger="aic"):
        backfill.run()
    assert "embedding backfill stopped: embeddings unavailable (HTTP401)" in caplog.text
    assert "BODY-SECRET" not in caplog.text
    left = _null_embeddings()
    assert 0 < left  # some rows were stored, not all

    fake_model.handler = None
    fake_model.texts.clear()
    backfill.run()  # a "restart": nothing but the NULLs says where to continue
    assert _null_embeddings() == 0
    assert len(fake_model.texts) == left  # only what was still missing is embedded again


def test_every_students_data_is_filled(old_data):
    _exec(
        "INSERT INTO users (id, google_sub, email, name, created_at, last_login_at)"
        " VALUES ('usr_b', 'sub_b', 'b@ucsd.edu', 'B', now(), now())"
    )
    _exec(
        "INSERT INTO courses (user_id, course_id, canvas_course_id, code, name, synced_at)"
        " VALUES ('usr_b', 'canvas-5', 5, 'X', 'X', now())"
    )
    _add_document(user_id="usr_b", course_id="canvas-5", doc_id="canvas-file-9", pages=2)
    backfill.run()
    assert _null_embeddings() == 0
    assert _query("SELECT count(*) FROM doc_chunks WHERE user_id = 'usr_b'") == [(2,)]


def test_a_second_run_with_nothing_to_do_sends_nothing_and_logs_nothing(
    old_data, fake_model, caplog
):
    backfill.run()
    fake_model.calls.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="aic"):
        backfill.run()
    assert fake_model.calls == []
    assert "backfill" not in caplog.text


def test_only_one_run_at_a_time(old_data, fake_model):
    entered = threading.Event()
    release = threading.Event()

    def blocking(request, body):
        entered.set()
        assert release.wait(timeout=10)

    fake_model.handler = blocking
    first = threading.Thread(target=backfill.run)
    first.start()
    assert entered.wait(timeout=10)
    try:
        assert backfill.run() is False  # refused at once, nothing done
        assert real_start() is False  # start() does not launch a second thread either
    finally:
        release.set()
        first.join(timeout=20)
    assert _null_embeddings() == 0
    assert backfill.run() is True  # the lock was released


def test_start_runs_in_a_daemon_thread_and_returns_at_once(old_data, monkeypatch):
    threads = []
    original = threading.Thread

    class Spy(original):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            threads.append(self)

    monkeypatch.setattr(backfill.threading, "Thread", Spy)
    assert real_start() is True
    (thread,) = threads
    assert thread.daemon is True
    thread.join(timeout=20)
    assert _null_embeddings() == 0


def test_a_stopped_run_does_nothing(old_data, fake_model):
    fake_model.calls.clear()  # the setup's own sync embedded the lectures once
    backfill.stop_event.set()
    try:
        backfill.run()
    finally:
        backfill.stop_event.clear()
    assert fake_model.calls == []
    assert _null_embeddings() > 0
