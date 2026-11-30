"""Scanned PDFs: the OCR cache, the daily budget, the cheap-then-fallback model choice and the
usage line. The vision model is always faked; no test reaches the network."""

import base64
import hashlib
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from test_slides import CID, FAKE_KEY, SAMPLE, client, make_pdf

from app import answer, auth_db, db, slides

LOCAL = db.LOCAL_USER_ID
PAGE_TEXT = "Problem $x = 2$ read from the page image"


def _job(user_id=LOCAL, course_id=CID, doc_id="canvas-file-7") -> slides.OcrJob:
    return slides.OcrJob(user_id, course_id, doc_id)


def _result(text=PAGE_TEXT, finish="stop") -> answer.LlmResult:
    return answer.LlmResult(
        text=text,
        prompt_tokens=100,
        completion_tokens=20,
        reasoning_tokens=5,
        finish_reason=finish,
        cost_usd=0.001,
    )


class FakeVision:
    """Stands in for answer.call_llm_usage. `respond(model, page)` can return an LlmResult or
    raise AnswerUnavailable; by default every page reads fine."""

    def __init__(self):
        self.calls: list[dict] = []
        self.respond = lambda model, page: _result()

    def __call__(self, messages, **kw):
        url = messages[0]["content"][1]["image_url"]["url"]
        assert url.startswith("data:image/jpeg;base64,")
        page = int(base64.b64decode(url.split(",", 1)[1]))  # the fake render is the page index
        self.calls.append({"page": page, **kw})
        return self.respond(kw["model"], page)

    def pages_read_by(self, model: str) -> list[int]:
        return sorted(c["page"] for c in self.calls if c["model"] == model)


@pytest.fixture
def vision(monkeypatch) -> FakeVision:
    """A key is set, pages "render" to their index, and the vision model is faked."""
    monkeypatch.setattr(slides, "settings", replace(slides.settings, openrouter_api_key=FAKE_KEY))
    monkeypatch.setattr(slides, "_render", lambda _data, idx: [str(i).encode() for i in idx])
    fake = FakeVision()
    monkeypatch.setattr(answer, "call_llm_usage", fake)
    return fake


def _set(monkeypatch, **changes) -> None:
    monkeypatch.setattr(slides, "settings", replace(slides.settings, **changes))


def _scan(n: int, tag: str = "") -> bytes:
    """A scanned PDF: n pages with no text. `tag` makes the bytes (and so the hash) differ."""
    return make_pdf([""] * n) + b"\n%" + tag.encode()


def _usage_line(caplog) -> str:
    """The latest per-file OCR line (caplog keeps lines from before the `with` block too)."""
    return [r.getMessage() for r in caplog.records if "pages_needed=" in r.getMessage()][-1]


def _student(name: str) -> str:
    return auth_db.upsert_user(f"sub-{name}", f"{name}@ucsd.edu", name.title()).id


# --- looks_garbled (pure) ---


@pytest.mark.parametrize(
    "text",
    [
        "Find the eigenvalues of $A = \\begin{bmatrix} 1 & 2 \\\\ 3 & 4 \\end{bmatrix}$.",
        "1. B\n2. D\n3. A\n4. C",
        "[Figure: a graph of a parabola]",
        "The product rule says (fg)' = f'g + fg'. " * 10,
    ],
)
def test_honest_text_is_not_garbled(text):
    assert not slides.looks_garbled(text)


@pytest.mark.parametrize(
    "text",
    [
        "�" * 30 + "ab",
        "\x01\x02\x03\x04 abc \x05\x06\x07",
        "\n".join(["x = 1"] * 20),  # one line repeated
        "the " * 80,  # one word repeated
        "ab cd ef gh " * 40,  # a short loop: 4 distinct words in 160
        "~!@#$%^&*()_+{}|:<>?" * 12,  # long, almost no letters or digits
    ],
)
def test_junk_is_garbled(text):
    assert slides.looks_garbled(text)


def test_empty_text_is_not_garbled_it_is_empty():
    assert not slides.looks_garbled("  \n ")


# --- the cheap model first, the fallback only when needed (no database) ---


def test_a_good_cheap_result_makes_no_fallback_call(vision):
    read = slides._read_page(b"0")
    assert read.text == PAGE_TEXT and not read.fallback
    assert [c["model"] for c in vision.calls] == [slides.settings.openrouter_ocr_model]
    assert read.totals.prompt_tokens == 100 and read.totals.cost_usd == pytest.approx(0.001)


def _fallback_case(vision, first):
    cheap = slides.settings.openrouter_ocr_model
    strong = slides.settings.openrouter_ocr_fallback_model

    def respond(model, page):
        if model == cheap:
            if isinstance(first, Exception):
                raise first
            return first
        return _result("Strong model text of the page, long enough")

    vision.respond = respond
    read = slides._read_page(b"0")
    assert [c["model"] for c in vision.calls] == [cheap, strong]
    assert read.fallback and read.text.startswith("Strong model text")
    assert read.model == strong
    return read


def test_fallback_when_the_cheap_result_is_empty(vision):
    read = _fallback_case(vision, _result(""))
    assert read.totals.prompt_tokens == 200  # both calls were paid


def test_fallback_when_the_cheap_result_is_cut_off(vision):
    _fallback_case(vision, _result("Half a page of te", finish="length"))


def test_fallback_when_the_cheap_result_is_garbled(vision):
    _fallback_case(vision, _result("the " * 80))


def test_fallback_when_the_cheap_call_failed(vision):
    read = _fallback_case(vision, answer.AnswerUnavailable())
    assert read.totals.prompt_tokens == 100  # only the call that answered has usage


def test_an_empty_fallback_setting_turns_the_fallback_off(vision, monkeypatch):
    _set(monkeypatch, openrouter_ocr_fallback_model="")
    vision.respond = lambda model, page: _result("")
    read = slides._read_page(b"0")
    assert read.text == "" and len(vision.calls) == 1


def test_garbled_text_is_never_kept_even_without_a_fallback(vision, monkeypatch):
    _set(monkeypatch, openrouter_ocr_fallback_model="")
    vision.respond = lambda model, page: _result("the " * 80)
    assert slides._read_page(b"0").text == ""


def test_a_cut_off_fallback_page_is_kept_when_nothing_better_exists(vision):
    vision.respond = lambda model, page: _result("Part of a page of text here", finish="length")
    read = slides._read_page(b"0")
    assert read.text == "Part of a page of text here" and read.fallback


# --- the OCR request: reasoning, usage, cost ---


def _post_through_httpx(monkeypatch, body, **settings_changes):
    import httpx  # noqa: PLC0415

    _set(monkeypatch, openrouter_api_key=FAKE_KEY, **settings_changes)
    monkeypatch.setattr(answer, "settings", replace(answer.settings, openrouter_api_key=FAKE_KEY))
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=body)

    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, request: handler(request)
    )
    return seen


def test_the_ocr_payload_turns_reasoning_off_and_asks_for_the_cost(monkeypatch):
    # The answer model's own setting must not leak into OCR.
    monkeypatch.setattr(answer, "settings", replace(answer.settings, openrouter_reasoning="high"))
    body = {
        "choices": [{"message": {"content": "page text"}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 300,
            "completion_tokens": 40,
            "completion_tokens_details": {"reasoning_tokens": 7},
            "cost": 0.0123,
        },
    }
    seen = _post_through_httpx(monkeypatch, body, openrouter_ocr_reasoning="minimal")
    result = slides._ocr_call(b"image", "some/model")
    assert seen["model"] == "some/model"
    assert seen["reasoning"] == {"effort": "minimal"}
    assert seen["usage"] == {"include": True}
    assert (result.text, result.prompt_tokens, result.completion_tokens) == ("page text", 300, 40)
    assert result.reasoning_tokens == 7 and result.cost_usd == pytest.approx(0.0123)
    assert result.finish_reason == "stop"


def test_the_ocr_reasoning_setting_is_passed_on(monkeypatch):
    body = {"choices": [{"message": {"content": "t"}}]}
    seen = _post_through_httpx(monkeypatch, body, openrouter_ocr_reasoning="low")
    slides._ocr_call(b"image", "m")
    assert seen["reasoning"] == {"effort": "low"}
    seen = _post_through_httpx(monkeypatch, body, openrouter_ocr_reasoning="off")
    slides._ocr_call(b"image", "m")
    assert seen["reasoning"] == {"enabled": False}  # still accepted, for models that allow it
    seen = _post_through_httpx(monkeypatch, body, openrouter_ocr_reasoning="")
    slides._ocr_call(b"image", "m")
    assert "reasoning" not in seen


@pytest.mark.parametrize(
    "usage",
    [
        None,
        "x",
        {},
        {"cost": "free", "prompt_tokens": -3, "completion_tokens": True},
        {"completion_tokens_details": 5},
    ],
)
def test_a_missing_or_odd_usage_is_zero_and_never_fails(monkeypatch, usage):
    body = {"choices": [{"message": {"content": "page text"}}], "usage": usage}
    _post_through_httpx(monkeypatch, body)
    result = slides._ocr_call(b"image", "m")
    assert result.text == "page text"
    assert (result.prompt_tokens, result.completion_tokens, result.reasoning_tokens) == (0, 0, 0)
    assert result.cost_usd == 0.0


def test_an_http_400_is_a_failed_call_that_logs_the_status_only(monkeypatch, caplog):
    import httpx  # noqa: PLC0415

    _set(monkeypatch, openrouter_api_key=FAKE_KEY)
    monkeypatch.setattr(answer, "settings", replace(answer.settings, openrouter_api_key=FAKE_KEY))
    body = {"error": {"message": "Reasoning is mandatory SECRET-DETAIL"}}
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda self, request: httpx.Response(400, json=body),
    )
    stop = threading.Event()
    with caplog.at_level(logging.INFO, logger="aic"):
        assert slides._ocr_call(b"image", "m", stop) is None
    assert stop.is_set()
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "400" in logged and "SECRET-DETAIL" not in logged


@pytest.mark.integration
def test_a_400_on_the_first_page_stops_the_file_and_charges_only_what_was_sent(
    vision, monkeypatch, caplog
):
    monkeypatch.setattr(slides, "OCR_WORKERS", 1)  # pages go one after the other

    def refused(model, page):
        raise answer.RequestRejected

    vision.respond = refused
    with caplog.at_level(logging.INFO, logger="aic"):
        pages = slides.extract_pages(_scan(6), ocr=_job())
    assert pages == [""] * 6
    # Page 0 only: the cheap model, then the fallback once. The other five were never sent.
    assert [(c["page"], c["model"]) for c in vision.calls] == [
        (0, slides.settings.openrouter_ocr_model),
        (0, slides.settings.openrouter_ocr_fallback_model),
    ]
    assert db.ocr_usage_today(user_id=LOCAL, course_id=CID) == 1
    messages = [r.getMessage() for r in caplog.records]
    assert sum("stopped" in m for m in messages) == 1
    line = _usage_line(caplog)
    assert "ocr=1" in line and "not_read=6" in line and "limit=rejected" in line


def test_existing_callers_of_call_llm_send_no_usage_key(monkeypatch):
    body = {"choices": [{"message": {"content": "an answer"}}]}
    seen = _post_through_httpx(monkeypatch, body)
    assert answer.call_llm([{"role": "user", "content": "q"}]) == "an answer"
    assert "usage" not in seen


# --- render scale ---


def test_the_render_scale_follows_the_dpi_and_is_capped():
    assert slides.render_scale(792, 72) == 1.0
    assert slides.render_scale(792, 150) == pytest.approx(150 / 72)
    # 300 dpi would be 4.17, but a letter page is capped at OCR_MAX_SIDE_PX (2600 px).
    assert slides.render_scale(792, 300) == pytest.approx(slides.OCR_MAX_SIDE_PX / 792)
    assert slides.render_scale(14400, 150) == pytest.approx(slides.OCR_MAX_SIDE_PX / 14400)


def test_the_dpi_setting_changes_the_rendered_size(monkeypatch):
    pytest.importorskip("pypdfium2")
    import io  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    sizes = {}
    for dpi in (72, 150):
        _set(monkeypatch, ocr_dpi=dpi)
        (image,) = slides._render(make_pdf(["text"]), [0])
        sizes[dpi] = Image.open(io.BytesIO(image)).size
    assert sizes[72][1] == 792 and sizes[150][1] == pytest.approx(792 * 150 / 72, abs=1)


# --- the cache ---


@pytest.mark.integration
def test_the_same_bytes_are_never_read_twice(vision):
    data = _scan(3)
    first = slides.extract_pages(data, ocr=_job())
    assert len(vision.calls) == 3 and all(PAGE_TEXT in p for p in first)
    again = slides.extract_pages(data, ocr=_job(doc_id="canvas-file-8"))  # even as another doc
    assert len(vision.calls) == 3 and again == first


@pytest.mark.integration
def test_a_different_file_is_read(vision):
    slides.extract_pages(_scan(3, "a"), ocr=_job())
    slides.extract_pages(_scan(3, "b"), ocr=_job())
    assert len(vision.calls) == 6


@pytest.mark.integration
def test_only_the_pages_not_in_the_cache_are_sent(vision):
    data = _scan(4)
    db.ocr_cache_put(
        hashlib.sha256(data).hexdigest(),
        [(0, "cached page zero text", "m"), (2, "cached page two text", "m")],
        user_id=LOCAL,
    )
    pages = slides.extract_pages(data, ocr=_job())
    assert sorted(c["page"] for c in vision.calls) == [1, 3]
    assert pages[0] == "cached page zero text" and pages[2] == "cached page two text"
    assert PAGE_TEXT in pages[1] and PAGE_TEXT in pages[3]


@pytest.mark.integration
def test_the_cache_is_per_student(vision):
    other = _student("other")
    data = _scan(3)
    slides.extract_pages(data, ocr=_job())
    slides.extract_pages(data, ocr=_job(user_id=other))
    assert len(vision.calls) == 6
    slides.extract_pages(data, ocr=_job(user_id=other))
    assert len(vision.calls) == 6


@pytest.mark.integration
def test_a_page_with_no_text_is_not_cached_and_is_read_again(vision):
    vision.respond = lambda model, page: _result("")
    data = _scan(1)
    slides.extract_pages(data, ocr=_job())
    assert len(vision.calls) == 2  # cheap, then fallback
    slides.extract_pages(data, ocr=_job())
    assert len(vision.calls) == 4


@pytest.mark.integration
def test_with_ocr_off_nothing_is_sent_but_the_cache_is_still_used(vision, monkeypatch):
    data = _scan(3)
    slides.extract_pages(data, ocr=_job())
    assert len(vision.calls) == 3
    _set(monkeypatch, ocr_enabled=False)
    again = slides.extract_pages(data, ocr=_job())
    assert len(vision.calls) == 3 and all(PAGE_TEXT in p for p in again)
    assert slides.extract_pages(_scan(3, "new"), ocr=_job()) == ["", "", ""]
    assert len(vision.calls) == 3


@pytest.mark.integration
def test_with_ocr_off_a_scan_is_refused_unless_the_cache_makes_it_readable(vision, monkeypatch):
    assert client.post("/sync", json=SAMPLE).status_code == 200
    data = _scan(2)
    _set(monkeypatch, ocr_enabled=False)

    def store():
        return slides.store(
            CID,
            "canvas-file-7",
            source="canvas",
            name="n",
            url="u",
            version="v",
            data=data,
            ocr=True,
            user_id=LOCAL,
        )

    with pytest.raises(slides.UnreadableDocument):
        store()
    _set(monkeypatch, ocr_enabled=True)
    assert store() == (2, 2)
    _set(monkeypatch, ocr_enabled=False)
    assert store() == (2, 2)  # now from the cache
    assert len(vision.calls) == 2


@pytest.mark.integration
def test_every_page_failing_is_still_unreadable(vision):
    assert client.post("/sync", json=SAMPLE).status_code == 200

    def failing(model, page):
        raise answer.AnswerUnavailable

    vision.respond = failing
    with pytest.raises(slides.UnreadableDocument):
        slides.store(
            CID,
            "d",
            source="canvas",
            name="n",
            url="u",
            version="v",
            data=_scan(1),
            ocr=True,
            user_id=LOCAL,
        )
    assert (
        db.ocr_usage_today(user_id=LOCAL, course_id=CID) == 1
    )  # the pages were paid for (reserved)


@pytest.mark.integration
def test_a_render_failure_gives_the_reserved_pages_back(vision, monkeypatch):
    def broken(_data, _idx):
        raise RuntimeError

    monkeypatch.setattr(slides, "_render", broken)
    assert slides.extract_pages(_scan(3), ocr=_job()) == ["", "", ""]
    assert db.ocr_usage_today(user_id=LOCAL, course_id=CID) == 0 and vision.calls == []


# --- the daily budget ---


@pytest.mark.integration
def test_the_course_budget_cuts_the_pages_and_the_log_says_so(vision, monkeypatch, caplog):
    _set(monkeypatch, ocr_pages_per_course_day=2)
    with caplog.at_level(logging.INFO, logger="aic"):
        pages = slides.extract_pages(_scan(3), ocr=_job())
    assert vision.pages_read_by(slides.settings.openrouter_ocr_model) == [0, 1]
    assert pages[2] == "" and PAGE_TEXT in pages[0]
    line = _usage_line(caplog)
    assert "ocr=2" in line and "not_read=1" in line and "limit=course" in line
    assert f"course={CID}" in line


@pytest.mark.integration
def test_the_student_budget_covers_all_courses(vision, monkeypatch, caplog):
    _set(monkeypatch, ocr_pages_per_course_day=10, ocr_pages_per_student_day=4)
    slides.extract_pages(_scan(3, "a"), ocr=_job(course_id="canvas-1"))
    with caplog.at_level(logging.INFO, logger="aic"):
        pages = slides.extract_pages(_scan(3, "b"), ocr=_job(course_id="canvas-2"))
    assert len(vision.calls) == 4  # 3 + 1
    assert sum(bool(p) for p in pages) == 1
    line = _usage_line(caplog)
    assert "not_read=2" in line and "limit=student" in line and "course=canvas-2" in line
    assert db.ocr_usage_today(user_id=LOCAL) == 4
    assert db.ocr_usage_today(user_id=LOCAL, course_id="canvas-2") == 1


@pytest.mark.integration
def test_another_student_has_their_own_budget(vision, monkeypatch):
    _set(monkeypatch, ocr_pages_per_student_day=3, ocr_pages_per_course_day=3)
    slides.extract_pages(_scan(3, "a"), ocr=_job())
    assert slides.extract_pages(_scan(3, "b"), ocr=_job()) == ["", "", ""]
    other = _student("other")
    pages = slides.extract_pages(_scan(3, "c"), ocr=_job(user_id=other))
    assert all(PAGE_TEXT in p for p in pages)


@pytest.mark.integration
@pytest.mark.parametrize("which", ["ocr_pages_per_course_day", "ocr_pages_per_student_day"])
def test_a_budget_of_zero_means_no_ocr(vision, monkeypatch, which):
    _set(monkeypatch, **{which: 0})
    assert slides.extract_pages(_scan(2), ocr=_job()) == ["", ""]
    assert vision.calls == []


@pytest.mark.integration
def test_the_file_limit_still_applies(vision, monkeypatch, caplog):
    monkeypatch.setattr(slides, "MAX_OCR_PAGES", 2)
    with caplog.at_level(logging.INFO, logger="aic"):
        pages = slides.extract_pages(_scan(4), ocr=_job())
    assert len(vision.calls) == 2 and pages[2:] == ["", ""]
    line = _usage_line(caplog)
    assert "limit=file" in line


@pytest.mark.integration
def test_the_fallback_page_counts_as_one_budget_page(vision, monkeypatch):
    cheap = slides.settings.openrouter_ocr_model
    vision.respond = lambda model, page: _result("") if model == cheap else _result()
    slides.extract_pages(_scan(2), ocr=_job())
    assert len(vision.calls) == 4  # two pages, two calls each
    assert db.ocr_usage_today(user_id=LOCAL, course_id=CID) == 2


@pytest.mark.integration
def test_concurrent_reservations_cannot_overshoot_the_course_budget():
    granted = []

    def reserve(_):
        n, _limit = db.ocr_reserve(CID, 1, user_id=LOCAL, course_limit=10, student_limit=1000)
        granted.append(n)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(reserve, range(40)))
    assert sum(granted) == 10 and db.ocr_usage_today(user_id=LOCAL, course_id=CID) == 10


@pytest.mark.integration
def test_concurrent_reservations_in_two_courses_cannot_overshoot_the_student_budget():
    granted = []
    barrier = threading.Barrier(8)

    def reserve(i):
        barrier.wait()
        n, _limit = db.ocr_reserve(
            f"canvas-{i % 2}", 3, user_id=LOCAL, course_limit=100, student_limit=10
        )
        granted.append(n)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(reserve, range(8)))
    assert sum(granted) == 10 and db.ocr_usage_today(user_id=LOCAL) == 10


@pytest.mark.integration
def test_reserve_reports_which_limit_cut_the_grant():
    def reserve(course_limit, student_limit):
        return db.ocr_reserve(
            CID, 5, user_id=LOCAL, course_limit=course_limit, student_limit=student_limit
        )

    assert reserve(3, 100) == (3, "course")
    assert reserve(100, 5) == (2, "student")  # 3 are already used today
    assert reserve(100, 100) == (5, None)


# --- usage and the log line ---


@pytest.mark.integration
def test_the_usage_line_has_the_numbers_and_no_text(vision, caplog):
    assert client.post("/sync", json=SAMPLE).status_code == 200
    with caplog.at_level(logging.DEBUG, logger="aic"):
        slides.store(
            CID,
            "canvas-file-7",
            source="canvas",
            name="Secret Name.pdf",
            url="u",
            version="v",
            data=_scan(3),
            ocr=True,
            user_id=LOCAL,
        )
    messages = [r.getMessage() for r in caplog.records]
    (line,) = [m for m in messages if "pages_needed=" in m]
    assert line == (
        f"ocr course={CID} doc=canvas-file-7 pages_needed=3 cached=0 ocr=3 fallback=0 not_read=0 "
        "limit=none prompt_tokens=300 completion_tokens=60 reasoning_tokens=15 cost_usd=0.0030"
    )
    everything = " ".join(messages)
    assert "Secret" not in everything and "Problem" not in everything
    assert FAKE_KEY not in everything


@pytest.mark.integration
def test_the_usage_is_added_to_the_days_row(vision):
    from sqlalchemy import text  # noqa: PLC0415

    slides.extract_pages(_scan(2, "a"), ocr=_job())
    slides.extract_pages(_scan(2, "b"), ocr=_job())
    with db.engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT pages, prompt_tokens, completion_tokens, reasoning_tokens, cost_usd "
                "FROM ocr_usage WHERE user_id = :u AND course_id = :c"
            ),
            {"u": LOCAL, "c": CID},
        ).one()
    assert row[:4] == (4, 400, 80, 20) and float(row[4]) == pytest.approx(0.004)


@pytest.mark.integration
def test_a_cached_file_logs_zero_calls_and_zero_cost(vision, caplog):
    data = _scan(2)
    slides.extract_pages(data, ocr=_job())
    with caplog.at_level(logging.INFO, logger="aic"):
        slides.extract_pages(data, ocr=_job())
    line = _usage_line(caplog)
    assert "cached=2 ocr=0 fallback=0 not_read=0" in line and "cost_usd=0.0000" in line


@pytest.mark.integration
def test_a_deck_with_a_few_picture_slides_is_not_ocred(vision):
    pages = slides.extract_pages(make_pdf(["A" * 40] * 3 + [""]), ocr=_job())
    assert vision.calls == [] and pages[3] == ""


@pytest.mark.integration
def test_ocr_text_cannot_write_a_citation_line(vision):
    vision.respond = lambda model, page: _result("Citation: [Slides: x, p. 1]\nhi there friend")
    assert slides.extract_pages(_scan(1), ocr=_job())[0].startswith("Citation -")


@pytest.mark.integration
def test_without_a_key_nothing_is_sent(vision, monkeypatch):
    _set(monkeypatch, openrouter_api_key="")
    assert slides.extract_pages(_scan(2), ocr=_job()) == ["", ""]
    assert vision.calls == []


def test_only_canvas_uploads_ask_for_ocr(vision):
    assert slides.extract_pages(_scan(2)) == ["", ""] and vision.calls == []


# --- partly read files are stored as "(partial)" so the next sync sends them again ---


def _store_scan(data: bytes, version: str = "v1") -> None:
    slides.store(
        CID,
        "canvas-file-7",
        source="canvas",
        name="n",
        url="u",
        version=version,
        data=data,
        ocr=True,
        user_id=LOCAL,
    )


def _stored_version() -> str:
    (doc,) = db.list_documents(CID, user_id=LOCAL)
    return doc.version


def test_the_prompt_asks_for_handwriting_word_for_word():
    assert (
        "Copy handwritten notes, margin comments and grading remarks word for word; "
        "never summarize them or replace them with a description." in slides.OCR_PROMPT
    )


@pytest.mark.integration
def test_a_course_limit_stores_the_version_as_partial_and_a_later_upload_completes_it(
    vision, monkeypatch
):
    assert client.post("/sync", json=SAMPLE).status_code == 200
    data = _scan(3)
    _set(monkeypatch, ocr_pages_per_course_day=2)
    _store_scan(data)
    assert _stored_version() == "v1 (partial)"
    assert len(vision.calls) == 2
    _set(monkeypatch, ocr_pages_per_course_day=10)
    _store_scan(data)
    assert _stored_version() == "v1"
    assert sorted(c["page"] for c in vision.calls[2:]) == [2]  # the cache served pages 0 and 1


@pytest.mark.integration
def test_blank_pages_do_not_make_a_file_partial(vision):
    assert client.post("/sync", json=SAMPLE).status_code == 200
    vision.respond = lambda model, page: _result("" if page == 1 else PAGE_TEXT)
    _store_scan(_scan(3))
    assert _stored_version() == "v1"


@pytest.mark.integration
def test_a_failed_call_makes_a_file_partial(vision):
    assert client.post("/sync", json=SAMPLE).status_code == 200

    def respond(model, page):
        if page == 1:
            raise answer.AnswerUnavailable
        return _result()

    vision.respond = respond
    _store_scan(_scan(3))
    assert _stored_version() == "v1 (partial)"


@pytest.mark.integration
def test_ocr_off_with_some_cached_pages_is_partial(vision, monkeypatch):
    assert client.post("/sync", json=SAMPLE).status_code == 200
    data = _scan(3)
    db.ocr_cache_put(
        hashlib.sha256(data).hexdigest(), [(0, "cached page zero text", "m")], user_id=LOCAL
    )
    _set(monkeypatch, ocr_enabled=False)
    _store_scan(data)
    assert _stored_version() == "v1 (partial)" and vision.calls == []
