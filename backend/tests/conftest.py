"""Test setup. Tests never touch the dev database: DATABASE_URL is pointed at a `*_test`
database before the app is imported (settings are read at import time)."""

import json
import os
import threading
from dataclasses import replace

import dbtools
import httpx
import netguard
import pytest
from sqlalchemy import text as sa_text
from sqlalchemy.exc import InterfaceError, OperationalError

MAIN_URL, TEST_URL = dbtools.resolve_urls()
os.environ["DATABASE_URL"] = TEST_URL  # must happen before any `import app...`
# An existing variable (even an empty one) wins over .env, so no real key is ever loaded in tests.
os.environ["OPENROUTER_API_KEY"] = ""
# Same for the embedding and endpoint settings: a developer's .env must not change what tests see.
for _name in (
    "EMBEDDING_MODEL",
    "EMBEDDING_DIM",
    "EMBEDDING_PRICE_PER_MTOK",
    "OPENROUTER_BASE_URL",
):
    os.environ[_name] = ""  # empty means "the default"
# TestClient sends `Host: testserver`; allow it in tests only. The production default
# (localhost, 127.0.0.1) is checked in test_config_defaults.py and test_trusted_host.py.
os.environ["ALLOWED_HOSTS"] = "localhost,127.0.0.1,testserver"
# Cap libpq connection timeout in tests so unreachable mock hosts (127.0.0.1:1) fail fast on Windows
os.environ.setdefault("PGCONNECT_TIMEOUT", "2")

from app import db  # noqa: E402
from app.config import settings  # noqa: E402

# Explicit raise (not assert): survives `python -O`, and a failing assert would print `settings`.
if not dbtools.db_name(settings.database_url).endswith("_test"):
    raise SystemExit("test database name must end in _test")


def _prepare_test_database() -> None:
    """Create the test database if needed and apply the schema. Raises OperationalError or
    InterfaceError when Postgres is unreachable."""
    try:
        db.apply_schema()
    except (OperationalError, InterfaceError):
        # Probably the test database does not exist yet; try to create it.
        dbtools.create_database_if_missing(MAIN_URL, TEST_URL)
        db.apply_schema()


def pytest_sessionstart(session):
    """Prepare the database before any test runs. Without this, a test that is not marked
    `integration` but still calls the database (test_ask.py) fails on the first run after
    `aic_test` was dropped. If Postgres is unreachable, do nothing here: the `_test_database`
    fixture below fails the integration tests, and the others fail on their own database call."""
    try:
        _prepare_test_database()
    except (OperationalError, InterfaceError):
        pass


@pytest.fixture(scope="session")
def _test_database() -> None:
    """Make sure the test database exists with the schema. Fails (never skips) when Postgres
    is unreachable, so the gate cannot pass silently."""
    try:
        _prepare_test_database()
    except (OperationalError, InterfaceError):
        pytest.fail("Postgres is not reachable: run `make db` and retry.", pytrace=False)


@pytest.fixture(autouse=True)
def _clean_database(request):
    """Empty the test database before every test marked `integration`."""
    if request.node.get_closest_marker("integration") is not None:
        request.getfixturevalue("_test_database")
        with db.engine.begin() as conn:
            dbtools.truncate_all(conn)
            # Re-seed default test student to satisfy foreign keys and backwards-compatible tests
            conn.execute(
                sa_text(
                    "INSERT INTO users (id, google_sub, email, name, created_at, last_login_at) "
                    "VALUES ('usr_local', 'sub_local', 'local@ucsd.edu', "
                    "'Local Student', now(), now()) "
                    "ON CONFLICT (id) DO NOTHING"
                )
            )
    yield


def fake_vector(text: str) -> list[float]:
    """A deterministic unit vector of EMBEDDING_DIM numbers for a text (one-hot, bucket by text)."""
    v = [0.0] * settings.embedding_dim
    v[sum(map(ord, text)) % settings.embedding_dim] = 1.0
    return v


class FakeEmbeddingAPI:
    """Stands in for OpenRouter's /embeddings endpoint, behind the real client code (retries,
    batching, normalization all run). `handler`, when set, may return an httpx.Response or None
    (None: answer normally)."""

    def __init__(self):
        self.calls = []  # (number of texts, request body) per HTTP request
        self.texts = []  # every text sent, in request order
        self.headers = []  # request headers per request
        self.handler = None
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        with self.lock:
            self.calls.append((len(body["input"]), body))
            self.texts.extend(body["input"])
            self.headers.append(dict(request.headers))
        if self.handler is not None:
            answer = self.handler(request, body)
            if answer is not None:
                return answer
        data = [{"index": i, "embedding": fake_vector(t)} for i, t in enumerate(body["input"])]
        tokens = sum(len(t.split()) for t in body["input"])
        return httpx.Response(
            200, json={"data": data, "usage": {"prompt_tokens": tokens, "total_tokens": tokens}}
        )


@pytest.fixture(autouse=True)
def fake_model(monkeypatch):
    """Every embedding goes to a fake API behind the real HTTP client, with a dummy key set for the
    embeddings module only (answer.py's own key check is unchanged, so tests still see "no key").
    Retry waits are skipped."""
    from app import embeddings

    api = FakeEmbeddingAPI()
    client = httpx.Client(transport=httpx.MockTransport(api))
    monkeypatch.setattr(embeddings, "_client", client)
    monkeypatch.setattr(
        embeddings, "settings", replace(embeddings.settings, openrouter_api_key="test-key")
    )
    monkeypatch.setattr(embeddings, "_sleep", lambda s: None)
    monkeypatch.setattr(embeddings, "_warned_no_key", False)
    yield api
    client.close()


@pytest.fixture(autouse=True)
def _inline_background_jobs(monkeypatch):
    """Ingestion normally goes to worker pools; here a job runs at once in the caller's thread,
    so a test can look at the result right after /sync. The pool itself is tested in
    test_ingest_pool.py. The startup backfill is off (it would touch the database in the middle
    of unrelated tests); test_backfill.py calls it directly."""
    from app import backfill, ingest

    monkeypatch.setattr(ingest.course_pool, "submit", lambda fn, *a, **kw: fn(*a, **kw))
    monkeypatch.setattr(ingest.document_pool, "submit", lambda fn, *a, **kw: fn(*a, **kw))
    monkeypatch.setattr(backfill, "start", lambda: False)


@pytest.fixture(autouse=True)
def _no_real_http(monkeypatch):
    """Any HTTP request that a test did not mock fails that test, and so does a connection to a
    non-local address."""
    netguard.block_network(monkeypatch)


@pytest.fixture(autouse=True)
def _default_auth_user(request):
    """Authenticate requests automatically in tests as LOCAL_USER_ID.

    Existing test suites assume an active user context; this fixture supplies a mock
    UserRecord for `auth.require_user`. Tests testing raw unauthenticated status or multi-user
    isolation can mark themselves with `@pytest.mark.no_auth_override` or override
    `app.dependency_overrides[auth.require_user]` directly.
    """
    if request.node.get_closest_marker("no_auth_override") is not None:
        yield None
        return

    from app import auth, auth_db
    from app.main import app

    default_user = auth_db.UserRecord(
        id=db.LOCAL_USER_ID,
        email="student@ucsd.edu",
        name="Test Student",
    )
    app.dependency_overrides[auth.require_user] = lambda: default_user
    try:
        yield default_user
    finally:
        app.dependency_overrides.pop(auth.require_user, None)
