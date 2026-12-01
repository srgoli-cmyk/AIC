"""The OpenRouter embeddings client: batching, retries, normalization, limits and usage. No network:
conftest's `fake_model` fixture puts a fake API behind the real client code."""

import logging
import threading
import time
from dataclasses import replace

import httpx
import pytest
from conftest import fake_vector

from app import embeddings


def _ok(body, vectors=None, usage=None):
    """A 200 answer for a request body; `vectors` default to the fake ones."""
    vectors = vectors or [fake_vector(t) for t in body["input"]]
    data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    payload = {"data": data}
    if usage is not None:
        payload["usage"] = usage
    return httpx.Response(200, json=payload)


@pytest.fixture
def sleeps(monkeypatch):
    waited = []
    monkeypatch.setattr(embeddings, "_sleep", waited.append)
    return waited


# --- the request ---


def test_request_body_headers_and_url(fake_model):
    embeddings.embed(["alpha"])
    n, body = fake_model.calls[0]
    assert n == 1
    assert body == {
        "model": "openai/text-embedding-3-small",
        "input": ["alpha"],
        "dimensions": 1536,
        "usage": {"include": True},
    }
    assert fake_model.headers[0]["authorization"] == "Bearer test-key"


def test_the_url_comes_from_the_base_url_setting(monkeypatch, fake_model):
    seen = []

    def handler(request, body):
        seen.append(str(request.url))

    fake_model.handler = handler
    monkeypatch.setattr(
        embeddings,
        "settings",
        replace(embeddings.settings, openrouter_base_url="http://127.0.0.1:9999/api/v1"),
    )
    embeddings.embed(["a"])
    assert seen == ["http://127.0.0.1:9999/api/v1/embeddings"]


def test_embed_of_nothing_sends_nothing(fake_model):
    assert embeddings.embed([]) == []
    assert fake_model.calls == []


def test_query_has_no_prefix(fake_model):
    vector = embeddings.embed_query("what is a derivative?")
    assert fake_model.texts == ["what is a derivative?"]
    assert vector == fake_vector("what is a derivative?")


# --- batching ---


def test_batches_hold_at_most_96_texts_and_keep_order_across_parallel_requests(fake_model):
    texts = [f"text {i}" for i in range(250)]

    def handler(request, body):
        if body["input"][0] == "text 0":  # the first batch answers last
            time.sleep(0.15)

    fake_model.handler = handler
    vectors = embeddings.embed(texts)
    assert sorted(n for n, _ in fake_model.calls) == [58, 96, 96]
    assert vectors == [fake_vector(t) for t in texts]


def test_a_batch_also_closes_before_250k_characters(fake_model):
    big = "x" * 100_000
    embeddings.embed([big + "1", big + "2", big + "3"])
    assert sorted(n for n, _ in fake_model.calls) == [1, 2]


def test_one_text_over_the_character_cap_travels_alone(fake_model):
    embeddings.embed(["a", "y" * 300_000, "b"])
    assert sorted(n for n, _ in fake_model.calls) == [1, 1, 1]


def test_vectors_are_matched_by_index_not_by_position_in_the_answer(fake_model):
    def handler(request, body):
        data = [{"index": i, "embedding": fake_vector(t)} for i, t in enumerate(body["input"])]
        return httpx.Response(200, json={"data": list(reversed(data))})

    fake_model.handler = handler
    assert embeddings.embed(["a", "b", "c"]) == [fake_vector(t) for t in "abc"]


# --- retries ---


def test_429_then_200_is_retried_after_a_backoff(fake_model, sleeps):
    answers = [httpx.Response(429, text="slow down")]

    def handler(request, body):
        return answers.pop(0) if answers else None

    fake_model.handler = handler
    assert embeddings.embed(["a"]) == [fake_vector("a")]
    assert len(fake_model.calls) == 2
    assert len(sleeps) == 1 and 0.5 <= sleeps[0] <= 1.0  # first wait: 1 s with jitter


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_errors_are_retried(fake_model, sleeps, status):
    answers = [httpx.Response(status)]
    fake_model.handler = lambda request, body: answers.pop(0) if answers else None
    assert embeddings.embed(["a"]) == [fake_vector("a")]
    assert len(fake_model.calls) == 2


def test_retry_after_is_honoured_and_capped_at_30_seconds(fake_model, sleeps):
    answers = [
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(503, headers={"Retry-After": "120"}),
    ]
    fake_model.handler = lambda request, body: answers.pop(0) if answers else None
    embeddings.embed(["a"])
    assert sleeps == [7.0, 30.0]


def test_an_unusable_retry_after_falls_back_to_the_backoff(fake_model, sleeps):
    answers = [httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})]
    fake_model.handler = lambda request, body: answers.pop(0) if answers else None
    embeddings.embed(["a"])
    assert len(sleeps) == 1 and 0.5 <= sleeps[0] <= 1.0


def test_timeouts_and_connection_errors_are_retried(fake_model, sleeps):
    errors = [httpx.ReadTimeout("t"), httpx.ConnectError("c")]

    def handler(request, body):
        if errors:
            raise errors.pop(0)

    fake_model.handler = handler
    assert embeddings.embed(["a"]) == [fake_vector("a")]
    assert len(fake_model.calls) == 3 and len(sleeps) == 2


@pytest.mark.parametrize("status", [400, 401, 402, 403])
def test_client_errors_fail_at_once_without_a_retry_or_a_leak(fake_model, sleeps, status, caplog):
    fake_model.handler = lambda request, body: httpx.Response(status, text="BODY-SECRET")
    with caplog.at_level(logging.DEBUG), pytest.raises(embeddings.ModelLoadError) as raised:
        embeddings.embed(["TEXT-SECRET"])
    assert raised.value.cause == f"HTTP{status}"
    assert len(fake_model.calls) == 1 and sleeps == []
    assert "BODY-SECRET" not in caplog.text + str(raised.value)
    assert "TEXT-SECRET" not in caplog.text + str(raised.value)


def test_gives_up_after_five_attempts_with_growing_waits(fake_model, sleeps, caplog):
    fake_model.handler = lambda request, body: httpx.Response(503, text="BODY-SECRET")
    with caplog.at_level(logging.DEBUG), pytest.raises(embeddings.ModelLoadError) as raised:
        embeddings.embed(["a"])
    assert raised.value.cause == "HTTP503"
    assert len(fake_model.calls) == 5
    assert len(sleeps) == 4  # no wait after the last attempt
    for i, wait in enumerate(sleeps):
        assert 0.5 * 2**i <= wait <= 2**i  # 1, 2, 4, 8 seconds, each with jitter
    assert "embeddings request failed after 5 attempts (HTTP503)" in caplog.text
    assert "BODY-SECRET" not in caplog.text


def test_a_200_with_an_error_body_is_retried_by_its_code(fake_model, sleeps):
    answers = [httpx.Response(200, json={"error": {"code": 429, "message": "rate limited"}})]
    fake_model.handler = lambda request, body: answers.pop(0) if answers else None
    assert embeddings.embed(["a"]) == [fake_vector("a")]
    assert len(fake_model.calls) == 2


def test_a_slot_is_not_held_while_waiting_to_retry(monkeypatch, fake_model):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(embeddings, "_ingest_slots", slots)
    free_during_wait = []

    def sleep(_seconds):
        free_during_wait.append(slots.acquire(blocking=False))
        slots.release()  # give it back, or the retry would wait for it forever

    monkeypatch.setattr(embeddings, "_sleep", sleep)
    answers = [httpx.Response(429)]
    fake_model.handler = lambda request, body: answers.pop(0) if answers else None
    embeddings.embed(["a"])
    assert free_during_wait == [True]  # the slot was free while sleeping


# --- what comes back ---


def test_vectors_are_l2_normalized(fake_model):
    fake_model.handler = lambda request, body: _ok(
        body, [[3.0, 4.0] + [0.0] * (embeddings.settings.embedding_dim - 2)]
    )
    (vector,) = embeddings.embed(["a"])
    assert vector[:2] == pytest.approx([0.6, 0.8])
    assert sum(x * x for x in vector) == pytest.approx(1.0)


def test_a_zero_vector_is_refused(fake_model):
    fake_model.handler = lambda request, body: _ok(
        body, [[0.0] * embeddings.settings.embedding_dim]
    )
    with pytest.raises(embeddings.EmbeddingResponseError):
        embeddings.embed(["a"])


def test_wrong_dimension_is_refused_without_retrying(fake_model, sleeps):
    fake_model.handler = lambda request, body: _ok(body, [[1.0, 0.0, 0.0] for _ in body["input"]])
    with pytest.raises(embeddings.EmbeddingResponseError) as raised:
        embeddings.embed(["a", "b"])
    assert raised.value.cause == "WrongDimension"
    assert len(fake_model.calls) == 1


def test_wrong_count_is_refused(fake_model):
    fake_model.handler = lambda request, body: _ok(body, [fake_vector("a")])
    with pytest.raises(embeddings.EmbeddingResponseError) as raised:
        embeddings.embed(["a", "b"])
    assert raised.value.cause == "WrongCount"


@pytest.mark.parametrize(
    "response", [httpx.Response(200, text="not json"), httpx.Response(200, json={})]
)
def test_garbage_answers_are_refused(fake_model, response):
    fake_model.handler = lambda request, body: response
    with pytest.raises(embeddings.ModelLoadError) as raised:
        embeddings.embed(["a"])
    assert raised.value.cause == "BadResponse"


# --- limits ---


def _track_concurrency(fake_model, hold=0.05):
    state = {"now": 0, "max": 0}
    lock = threading.Lock()

    def handler(request, body):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(hold)
        with lock:
            state["now"] -= 1

    fake_model.handler = handler
    return state


def test_one_call_runs_three_batches_at_a_time(fake_model):
    state = _track_concurrency(fake_model)
    embeddings.embed([f"t{i}" for i in range(96 * 8)])
    assert len(fake_model.calls) == 8
    assert state["max"] == embeddings.BATCHES_PER_CALL == 3


def test_process_wide_cap_on_requests_in_flight(monkeypatch, fake_model):
    assert embeddings.MAX_INGEST_IN_FLIGHT == 8 and embeddings.MAX_QUERY_IN_FLIGHT == 4
    monkeypatch.setattr(embeddings, "_ingest_slots", threading.BoundedSemaphore(4))
    state = _track_concurrency(fake_model)
    # Five callers, each with 3 parallel batches: 15 would run without the cap.
    callers = [
        threading.Thread(target=embeddings.embed, args=([f"{n}-{i}" for i in range(96 * 3)],))
        for n in range(5)
    ]
    for t in callers:
        t.start()
    for t in callers:
        t.join()
    assert len(fake_model.calls) == 15
    assert state["max"] == 4


def test_a_question_does_not_wait_behind_ingestion(monkeypatch, fake_model):
    ingest_slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(embeddings, "_ingest_slots", ingest_slots)
    ingest_slots.acquire()
    ingest_slots.acquire()  # ingestion has every slot
    done = []
    worker = threading.Thread(target=lambda: done.append(embeddings.embed_query("q")))
    worker.start()
    worker.join(timeout=5)
    assert done == [fake_vector("q")]


def test_query_slots_are_capped_too(monkeypatch, fake_model):
    monkeypatch.setattr(embeddings, "_query_slots", threading.BoundedSemaphore(2))
    state = _track_concurrency(fake_model)
    callers = [threading.Thread(target=embeddings.embed_query, args=(f"q{i}",)) for i in range(6)]
    for t in callers:
        t.start()
    for t in callers:
        t.join()
    assert state["max"] == 2


# --- usage and cost ---


def test_usage_adds_up_tokens_requests_and_reported_cost(fake_model):
    usages = iter(
        [
            {"prompt_tokens": 100, "cost": 0.000002},
            {"prompt_tokens": 50, "cost": 0.000001},
        ]
    )
    fake_model.handler = lambda request, body: _ok(body, usage=next(usages))
    with embeddings.track() as tally:
        embeddings.embed([f"t{i}" for i in range(100)])  # two batches
    assert (tally.requests, tally.tokens) == (2, 150)
    assert tally.cost_usd == pytest.approx(0.000003)


def test_cost_is_estimated_from_tokens_when_the_api_reports_none(monkeypatch, fake_model):
    monkeypatch.setattr(
        embeddings, "settings", replace(embeddings.settings, embedding_price_per_mtok=0.5)
    )
    fake_model.handler = lambda request, body: _ok(body, usage={"prompt_tokens": 2_000_000})
    with embeddings.track() as tally:
        embeddings.embed(["a"])
    assert tally.cost_usd == pytest.approx(1.0)


def test_the_default_price_is_two_cents_per_million_tokens():
    assert embeddings.settings.embedding_price_per_mtok == 0.02


def test_nothing_is_counted_outside_a_track_block(fake_model):
    embeddings.embed(["a"])
    with embeddings.track() as tally:
        pass
    assert tally.requests == 0


def test_the_tally_follows_the_batches_into_worker_threads(fake_model):
    with embeddings.track() as tally:
        embeddings.embed([f"t{i}" for i in range(96 * 3)])
    assert tally.requests == 3
