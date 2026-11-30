"""FastAPI app. Sync and courses are stored in Postgres (app/db.py); after a sync, captions are
chunked and embedded in the background (app/ingest.py); /ask answers from the stored chunks
(app/answer.py); /study writes a lesson, flashcards or practice problems from one lecture
(app/study.py)."""

import json
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import InterfaceError, OperationalError

from . import (
    answer,
    auth,
    auth_db,
    backfill,
    coursesite,
    db,
    embeddings,
    ingest,
    logredact,
    slides,
    study,
    youtube,
)
from .config import EXTENSION_ORIGINS, allowed_host_list, settings
from .origin import OriginCheckMiddleware
from .schemas import (
    AskRequest,
    AskResponse,
    CardsResponse,
    CourseDetail,
    CourseSummary,
    DocumentInfo,
    DocumentStored,
    LectureStatus,
    LessonResponse,
    PracticeResponse,
    SiteCandidate,
    SiteInfo,
    SitePick,
    SiteSearch,
    StudyRequest,
    SyncPayload,
    SyncResponse,
    YouTubeAdd,
    YouTubeAdded,
    YouTubeVideo,
)

log = logging.getLogger("aic")
# Show INFO from our own logger under uvicorn. Only the `aic` logger is touched, not the root
# logger, so httpx's per-request INFO lines stay off. The guard avoids a second handler (and
# doubled lines) if this module is imported again.
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s:     [%(name)s] %(message)s"))
    log.addHandler(_handler)
log.setLevel(logging.INFO)
# The uvicorn access log has URLs with one-time codes and OAuth state; redact them (logredact.py).
logredact.install()

# Connection-level failures (server down, refused, dropped). Their text can contain the
# connection string or bound parameters, so it is never logged or returned.
DB_DOWN = (OperationalError, InterfaceError, db.SchemaBusy)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Create tables missing on an existing database volume. If Postgres is down (or the schema is
    # locked) we still start; the schema is applied again on the first database use, and requests
    # answer 503 until then.
    try:
        db.ensure_schema()
        db.rename_documents(slides.display_name)
    except DB_DOWN:
        log.warning("database unavailable at startup; schema will be applied on first use")
    else:
        # Expired sessions are already refused at login time; this only keeps the tables small.
        # Only the error type is logged (a database error's text can hold the connection string),
        # and a failure never stops the app.
        try:
            auth_db.purge_expired()
        except Exception as exc:
            log.warning("purge of expired sessions failed at startup: %s", type(exc).__name__)
    # Embeddings are an API call: nothing to load, warm_up only checks that a key is set. A failure
    # must not stop the app: a request that needs embeddings answers 503. Only the error type is
    # logged, never its message.
    try:
        embeddings.warm_up()
    except Exception as exc:
        log.error("embedding warm-up failed: %s", type(exc).__name__)
    else:
        # Embed old data that lost its vectors in the move to halfvec(1536), in a daemon thread:
        # startup and /ask do not wait for it, and a restart resumes where it stopped.
        backfill.start()
    try:
        yield
    finally:
        backfill.stop_event.set()
        ingest.shutdown()


app = FastAPI(title="AI Lecture Search", version="0.0.1", lifespan=lifespan)

# Added first, so it sits inside CORS: every POST/PUT/DELETE is refused from a foreign Origin
# (see origin.py) before routing, body parsing or any work.
app.add_middleware(OriginCheckMiddleware)

# CORS: only our extensions may read responses cross-origin. No credentials: the page is served
# same-origin at /app/ (cookie), and the extension sends a Bearer token. If EXTENSION_ID has no
# valid id, no origin is allowed at all.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(EXTENSION_ORIGINS),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "Authorization"],
)

# Added last, so it is the outermost layer and runs first: a request whose Host is not in
# ALLOWED_HOSTS gets 400 before CORS, the Origin check (which trusts Host) or any route. This is
# the defence against DNS rebinding. The port in the Host header is ignored.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_host_list(settings.allowed_hosts))

app.include_router(auth.router)

# The signed-in student, from the auth dependency (Annotated avoids the B008 linter warning).
# There is no default: a route cannot run without a user.
CurrentUser = Annotated[auth_db.UserRecord, Depends(auth.require_user)]


def _embed_document_job(doc_id: str, *, user_id: str) -> None:
    ingest.submit_document(doc_id, user_id=user_id)


@app.exception_handler(OperationalError)
@app.exception_handler(InterfaceError)
@app.exception_handler(db.SchemaBusy)
def database_unavailable(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "database unavailable"})


@app.exception_handler(db.ValueRejected)
def value_rejected(_request: Request, _exc: db.ValueRejected) -> JSONResponse:
    # Only /sync raises this: the database or driver refused a value the contract allows (integer
    # out of range, NUL byte, ...). Fixed text, nothing from the original error.
    return JSONResponse(status_code=422, content={"detail": "a value was rejected by the database"})


def _clean(part, limit=None):
    # Field names come from the request body: a lone surrogate would break JSON encoding, and a
    # huge unknown key should not be echoed whole.
    if not isinstance(part, str):
        return part
    part = part.encode("utf-8", "replace").decode("utf-8")
    return part[:limit]


@app.exception_handler(RequestValidationError)
def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # Same `{"detail": [...]}` shape as the default handler, minus `input` and `ctx`, which echo
    # the rejected value (a token, a caption) back and into logs.
    detail = [
        {
            "type": err["type"],
            "loc": [_clean(p, 100) for p in err["loc"]],
            "msg": _clean(err["msg"]),
        }
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/sync", response_model=SyncResponse)
def sync(
    payload: SyncPayload,
    background: BackgroundTasks,
    current_user: CurrentUser,
) -> SyncResponse:
    cid, skipped = db.save_sync(payload, user_id=current_user.id)
    # Chunking and embedding run after the response is sent; their failures never fail the sync.
    background.add_task(ingest.submit_course, cid, user_id=current_user.id)
    # Counts what was received, not what was newly stored.
    return SyncResponse(
        course_id=cid,
        lectures_received=len(payload.lectures),
        files_received=len(payload.files),
        lectures_skipped_other_course=skipped,
        status="accepted",
    )


@app.get("/courses", response_model=list[CourseSummary])
def courses(
    current_user: CurrentUser,
) -> list[CourseSummary]:
    return db.list_courses(user_id=current_user.id)


@app.exception_handler(answer.AnswerNotConfigured)
def answer_not_configured(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "answer service not configured"})


@app.exception_handler(answer.AnswerUnavailable)
def answer_unavailable(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": "answer service unavailable"})


@app.exception_handler(answer.SearchUnavailable)
def search_unavailable(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": "search service unavailable"})


@app.get("/courses/{course_id}", response_model=CourseDetail)
def course_detail(
    course_id: str,
    current_user: CurrentUser,
) -> CourseDetail:
    course = db.get_course(course_id, user_id=current_user.id)
    if course is None:
        raise HTTPException(status_code=404, detail="course not synced")
    return course


@app.get("/courses/{course_id}/lectures", response_model=list[LectureStatus])
def course_lectures(
    course_id: str,
    current_user: CurrentUser,
) -> list[LectureStatus]:
    if not db.course_exists(course_id, user_id=current_user.id):
        raise HTTPException(status_code=404, detail="course not synced")
    return db.list_lecture_statuses(course_id, user_id=current_user.id)


@app.post("/ask", response_model=AskResponse)
def ask(
    req: AskRequest,
    current_user: CurrentUser,
) -> AskResponse:
    if not db.course_exists(req.course_id, user_id=current_user.id):
        raise HTTPException(status_code=404, detail="course not synced")
    if req.entry_id is None:
        return answer.answer_question(
            req.course_id, req.question, req.top_k, user_id=current_user.id
        )
    return answer.answer_question(
        req.course_id, req.question, req.top_k, entry_id=req.entry_id, user_id=current_user.id
    )


def _sse_frame(event: str, data: dict) -> str:
    # json.dumps escapes newlines, so the data is always one line.
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


class _ClosingStreamingResponse(StreamingResponse):
    """On http.disconnect Starlette cancels its send task but never closes the body iterator, so
    a generator paused at `yield` would stay open (and the model call with it) until garbage
    collection. Close it here, deterministically, whatever way the response ends."""

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.body_iterator.aclose()  # type: ignore[attr-defined]


@app.post("/ask/stream")
async def ask_stream(
    req: AskRequest,
    current_user: CurrentUser,
) -> StreamingResponse:
    """Like /ask, but the answer arrives as server-sent events (see contracts/api.md). Read-only
    like /ask. Failures before the model is called are plain HTTP errors."""
    # The database and the embedding model are synchronous: run them off the event loop.
    if not await run_in_threadpool(db.course_exists, req.course_id, user_id=current_user.id):
        raise HTTPException(status_code=404, detail="course not synced")
    given = await run_in_threadpool(
        answer.prepare,
        req.course_id,
        req.question,
        req.top_k,
        req.entry_id,
        user_id=current_user.id,
    )
    events = answer.answer_events(req.question, given)

    async def frames() -> AsyncIterator[str]:
        try:
            async for event, data in events:
                yield _sse_frame(event, data)
        finally:
            # Runs when the client disconnects (the generator is cancelled or closed): this stops
            # the model call.
            await events.aclose()

    return _ClosingStreamingResponse(
        frames(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )


@app.get("/courses/{course_id}/documents", response_model=list[DocumentInfo])
def course_documents(
    course_id: str,
    current_user: CurrentUser,
) -> list[DocumentInfo]:
    if not db.course_exists(course_id, user_id=current_user.id):
        raise HTTPException(status_code=404, detail="course not synced")
    return db.list_documents(course_id, user_id=current_user.id)


@app.put(
    "/courses/{course_id}/documents/canvas/{canvas_file_id}",
    response_model=DocumentStored,
)
async def put_canvas_document(
    course_id: str,
    canvas_file_id: int,
    request: Request,
    background: BackgroundTasks,
    current_user: CurrentUser,
    name: str = Query(min_length=1, max_length=300),
    version: str = Query(min_length=1, max_length=100),
) -> DocumentStored:
    """One Canvas file (a PDF or PowerPoint) as the raw request body. The extension sends each
    slide deck here after a course sync; the text is read now and embedded in the background."""
    if canvas_file_id < 1 or canvas_file_id > 2**53:
        raise HTTPException(status_code=422, detail="invalid file id")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > slides.MAX_BYTES:
        raise HTTPException(status_code=413, detail="file too large")
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > slides.MAX_BYTES:
            raise HTTPException(status_code=413, detail="file too large")
    return await run_in_threadpool(
        _store_canvas_document,
        course_id,
        canvas_file_id,
        name,
        version,
        bytes(data),
        background,
        user_id=current_user.id,
    )


# --- the course's own website ---

# Track active background syncs per (user_id, course_id)
_site_jobs: set[tuple[str, str]] = set()
_site_jobs_lock = threading.Lock()


def _sync_site_job(course_id: str, url: str, *, user_id: str) -> None:
    """Background: read the site's lecture material into the course's documents. One job per
    (user_id, course) at a time; progress is written to course_sites as it goes. A job stops as
    soon as the site is forgotten or replaced, and a site chosen while a job was running is read
    after it."""
    job_key = (user_id, course_id)
    with _site_jobs_lock:
        if job_key in _site_jobs:
            return  # the running job picks up the new choice when it ends
        _site_jobs.add(job_key)

    def counts(out) -> dict[str, int]:
        keys = ("found", "stored", "unchanged", "unreadable", "failed")
        return {k: getattr(out, k) for k in keys}

    def progress(out) -> None:
        if not db.update_site(course_id, url, "syncing", counts(out), user_id=user_id):
            raise coursesite.SiteChanged

    try:
        while True:
            try:
                out = coursesite.sync_site(course_id, url, progress=progress, user_id=user_id)
                db.update_site(course_id, url, "done", counts(out), user_id=user_id)
            except coursesite.SiteChanged:
                log.info("course site sync stopped: the site changed")
            except Exception as exc:  # a background job must record its failure, not raise it
                log.error("course site sync failed: %s", type(exc).__name__)
                db.update_site(course_id, url, "failed", {}, user_id=user_id)
            with _site_jobs_lock:
                site = db.get_site(course_id, user_id=user_id)
                if site is None or site.url != url:
                    # Forgotten or replaced mid-sync: a file stored after that must not stay
                    # behind. The new site's job has not stored anything yet.
                    db.delete_web_documents_except(course_id, set(), user_id=user_id)
                if site is None or site.url == url or site.status != "syncing":
                    _site_jobs.discard(job_key)
                    return
                url = site.url
    except BaseException:
        with _site_jobs_lock:
            _site_jobs.discard(job_key)
        raise


def _facts_or_404(course_id: str, user_id: str) -> coursesite.CourseFacts:
    facts = coursesite.facts_for(course_id, user_id=user_id)
    if facts is None:
        raise HTTPException(status_code=404, detail="course not synced")
    return facts


@app.get("/courses/{course_id}/site", response_model=SiteInfo | None)
def course_site(
    course_id: str,
    current_user: CurrentUser,
) -> SiteInfo | None:
    """The course's website and how its sync is going, or null when none is chosen yet."""
    _facts_or_404(course_id, current_user.id)
    return db.get_site(course_id, user_id=current_user.id)


@app.post("/courses/{course_id}/site/search", response_model=SiteSearch)
def search_course_site(
    course_id: str,
    background: BackgroundTasks,
    current_user: CurrentUser,
) -> SiteSearch:
    """Search the web for the course's own website and check each result against what Canvas
    says about the course. A page that matches (course, term, school, and off ucsd.edu also the
    lecture calendar) is used right away unless the student already picked one; pages that
    might be it are returned for the student to decide. Takes up to a minute."""
    facts = _facts_or_404(course_id, current_user.id)
    if not settings.openrouter_api_key:
        raise HTTPException(status_code=503, detail="web search needs OPENROUTER_API_KEY")
    verdicts = coursesite.find_course_site(facts)
    current = db.get_site(course_id, user_id=current_user.id)
    best = verdicts[0] if verdicts and verdicts[0].decision == coursesite.ACCEPT else None
    if best and not (current and current.chosen_by == "student"):
        if current is None or current.url != best.url or current.status == "failed":
            current = db.set_site(
                course_id, best.url, best.title, "search", user_id=current_user.id
            )
            background.add_task(_sync_site_job, course_id, best.url, user_id=current_user.id)
    candidates = [
        SiteCandidate(
            url=v.url,
            title=v.title,
            decision=v.decision,
            term_found=v.term_found,
            reasons=v.reasons,
        )
        for v in verdicts
        if v.decision in (coursesite.ACCEPT, coursesite.ASK)
    ][:5]
    return SiteSearch(site=current, candidates=candidates)


@app.put("/courses/{course_id}/site", response_model=SiteInfo)
def pick_course_site(
    course_id: str,
    pick: SitePick,
    background: BackgroundTasks,
    current_user: CurrentUser,
) -> SiteInfo:
    """The student's choice of website (usually one the search asked about). It is checked again
    here: a page that is not this course's is refused."""
    facts = _facts_or_404(course_id, current_user.id)
    verdict = coursesite.check_site(facts, pick.url)
    if verdict.decision == coursesite.REJECT:
        raise HTTPException(
            status_code=422, detail="not this course's website: " + "; ".join(verdict.reasons)
        )
    site = db.set_site(course_id, verdict.url, verdict.title, "student", user_id=current_user.id)
    background.add_task(_sync_site_job, course_id, verdict.url, user_id=current_user.id)
    return site


@app.post("/courses/{course_id}/site/sync", response_model=SiteInfo)
def resync_course_site(
    course_id: str,
    background: BackgroundTasks,
    current_user: CurrentUser,
) -> SiteInfo:
    """Read the chosen site again for new or changed material."""
    _facts_or_404(course_id, current_user.id)
    site = db.get_site(course_id, user_id=current_user.id)
    if site is None:
        raise HTTPException(status_code=404, detail="no website chosen")
    db.update_site(course_id, site.url, "syncing", {}, user_id=current_user.id)
    background.add_task(_sync_site_job, course_id, site.url, user_id=current_user.id)
    return db.get_site(course_id, user_id=current_user.id)


@app.delete("/courses/{course_id}/site", status_code=204)
def forget_course_site(
    course_id: str,
    current_user: CurrentUser,
) -> Response:
    """Not this site: forget it and remove what was read from it."""
    _facts_or_404(course_id, current_user.id)
    db.delete_site(course_id, user_id=current_user.id)
    return Response(status_code=204)


@app.post("/courses/{course_id}/youtube", response_model=YouTubeAdded)
def add_youtube(
    course_id: str,
    body: YouTubeAdd,
    background: BackgroundTasks,
    current_user: CurrentUser,
) -> YouTubeAdded:
    """Add a YouTube video, or every video of a playlist, to the course as lectures. Videos
    without captions are listed but not stored (there is nothing to search). Up to a few minutes
    for a long playlist; indexing runs after the response."""
    if not db.course_exists(course_id, user_id=current_user.id):
        raise HTTPException(status_code=404, detail="course not synced")
    try:
        link = youtube.parse_link(body.url)
    except youtube.BadLink as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    # Slots are taken only now, so a bad link or unknown course never holds one. A refused slot
    # answers at once; the add is never queued.
    try:
        with youtube.add_slot(current_user.id):
            fetched = youtube.fetch(link)
    except youtube.UserBusy:
        raise HTTPException(
            status_code=409,
            detail="A YouTube link is already being read for you. Wait for it to finish.",
        ) from None
    except youtube.ServerBusy:
        raise HTTPException(
            status_code=503,
            detail="Busy reading other YouTube links. Try again in a minute.",
            headers={"Retry-After": "60"},
        ) from None
    except youtube.YouTubeUnavailable:
        raise HTTPException(
            status_code=502, detail="YouTube could not be read; is the video or playlist public?"
        ) from None
    rows = [
        {
            "entry_id": youtube.entry_id(f.video.id),
            "title": f.video.title,
            "duration_sec": f.video.duration_sec,
            "media_url": youtube.watch_url(f.video.id),
            "captions_srt": f.captions_srt,
        }
        for f in fetched
        if f.captions_srt
    ]
    blocked = sum(f.blocked for f in fetched)
    if blocked and not rows:
        raise HTTPException(
            status_code=503,
            detail="YouTube is refusing to send captions right now. Try again in a while.",
        )
    try:
        stored = set(db.save_lectures(course_id, rows, user_id=current_user.id))
    except db.ValueRejected:
        raise HTTPException(status_code=422, detail="captions could not be stored") from None
    if stored:
        background.add_task(ingest.submit_course, course_id, user_id=current_user.id)
    return YouTubeAdded(
        kind=link.kind,
        found=len(fetched),
        added=len(stored),
        blocked=blocked,
        videos=[
            YouTubeVideo(
                entry_id=youtube.entry_id(f.video.id),
                title=f.video.title,
                has_captions=youtube.entry_id(f.video.id) in stored,
                blocked=f.blocked,
            )
            for f in fetched
        ],
    )


@app.delete("/courses/{course_id}/youtube/{video_id}", status_code=204)
def delete_youtube(
    course_id: str,
    video_id: str,
    current_user: CurrentUser,
) -> Response:
    """Remove a YouTube lecture from the course, with its search chunks."""
    if not youtube.VIDEO_ID_RE.fullmatch(video_id):
        raise HTTPException(status_code=422, detail="invalid video id")
    if not db.delete_lecture(course_id, youtube.entry_id(video_id), user_id=current_user.id):
        raise HTTPException(status_code=404, detail="lecture not found")
    db.refresh_indexed(course_id, user_id=current_user.id)
    return Response(status_code=204)


@app.delete("/courses/{course_id}/documents/canvas/{canvas_file_id}", status_code=204)
def delete_canvas_document(
    course_id: str,
    canvas_file_id: int,
    current_user: CurrentUser,
) -> Response:
    """Drop a Canvas file the extension found a newer copy of (`Week 3_1015.pdf` replacing
    `Week 3.pdf`), so an old revision is not searched next to the new one."""
    if canvas_file_id < 1 or canvas_file_id > 2**53:
        raise HTTPException(status_code=422, detail="invalid file id")
    if not db.delete_document(course_id, f"canvas-file-{canvas_file_id}", user_id=current_user.id):
        raise HTTPException(status_code=404, detail="document not found")
    return Response(status_code=204)


def _store_canvas_document(
    course_id: str,
    canvas_file_id: int,
    name: str,
    version: str,
    data: bytes,
    background: BackgroundTasks,
    *,
    user_id: str,
) -> DocumentStored:
    course = db.get_course(course_id, user_id=user_id)
    if course is None:
        raise HTTPException(status_code=404, detail="course not synced")
    doc_id = f"canvas-file-{canvas_file_id}"
    # The link is built here from ids, never taken from the request.
    url = f"https://canvas.ucsd.edu/courses/{course.canvas_course_id}/files/{canvas_file_id}"
    try:
        pages, chunks = slides.store(
            course_id,
            doc_id,
            source="canvas",
            name=name,
            url=url,
            version=version,
            data=data,
            ocr=True,  # a scanned PDF from Canvas is read by the vision model
            user_id=user_id,
        )
    except slides.UnreadableDocument:
        raise HTTPException(status_code=422, detail="file could not be read") from None
    background.add_task(_embed_document_job, doc_id, user_id=user_id)
    return DocumentStored(doc_id=doc_id, pages=pages, chunks=chunks, status="stored")


@app.exception_handler(study.LectureNotIndexed)
def lecture_not_indexed(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": "lecture not indexed"})


@app.post("/study", response_model=LessonResponse | CardsResponse | PracticeResponse)
def study_lecture(
    req: StudyRequest,
    current_user: CurrentUser,
) -> LessonResponse | CardsResponse | PracticeResponse:
    if not db.lecture_exists(req.entry_id, user_id=current_user.id):
        raise HTTPException(status_code=404, detail="lecture not synced")
    return study.study_lecture(req.entry_id, req.kind, user_id=current_user.id)


# The search page (web/) at /app/, so the extension can link to a course on the same origin.
WEB_DIR = Path(__file__).resolve().parents[2] / "web"
if WEB_DIR.is_dir():
    app.mount("/app", StaticFiles(directory=WEB_DIR, html=True), name="app")

# The public pages: the landing page at / and the privacy policy at /privacy, with their assets
# under /site/. No login. The files are read on each request; a missing file is a plain 404.
SITE_DIR = WEB_DIR / "site"


def _site_page(name: str) -> FileResponse:
    path = SITE_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path, media_type="text/html")


@app.get("/", include_in_schema=False)
def landing_page() -> FileResponse:
    return _site_page("index.html")


@app.get("/privacy", include_in_schema=False)
def privacy_page() -> FileResponse:
    return _site_page("privacy.html")


# check_dir=False: the directory may be added after the app starts (and tests have none).
app.mount("/site", StaticFiles(directory=SITE_DIR, check_dir=False), name="site")
