"""Startup checks that embeddings can be used (a key is set); a failure never stops the app."""

import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import answer, backfill, embeddings
from app.main import app

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = json.loads((ROOT / "contracts/fixtures/sync_sample.json").read_text())
LEAK = "MODEL-ERROR-TEXT"  # must never reach the log


def _no_key(monkeypatch):
    monkeypatch.setattr(embeddings, "settings", replace(embeddings.settings, openrouter_api_key=""))


def test_lifespan_calls_warm_up_and_then_starts_the_backfill(monkeypatch):
    calls = []
    monkeypatch.setattr(embeddings, "warm_up", lambda: calls.append("warm_up"))
    monkeypatch.setattr(backfill, "start", lambda: calls.append("backfill") or True)
    with TestClient(app) as c:
        assert calls == ["warm_up", "backfill"]
        assert c.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("error", [embeddings.ModelLoadError("NoApiKey"), RuntimeError(LEAK)])
def test_failed_warm_up_is_logged_by_type_and_the_app_starts_without_a_backfill(
    monkeypatch, caplog, error
):
    def failing():
        raise error

    started = []
    monkeypatch.setattr(embeddings, "warm_up", failing)
    monkeypatch.setattr(backfill, "start", lambda: started.append(1))
    with caplog.at_level(logging.DEBUG, logger="aic"), TestClient(app) as c:
        assert c.get("/health").json() == {"status": "ok"}
    assert "warm-up failed" in caplog.text
    assert LEAK not in caplog.text
    assert started == []


def test_warm_up_passes_with_a_key_and_makes_no_request(fake_model):
    embeddings.warm_up()
    assert fake_model.calls == []


def test_warm_up_without_a_key_raises_and_logs_once(monkeypatch, caplog):
    _no_key(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="aic"):
        for _ in range(3):
            with pytest.raises(embeddings.ModelLoadError) as raised:
                embeddings.warm_up()
    assert raised.value.cause == "NoApiKey"
    assert caplog.text.count("OPENROUTER_API_KEY is not set") == 1


def test_a_wrong_embedding_dim_makes_embeddings_unavailable(monkeypatch, fake_model):
    monkeypatch.setattr(embeddings, "settings", replace(embeddings.settings, embedding_dim=384))
    with pytest.raises(embeddings.ModelLoadError) as raised:
        embeddings.embed(["x"])
    assert raised.value.cause == "DimensionMismatch"
    assert fake_model.calls == []


def test_embed_query_raises_without_a_key_and_sends_nothing(monkeypatch, fake_model):
    _no_key(monkeypatch)
    with pytest.raises(embeddings.ModelLoadError):
        embeddings.embed_query("anything?")
    assert fake_model.calls == []


@pytest.mark.integration
def test_ask_is_503_without_an_embeddings_key(monkeypatch):
    cid = "canvas-999999"
    TestClient(app).post("/sync", json=SAMPLE)  # indexed through the fake API
    monkeypatch.setattr(answer, "settings", replace(answer.settings, openrouter_api_key="sk-fake"))
    _no_key(monkeypatch)
    with TestClient(app) as c:
        r = c.post("/ask", json={"course_id": cid, "question": "anything?"})
    assert r.status_code == 503
    assert r.json() == {"detail": "search service unavailable"}
