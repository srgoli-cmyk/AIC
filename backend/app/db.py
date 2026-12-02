"""All database access: engine, models and queries. SQLAlchemy 2.0 (sync) on the psycopg 3 driver.

db/init.sql is the only schema source. The models below only map to the tables it creates;
never call `Base.metadata.create_all()`.

Never log SQLAlchemy exceptions: their text can include bound parameters (captions).
"""

import hashlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from pgvector.sqlalchemy import HALFVEC
from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Text,
    UniqueConstraint,
    and_,
    cast,
    create_engine,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DataError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import NullPool

from . import chunking
from .chunking import Chunk as ChunkData
from .config import settings
from .schemas import (
    CourseDetail,
    CourseSummary,
    DocumentInfo,
    LectureInfo,
    LectureStatus,
    SiteInfo,
    SyncPayload,
    course_id_for,
)
from .titles import parse_title

log = logging.getLogger("aic")

INIT_SQL = Path(__file__).resolve().parents[1] / "db" / "init.sql"
# init.sql has halfvec(1536) (half precision keeps the database small); change together.
EMBEDDING_DIM = settings.embedding_dim

# Schema apply is serialized across processes with an advisory lock, and gives up on a table lock
# instead of hanging behind another transaction (e.g. a long query on `chunks`).
SCHEMA_LOCK_KEY = 727_001
LOCK_TIMEOUT = "5s"


def normalize_url(url: str) -> URL:
    """.env uses `postgresql://`, which SQLAlchemy would send to psycopg2. Select psycopg 3."""
    parsed = make_url(url)
    if parsed.drivername in ("postgresql", "postgres"):
        parsed = parsed.set(drivername="postgresql+psycopg")
    return parsed


class SchemaBusy(Exception):
    """Another thread is applying the schema; the caller answers 503 instead of waiting."""


class ValueRejected(Exception):
    """The database or driver refused a value in a sync. Carries nothing from the original error:
    its text can contain SQL and the offending values (captions)."""


def make_engine(url: str = settings.database_url, lock_timeout: str = LOCK_TIMEOUT):
    # NullPool: one connection per use, closed afterwards. echo stays off and hide_parameters
    # keeps bound values (captions) out of exception text.
    return create_engine(
        normalize_url(url),
        poolclass=NullPool,
        echo=False,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 5,  # seconds; a dead host must not hang a request
            # Every statement gives up on a table lock after this long (a 503 for the caller)
            # instead of waiting behind another transaction indefinitely.
            "options": f"-c lock_timeout={lock_timeout}",
        },
    )


engine = make_engine()


class Base(DeclarativeBase):
    pass


# Temporary fallback owner used by callers that have not yet been wired to require_user (Task 4).
# Removed once every endpoint passes the authenticated student's user_id explicitly.
LOCAL_USER_ID = "usr_local"


class Course(Base):
    __tablename__ = "courses"
    __table_args__ = (UniqueConstraint("user_id", "canvas_course_id"),)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    course_id: Mapped[str] = mapped_column(Text, primary_key=True)
    canvas_course_id: Mapped[int] = mapped_column()  # INTEGER in init.sql
    code: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    term: Mapped[str | None] = mapped_column(Text)
    term_start: Mapped[date | None] = mapped_column(Date)
    term_end: Mapped[date | None] = mapped_column(Date)
    instructors: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    sections: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    indexed: Mapped[bool] = mapped_column(Boolean, server_default="false")


class Lecture(Base):
    __tablename__ = "lectures"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "course_id"],
            ["courses.user_id", "courses.course_id"],
            ondelete="CASCADE",
        ),
    )
    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    entry_id: Mapped[str] = mapped_column(Text, primary_key=True)
    course_id: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    recorded_at: Mapped[date | None] = mapped_column(Date)
    recorded_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    duration_sec: Mapped[float] = mapped_column(Float)
    media_url: Mapped[str] = mapped_column(Text)
    captions_srt: Mapped[str] = mapped_column(Text)
    summary: Mapped[str | None] = mapped_column(Text)
    lecture_no: Mapped[int | None] = mapped_column(Integer)
    section: Mapped[str | None] = mapped_column(Text)
    # Hash of what the current chunks were built from (see captions_hash); NULL = not chunked.
    chunked_hash: Mapped[str | None] = mapped_column(Text)


class CanvasFile(Base):
    __tablename__ = "files"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "course_id"],
            ["courses.user_id", "courses.course_id"],
            ondelete="CASCADE",
        ),
    )
    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    canvas_file_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    course_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str | None] = mapped_column(Text)


class Chunk(Base):
    __tablename__ = "chunks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "entry_id"],
            ["lectures.user_id", "lectures.entry_id"],
            ondelete="CASCADE",
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text)
    entry_id: Mapped[str] = mapped_column(Text)
    start_sec: Mapped[float] = mapped_column(Float)
    end_sec: Mapped[float] = mapped_column(Float)
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float] | None] = mapped_column(HALFVEC(EMBEDDING_DIM))


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "course_id"],
            ["courses.user_id", "courses.course_id"],
            ondelete="CASCADE",
        ),
    )
    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    doc_id: Mapped[str] = mapped_column(Text, primary_key=True)
    course_id: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    version: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    pages: Mapped[int] = mapped_column(Integer)
    lecture_no: Mapped[int | None] = mapped_column(Integer)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CourseSite(Base):
    __tablename__ = "course_sites"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "course_id"],
            ["courses.user_id", "courses.course_id"],
            ondelete="CASCADE",
        ),
    )
    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    course_id: Mapped[str] = mapped_column(Text, primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    chosen_by: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    found: Mapped[int] = mapped_column(Integer, default=0)
    stored: Mapped[int] = mapped_column(Integer, default=0)
    unchanged: Mapped[int] = mapped_column(Integer, default=0)
    unreadable: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DocChunk(Base):
    __tablename__ = "doc_chunks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "doc_id"],
            ["documents.user_id", "documents.doc_id"],
            ondelete="CASCADE",
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[str] = mapped_column(Text)
    doc_id: Mapped[str] = mapped_column(Text)
    page: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float] | None] = mapped_column(HALFVEC(EMBEDDING_DIM))


def apply_schema() -> None:
    """Apply db/init.sql. It is idempotent (IF NOT EXISTS everywhere), so it is safe to repeat.
    This is needed because Postgres only runs init.sql when the data volume is first created, so
    tables added later would otherwise be missing on an existing volume."""
    with engine.begin() as conn:
        # Both settings are transaction-local. The lock timeout also bounds the advisory lock wait.
        conn.execute(text("SELECT set_config('lock_timeout', :t, true)"), {"t": LOCK_TIMEOUT})
        # Two processes creating the same missing tables at once would collide (IntegrityError
        # on the catalog); the advisory lock makes the second one wait, then find them present.
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": SCHEMA_LOCK_KEY})
        # Raw driver SQL: the file holds several statements (extension, tables, indexes).
        conn.exec_driver_sql(INIT_SQL.read_text())


_schema_ready = False
_schema_lock = threading.Lock()


def ensure_schema() -> None:
    """Apply the schema until one apply has succeeded, then never again. Called at startup and
    before every database use, so if Postgres was down at startup the first request after it
    returns creates the missing tables. Errors propagate (callers map them to 503).

    Only one thread applies at a time; the others fail fast with SchemaBusy rather than queue up
    behind a slow or timing-out apply."""
    global _schema_ready
    if _schema_ready:
        return
    if not _schema_lock.acquire(blocking=False):
        if _schema_ready:  # the other thread finished between the two checks
            return
        raise SchemaBusy
    try:
        if not _schema_ready:
            apply_schema()
            _schema_ready = True
    finally:
        _schema_lock.release()


def _hash_prefix() -> str:
    # Read at call time, so a changed version, model or dimension makes every stored lecture due.
    return f"{chunking.CHUNKER_VERSION}\n{settings.embedding_model}\n{settings.embedding_dim}\n"


# The prefix used before embeddings moved to OpenRouter (version, local model, no dimension). See
# adopt_legacy_hashes.
LEGACY_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"


def _legacy_hash_prefix() -> str:
    return f"{chunking.CHUNKER_VERSION}\n{LEGACY_EMBEDDING_MODEL}\n"


def captions_hash(captions: str) -> str:
    """sha256 (hex) of UTF-8 `version \\n model \\n dim \\n captions`: what the chunks depend on."""
    return hashlib.sha256((_hash_prefix() + captions).encode("utf-8")).hexdigest()


def _hash_of(prefix: str):
    """The same hash computed by Postgres, so "which lectures are due" is one query."""
    prefix_sql = cast(literal(prefix), Text)
    return func.encode(
        func.sha256(func.convert_to(prefix_sql.op("||")(Lecture.captions_srt), "UTF8")), "hex"
    )


def _current_hash():
    return _hash_of(_hash_prefix())


def _is_due():
    return Lecture.chunked_hash.is_distinct_from(_current_hash())


def _has_due_lecture():
    return exists().where(
        Lecture.user_id == Course.user_id, Lecture.course_id == Course.course_id, _is_due()
    )


def _ensure_local_user(session: Session, user_id: str) -> None:
    """Create the placeholder `usr_local` user row when a pre-auth caller uses LOCAL_USER_ID so
    the foreign key on `courses.user_id` is satisfied until Task 4 enforces real auth."""
    if user_id != LOCAL_USER_ID:
        return
    now = datetime.now(UTC)
    session.execute(
        text(
            "INSERT INTO users (id, google_sub, email, name, created_at, last_login_at) "
            "VALUES (:id, :sub, :email, :name, :now, :now) ON CONFLICT (id) DO NOTHING"
        ),
        {
            "id": LOCAL_USER_ID,
            "sub": "local-dev-user",
            "email": "local@ucsd.edu",
            "name": "Local Student",
            "now": now,
        },
    )


def save_sync(payload: SyncPayload, *, user_id: str) -> tuple[str, int]:
    """Upsert the course, its lectures and its files in ONE transaction for `user_id`. Returns
    the course_id and the number of distinct lectures skipped because they belong to another
    course of the same student.

    Nothing is ever deleted: lectures or files missing from the payload stay stored, and
    `files: []` therefore leaves stored files alone. Optional columns use COALESCE so an omitted
    value (e.g. `term`) never erases one stored earlier. `indexed` is only ever set to false here
    (when a lecture is new or its captions changed), never to true.
    A lecture already stored under a different course is not touched at all (no field changes).
    A file's course_id is never overwritten on conflict, but its other fields still update.
    """
    ensure_schema()
    cid = course_id_for(payload.course.canvas_course_id)
    skipped = 0
    # session.begin() commits on success and rolls back on any exception.
    try:
        with Session(engine) as session, session.begin():
            _ensure_local_user(session, user_id)
            course = insert(Course).values(
                user_id=user_id,
                course_id=cid,
                canvas_course_id=payload.course.canvas_course_id,
                code=payload.course.code,
                name=payload.course.name,
                term=payload.course.term,
                term_start=payload.course.term_start,
                term_end=payload.course.term_end,
                instructors=payload.course.instructors,
                sections=payload.course.sections,
                synced_at=payload.synced_at,
            )
            session.execute(
                course.on_conflict_do_update(
                    index_elements=[Course.user_id, Course.course_id],
                    set_={
                        "code": course.excluded.code,
                        "name": course.excluded.name,
                        "term": func.coalesce(course.excluded.term, Course.term),
                        "term_start": func.coalesce(course.excluded.term_start, Course.term_start),
                        "term_end": func.coalesce(course.excluded.term_end, Course.term_end),
                        "instructors": func.coalesce(
                            course.excluded.instructors, Course.instructors
                        ),
                        "sections": func.coalesce(course.excluded.sections, Course.sections),
                        "synced_at": course.excluded.synced_at,
                    },
                )
            )

            # An empty list must not be executed (it would be an INSERT with no values).
            if payload.lectures:
                # One row per entry_id (the last one wins), so a duplicate inside the payload
                # neither errors nor counts twice.
                titles = {lec.entry_id: parse_title(lec.title) for lec in payload.lectures}
                rows = {
                    lec.entry_id: {
                        "user_id": user_id,
                        "entry_id": lec.entry_id,
                        "course_id": cid,
                        "title": lec.title,
                        "lecture_no": titles[lec.entry_id][0],
                        "section": titles[lec.entry_id][1],
                        "recorded_at": lec.recorded_at,
                        "recorded_start": lec.recorded_start,
                        "duration_sec": lec.duration_sec,
                        "media_url": lec.media_url,
                        "captions_srt": lec.captions_srt,
                    }
                    for lec in payload.lectures
                }
                lecture = insert(Lecture)
                stored = session.execute(
                    lecture.on_conflict_do_update(
                        index_elements=[Lecture.user_id, Lecture.entry_id],
                        # A lecture stored under another course of this student is left completely
                        # untouched. Such rows are not updated, so they are absent from RETURNING.
                        where=Lecture.course_id == lecture.excluded.course_id,
                        set_={
                            "title": lecture.excluded.title,
                            "lecture_no": lecture.excluded.lecture_no,
                            "section": lecture.excluded.section,
                            "recorded_at": func.coalesce(
                                lecture.excluded.recorded_at, Lecture.recorded_at
                            ),
                            "recorded_start": func.coalesce(
                                lecture.excluded.recorded_start, Lecture.recorded_start
                            ),
                            "duration_sec": lecture.excluded.duration_sec,
                            "media_url": lecture.excluded.media_url,
                            "captions_srt": lecture.excluded.captions_srt,
                        },
                    ).returning(Lecture.entry_id),
                    list(rows.values()),
                )
                skipped_ids = rows.keys() - set(stored.scalars().all())
                skipped = len(skipped_ids)
                if skipped_ids:
                    owners = session.execute(
                        select(Lecture.entry_id, Lecture.course_id).where(
                            Lecture.user_id == user_id, Lecture.entry_id.in_(skipped_ids)
                        )
                    ).all()
                    for entry_id, owner in owners:
                        # Ids only: never titles or captions.
                        log.warning(
                            "lecture %s belongs to course %s; sync of course %s skipped it",
                            entry_id,
                            owner,
                            cid,
                        )

            # Never claim "indexed" while a lecture is new or has changed captions. An unchanged
            # re-sync has nothing due, so `indexed` is left as it was.
            session.execute(
                update(Course)
                .where(Course.user_id == user_id, Course.course_id == cid, _has_due_lecture())
                .values(indexed=False)
            )

            # `files: []` skips this block, which is what keeps stored files.
            if payload.files:
                file = insert(CanvasFile)
                session.execute(
                    file.on_conflict_do_update(
                        index_elements=[CanvasFile.user_id, CanvasFile.canvas_file_id],
                        set_={
                            "name": file.excluded.name,
                            "content_type": func.coalesce(
                                file.excluded.content_type, CanvasFile.content_type
                            ),
                        },
                    ),
                    [
                        {
                            "user_id": user_id,
                            "canvas_file_id": f.canvas_file_id,
                            "course_id": cid,
                            "name": f.name,
                            "content_type": f.content_type,
                        }
                        for f in payload.files
                    ],
                )
    except DataError as exc:
        # Only sqlstate is logged; the rest of the exception can hold captions. A driver-side
        # refusal (NUL byte) has no sqlstate.
        log.warning(
            "value rejected by the database (sqlstate=%s)", getattr(exc.orig, "sqlstate", None)
        )
        raise ValueRejected from None
    return cid, skipped


def list_courses(*, user_id: str) -> list[CourseSummary]:
    ensure_schema()
    stmt = (
        select(
            Course.course_id,
            Course.code,
            Course.name,
            func.count(Lecture.entry_id),
            Course.indexed,
        )
        .outerjoin(
            Lecture,
            and_(Lecture.user_id == Course.user_id, Lecture.course_id == Course.course_id),
        )
        .where(Course.user_id == user_id)
        .group_by(Course.user_id, Course.course_id)
        .order_by(Course.course_id)
    )
    with Session(engine) as session:
        rows = session.execute(stmt).all()
    return [
        CourseSummary(course_id=r[0], code=r[1], name=r[2], lectures=r[3], indexed=r[4])
        for r in rows
    ]


def list_lecture_statuses(course_id: str, *, user_id: str) -> list[LectureStatus]:
    """Each stored lecture of the course with whether it has captions, ordered by entry_id. The
    caption text itself is never loaded: Postgres computes the flag."""
    ensure_schema()
    has_captions = (func.coalesce(func.length(Lecture.captions_srt), 0) > 0).label("has_captions")
    stmt = (
        select(Lecture.entry_id, has_captions)
        .where(Lecture.user_id == user_id, Lecture.course_id == course_id)
        .order_by(Lecture.entry_id.collate("C"))
    )
    with Session(engine) as session:
        return [LectureStatus(entry_id=r[0], has_captions=r[1]) for r in session.execute(stmt)]


def get_course(course_id: str, *, user_id: str) -> CourseDetail | None:
    """The course with its details and every stored lecture (no captions), or None. Lectures are
    ordered by number, then recording date, then entry_id; `indexed` is per lecture: its chunks
    were built from its current captions."""
    if "\x00" in course_id:
        return None
    ensure_schema()
    lecture_indexed = Lecture.chunked_hash.is_not_distinct_from(_current_hash()).label("indexed")
    with Session(engine) as session:
        course = session.get(Course, (user_id, course_id))
        if course is None:
            return None
        rows = session.execute(
            select(
                Lecture.entry_id,
                Lecture.title,
                Lecture.lecture_no,
                Lecture.section,
                Lecture.recorded_at,
                Lecture.recorded_start,
                Lecture.duration_sec,
                Lecture.media_url,
                lecture_indexed,
            )
            .where(Lecture.user_id == user_id, Lecture.course_id == course_id)
            .order_by(
                Lecture.lecture_no.asc().nulls_last(),
                Lecture.recorded_start.asc().nulls_last(),
                Lecture.recorded_at.asc().nulls_last(),
                Lecture.entry_id.collate("C"),
            )
        ).all()
        return CourseDetail(
            course_id=course.course_id,
            canvas_course_id=course.canvas_course_id,
            code=course.code,
            name=course.name,
            term=course.term,
            term_start=course.term_start,
            term_end=course.term_end,
            instructors=course.instructors or [],
            sections=course.sections or [],
            synced_at=course.synced_at.astimezone(UTC),
            indexed=course.indexed,
            lectures=[
                LectureInfo(
                    entry_id=r[0],
                    title=r[1],
                    lecture_no=r[2],
                    section=r[3],
                    recorded_at=r[4],
                    # Postgres returns the session's time zone; the contract promises UTC.
                    recorded_start=r[5].astimezone(UTC) if r[5] else None,
                    duration_sec=r[6],
                    media_url=r[7],
                    indexed=bool(r[8]),
                )
                for r in rows
            ],
        )


def save_lectures(course_id: str, rows: list[dict], *, user_id: str) -> list[str]:
    """Upsert lectures that did not come from a Canvas sync (YouTube) into an existing course.
    Each row has entry_id, title, duration_sec, media_url and captions_srt. Returns the entry ids
    stored; a lecture already stored under another course of this student is left alone and is
    not returned. Marks the course not indexed when something is now due, like save_sync."""
    ensure_schema()
    if not rows:
        return []
    values = {}
    for r in rows:
        number, section = parse_title(r["title"])
        values[r["entry_id"]] = {
            "user_id": user_id,
            "course_id": course_id,
            "lecture_no": number,
            "section": section,
            "recorded_at": None,
            "recorded_start": None,
            **r,
        }
    try:
        with Session(engine) as session, session.begin():
            lecture = insert(Lecture)
            stored = session.execute(
                lecture.on_conflict_do_update(
                    index_elements=[Lecture.user_id, Lecture.entry_id],
                    where=Lecture.course_id == lecture.excluded.course_id,
                    set_={
                        "title": lecture.excluded.title,
                        "lecture_no": lecture.excluded.lecture_no,
                        "section": lecture.excluded.section,
                        "duration_sec": lecture.excluded.duration_sec,
                        "media_url": lecture.excluded.media_url,
                        "captions_srt": lecture.excluded.captions_srt,
                    },
                ).returning(Lecture.entry_id),
                list(values.values()),
            )
            ids = list(stored.scalars().all())
            session.execute(
                update(Course)
                .where(Course.user_id == user_id, Course.course_id == course_id, _has_due_lecture())
                .values(indexed=False)
            )
    except DataError as exc:
        log.warning(
            "value rejected by the database (sqlstate=%s)", getattr(exc.orig, "sqlstate", None)
        )
        raise ValueRejected from None
    return ids


def delete_lecture(course_id: str, entry_id: str, *, user_id: str) -> bool:
    """Remove one lecture of the course and its chunks. False if the course has no such lecture."""
    ensure_schema()
    with Session(engine) as session, session.begin():
        gone = session.execute(
            delete(Lecture).where(
                Lecture.user_id == user_id,
                Lecture.entry_id == entry_id,
                Lecture.course_id == course_id,
            )
        ).rowcount
    return bool(gone)


def course_exists(course_id: str, *, user_id: str) -> bool:
    if "\x00" in course_id:
        return False  # cannot exist, and the driver refuses to send it; answered as not found
    ensure_schema()
    with Session(engine) as session:
        found = session.execute(
            select(Course.course_id).where(Course.user_id == user_id, Course.course_id == course_id)
        )
        return found.first() is not None


# --- ingestion ---


def due_lecture_ids(course_id: str, *, user_id: str) -> list[str]:
    """Lectures of the course whose chunks are missing or were built from other captions."""
    ensure_schema()
    with Session(engine) as session:
        stmt = select(Lecture.entry_id).where(
            Lecture.user_id == user_id, Lecture.course_id == course_id, _is_due()
        )
        return list(session.execute(stmt.order_by(Lecture.entry_id)).scalars())


def lecture_captions(entry_id: str, *, user_id: str) -> str | None:
    with Session(engine) as session:
        stmt = select(Lecture.captions_srt).where(
            Lecture.user_id == user_id, Lecture.entry_id == entry_id
        )
        return session.execute(stmt).scalar_one_or_none()


def replace_chunks(
    entry_id: str,
    captions_hash_: str,
    chunks: list[ChunkData],
    vectors: list[list[float]],
    *,
    user_id: str,
) -> bool:
    """Replace a lecture's chunks in one transaction. Returns False (and writes nothing) if the
    chunks are already current, or if the captions changed since they were read; in the second
    case the lecture stays due for the next run.

    The lecture row is locked first, so overlapping ingestions of the same lecture run one after
    the other and the second one sees the first one's result instead of adding duplicates."""
    with Session(engine) as session, session.begin():
        row = session.execute(
            select(Lecture.chunked_hash, _current_hash())
            .where(Lecture.user_id == user_id, Lecture.entry_id == entry_id)
            .with_for_update()
        ).one_or_none()
        if row is None:
            return False
        stored_hash, current_hash = row
        if current_hash != captions_hash_ or stored_hash == captions_hash_:
            return False
        session.execute(delete(Chunk).where(Chunk.user_id == user_id, Chunk.entry_id == entry_id))
        if chunks:
            session.execute(
                insert(Chunk),
                [
                    {
                        "user_id": user_id,
                        "entry_id": entry_id,
                        "start_sec": c.start,
                        "end_sec": c.end,
                        "text": c.text,
                        "embedding": v,
                    }
                    for c, v in zip(chunks, vectors, strict=True)
                ],
            )
        session.execute(
            update(Lecture)
            .where(Lecture.user_id == user_id, Lecture.entry_id == entry_id)
            .values(chunked_hash=captions_hash_)
        )
    return True


def refresh_indexed(course_id: str, *, user_id: str) -> None:
    """indexed = the course has lectures and none of them is due."""
    has_lectures = exists().where(
        Lecture.user_id == Course.user_id, Lecture.course_id == Course.course_id
    )
    with Session(engine) as session, session.begin():
        # Wait for a sync that is still writing this course, THEN look at the lectures. A single
        # UPDATE that blocks on the row would resume with its old view of the lectures and could
        # mark the course indexed while a newly synced lecture is due.
        session.execute(
            select(Course.course_id)
            .where(Course.user_id == user_id, Course.course_id == course_id)
            .with_for_update()
        ).first()
        session.execute(
            update(Course)
            .where(Course.user_id == user_id, Course.course_id == course_id)
            .values(indexed=and_(has_lectures, ~_has_due_lecture()))
        )


# --- search ---


@dataclass(frozen=True)
class ChunkHit:
    entry_id: str
    lecture_title: str
    lecture_no: int | None
    media_url: str
    start_sec: float
    end_sec: float
    text: str
    distance: float  # cosine distance to the question; smaller is closer
    # Set for a page of a document (slides). Then entry_id is the doc_id, lecture_title the
    # document's name, media_url its link, and start_sec = end_sec = the page number.
    page: int | None = None
    # The day the lecture was recorded, when known. Shown to the model so a question that names
    # a date ("what was covered on Dec 2") can be matched to the lecture's passages.
    recorded_at: date | None = None


# --- documents (slides) ---


# --- OCR cache and daily budget (tables ocr_pages and ocr_usage, see init.sql) ---


def ocr_cached(content_hash: str, pages: list[int], *, user_id: str) -> dict[int, str]:
    """The OCR text this student already has for these 0-based pages of this file hash."""
    if not pages:
        return {}
    ensure_schema()
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT page, text FROM ocr_pages "
                "WHERE user_id = :u AND content_hash = :h AND page = ANY(:p)"
            ),
            {"u": user_id, "h": content_hash, "p": pages},
        ).all()
    return {page: body for page, body in rows}


def ocr_cache_put(content_hash: str, rows: list[tuple[int, str, str]], *, user_id: str) -> None:
    """Remember (page, text, model) rows. A page that is already cached is left as it is."""
    if not rows:
        return
    ensure_schema()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ocr_pages (user_id, content_hash, page, text, model) "
                "VALUES (:u, :h, :page, :text, :model) ON CONFLICT DO NOTHING"
            ),
            [
                {"u": user_id, "h": content_hash, "page": p, "text": t, "model": m}
                for p, t, m in rows
            ],
        )


def ocr_reserve(
    course_id: str,
    wanted: int,
    *,
    user_id: str,
    course_limit: int,
    student_limit: int,
    day: date | None = None,
) -> tuple[int, str | None]:
    """Reserve up to `wanted` OCR pages for today (UTC) and return (granted, limit), where limit
    is "course" or "student" when that daily limit cut the grant below `wanted`, else None.

    Atomic: the student's `users` row is locked (FOR NO KEY UPDATE) for the transaction, so two
    uploads of the same student, in the same or different courses, take turns and cannot both
    see the same remaining budget. Pages are counted as used when reserved, whether or not the
    calls later succeed (a failed call was still paid for)."""
    if wanted <= 0:
        return 0, None
    ensure_schema()
    day = day or datetime.now(UTC).date()
    with engine.begin() as conn:
        conn.execute(
            text("SELECT 1 FROM users WHERE id = :u FOR NO KEY UPDATE"), {"u": user_id}
        ).all()
        conn.execute(
            text(
                "INSERT INTO ocr_usage (user_id, course_id, day) VALUES (:u, :c, :d) "
                "ON CONFLICT DO NOTHING"
            ),
            {"u": user_id, "c": course_id, "d": day},
        )
        course_used, student_used = conn.execute(
            text(
                "SELECT COALESCE(sum(pages) FILTER (WHERE course_id = :c), 0), "
                "COALESCE(sum(pages), 0) FROM ocr_usage WHERE user_id = :u AND day = :d"
            ),
            {"u": user_id, "c": course_id, "d": day},
        ).one()
        course_left = max(0, course_limit - int(course_used))
        student_left = max(0, student_limit - int(student_used))
        granted = min(wanted, course_left, student_left)
        if granted:
            conn.execute(
                text(
                    "UPDATE ocr_usage SET pages = pages + :n "
                    "WHERE user_id = :u AND course_id = :c AND day = :d"
                ),
                {"n": granted, "u": user_id, "c": course_id, "d": day},
            )
    if granted == wanted:
        return granted, None
    return granted, "student" if student_left <= course_left else "course"


def ocr_release(course_id: str, pages: int, *, user_id: str, day: date | None = None) -> None:
    """Give back reserved pages that were never sent (the pages could not be rendered)."""
    if pages <= 0:
        return
    ensure_schema()
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE ocr_usage SET pages = GREATEST(0, pages - :n) "
                "WHERE user_id = :u AND course_id = :c AND day = :d"
            ),
            {"n": pages, "u": user_id, "c": course_id, "d": day or datetime.now(UTC).date()},
        )


def ocr_record_usage(
    course_id: str,
    *,
    user_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    reasoning_tokens: int,
    cost_usd: float,
    day: date | None = None,
) -> None:
    """Add what the OCR calls used to today's row (created by ocr_reserve)."""
    ensure_schema()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ocr_usage (user_id, course_id, day, prompt_tokens, "
                "completion_tokens, reasoning_tokens, cost_usd) "
                "VALUES (:u, :c, :d, :p, :o, :r, :cost) "
                "ON CONFLICT (user_id, course_id, day) DO UPDATE SET "
                "prompt_tokens = ocr_usage.prompt_tokens + EXCLUDED.prompt_tokens, "
                "completion_tokens = ocr_usage.completion_tokens + EXCLUDED.completion_tokens, "
                "reasoning_tokens = ocr_usage.reasoning_tokens + EXCLUDED.reasoning_tokens, "
                "cost_usd = ocr_usage.cost_usd + EXCLUDED.cost_usd"
            ),
            {
                "u": user_id,
                "c": course_id,
                "d": day or datetime.now(UTC).date(),
                "p": prompt_tokens,
                "o": completion_tokens,
                "r": reasoning_tokens,
                "cost": round(cost_usd, 6),
            },
        )


def ocr_usage_today(*, user_id: str, course_id: str | None = None) -> int:
    """Pages reserved today (UTC) by this student, or by this student in one course."""
    ensure_schema()
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(
                    "SELECT COALESCE(sum(pages), 0) FROM ocr_usage WHERE user_id = :u "
                    "AND day = :d AND (CAST(:c AS TEXT) IS NULL OR course_id = :c)"
                ),
                {"u": user_id, "d": datetime.now(UTC).date(), "c": course_id},
            ).scalar_one()
        )


def save_document(
    course_id: str,
    doc_id: str,
    *,
    source: str,
    name: str,
    url: str,
    version: str,
    content_hash: str,
    pages: int,
    chunks: list[tuple[int, str]],
    lecture_no: int | None = None,
    user_id: str,
) -> None:
    """Store a document and replace its chunks (without embeddings) in one transaction. A
    doc_id that belongs to another course of the same student is refused with ValueRejected."""
    ensure_schema()
    values = {
        "course_id": course_id,
        "source": source,
        "name": name,
        "url": url,
        "version": version,
        "content_hash": content_hash,
        "pages": pages,
        "lecture_no": lecture_no,
        "synced_at": datetime.now(UTC),
    }
    try:
        with Session(engine) as session, session.begin():
            owner = session.execute(
                select(Document.course_id)
                .where(Document.user_id == user_id, Document.doc_id == doc_id)
                .with_for_update()
            ).scalar_one_or_none()
            if owner is not None and owner != course_id:
                raise ValueRejected
            stmt = insert(Document).values(user_id=user_id, doc_id=doc_id, **values)
            session.execute(
                stmt.on_conflict_do_update(index_elements=["user_id", "doc_id"], set_=values)
            )
            session.execute(
                delete(DocChunk).where(DocChunk.user_id == user_id, DocChunk.doc_id == doc_id)
            )
            if chunks:
                session.execute(
                    insert(DocChunk),
                    [
                        {"user_id": user_id, "doc_id": doc_id, "page": page, "text": text_}
                        for page, text_ in chunks
                    ],
                )
    except DataError:
        raise ValueRejected from None


def delete_document(course_id: str, doc_id: str, *, user_id: str) -> bool:
    """Remove one of the course's documents and its chunks. False if the course has no such
    document (another course's document is never touched)."""
    ensure_schema()
    with Session(engine) as session, session.begin():
        gone = session.execute(
            delete(Document).where(
                Document.user_id == user_id,
                Document.doc_id == doc_id,
                Document.course_id == course_id,
            )
        ).rowcount
    return bool(gone)


def course_facts(
    course_id: str, *, user_id: str
) -> tuple[str, str, str | None, list[str], list[date]] | None:
    """(code, name, term, instructors, lecture dates) of a synced course, or None."""
    if "\x00" in course_id:
        return None
    ensure_schema()
    with Session(engine) as session:
        course = session.get(Course, (user_id, course_id))
        if course is None:
            return None
        dates = session.execute(
            select(Lecture.recorded_at)
            .where(
                Lecture.user_id == user_id,
                Lecture.course_id == course_id,
                Lecture.recorded_at.is_not(None),
            )
            .distinct()
        ).scalars()
        return course.code, course.name, course.term, list(course.instructors or []), list(dates)


def _site_info(site: CourseSite) -> SiteInfo:
    return SiteInfo(
        url=site.url,
        title=site.title,
        chosen_by=site.chosen_by,
        status=site.status,
        found=site.found,
        stored=site.stored,
        unchanged=site.unchanged,
        unreadable=site.unreadable,
        failed=site.failed,
    )


def get_site(course_id: str, *, user_id: str) -> SiteInfo | None:
    ensure_schema()
    with Session(engine) as session:
        site = session.get(CourseSite, (user_id, course_id))
        return _site_info(site) if site else None


def set_site(course_id: str, url: str, title: str, chosen_by: str, *, user_id: str) -> SiteInfo:
    """Record the course's website (status "syncing", counts reset). Choosing another site
    removes the documents that came from the old one."""
    ensure_schema()
    with Session(engine) as session, session.begin():
        site = session.get(CourseSite, (user_id, course_id), with_for_update=True)
        if site is not None and site.url != url:
            session.execute(
                delete(Document).where(
                    Document.user_id == user_id,
                    Document.course_id == course_id,
                    Document.source == "web",
                )
            )
        if site is None:
            site = CourseSite(user_id=user_id, course_id=course_id)
            session.add(site)
        site.url, site.title, site.chosen_by, site.status = url, title[:200], chosen_by, "syncing"
        site.found = site.stored = site.unchanged = site.unreadable = site.failed = 0
        site.updated_at = datetime.now(UTC)
        session.flush()
        return _site_info(site)


def update_site(
    course_id: str,
    url: str,
    status: str,
    counts: dict[str, int],
    *,
    user_id: str,
) -> bool:
    """Progress of a site sync. Ignored, and False, if the course has since moved to another
    site or forgotten this one."""
    ensure_schema()
    with Session(engine) as session, session.begin():
        return bool(
            session.execute(
                update(CourseSite)
                .where(
                    CourseSite.user_id == user_id,
                    CourseSite.course_id == course_id,
                    CourseSite.url == url,
                )
                .values(status=status, updated_at=datetime.now(UTC), **counts)
            ).rowcount
        )


def delete_site(course_id: str, *, user_id: str) -> bool:
    """Forget the course's website and the documents that came from it."""
    ensure_schema()
    with Session(engine) as session, session.begin():
        session.execute(
            delete(Document).where(
                Document.user_id == user_id,
                Document.course_id == course_id,
                Document.source == "web",
            )
        )
        return bool(
            session.execute(
                delete(CourseSite).where(
                    CourseSite.user_id == user_id, CourseSite.course_id == course_id
                )
            ).rowcount
        )


def delete_web_documents_except(course_id: str, keep: set[str], *, user_id: str) -> int:
    """Remove web documents of the course that the site no longer posts."""
    ensure_schema()
    with Session(engine) as session, session.begin():
        return session.execute(
            delete(Document).where(
                Document.user_id == user_id,
                Document.course_id == course_id,
                Document.source == "web",
                Document.doc_id.not_in(keep or {""}),
            )
        ).rowcount


def rename_documents(tidy: Callable[[str], str]) -> int:
    """Give every stored document the name `tidy` makes of it, for names stored before a rule
    for them changed. Returns how many changed."""
    ensure_schema()
    with Session(engine) as session, session.begin():
        changed = 0
        rows = session.execute(select(Document.user_id, Document.doc_id, Document.name)).all()
        for uid, doc_id, name in rows:
            if (new := tidy(name)) != name:
                session.execute(
                    update(Document)
                    .where(Document.user_id == uid, Document.doc_id == doc_id)
                    .values(name=new)
                )
                changed += 1
        return changed


def list_documents(course_id: str, *, user_id: str) -> list[DocumentInfo]:
    """The course's documents, by name. `indexed` is true when every chunk has its embedding."""
    ensure_schema()
    pending = (
        exists().where(
            DocChunk.user_id == Document.user_id,
            DocChunk.doc_id == Document.doc_id,
            DocChunk.embedding.is_(None),
        )
    ).label("pending")
    stmt = (
        select(Document, pending)
        .where(Document.user_id == user_id, Document.course_id == course_id)
        .order_by(Document.name, Document.doc_id)
    )
    with Session(engine) as session:
        return [
            DocumentInfo(
                doc_id=d.doc_id,
                source=d.source,
                name=d.name,
                url=d.url,
                pages=d.pages,
                version=d.version,
                lecture_no=d.lecture_no,
                indexed=not is_pending,
            )
            for d, is_pending in session.execute(stmt).all()
        ]


def doc_chunks_without_embedding(doc_id: str, limit: int, *, user_id: str) -> list[tuple[int, str]]:
    stmt = (
        select(DocChunk.id, DocChunk.text)
        .where(
            DocChunk.user_id == user_id,
            DocChunk.doc_id == doc_id,
            DocChunk.embedding.is_(None),
        )
        .order_by(DocChunk.id)
        .limit(limit)
    )
    with Session(engine) as session:
        return [(r[0], r[1]) for r in session.execute(stmt).all()]


def set_doc_embeddings(rows: list[tuple[int, list[float]]]) -> None:
    """Store vectors for document chunks: one transaction, one batched UPDATE by primary key."""
    if not rows:
        return
    with Session(engine) as session, session.begin():
        session.execute(update(DocChunk), [{"id": i, "embedding": v} for i, v in rows])


# --- backfill: embeddings that are NULL (after the move to halfvec(1536)) ---


def _backfill_model(kind: str):
    if kind == "chunks":
        return Chunk
    if kind == "doc_chunks":
        return DocChunk
    raise ValueError(kind)


def courses_to_backfill() -> list[tuple[str, str]]:
    """(user_id, course_id) of every course, for any student, that has a chunk or document chunk
    without an embedding, or a lecture still carrying the pre-OpenRouter hash. Sorted."""
    ensure_schema()
    legacy_lecture = Lecture.chunked_hash == _hash_of(_legacy_hash_prefix())
    queries = [
        select(Lecture.user_id, Lecture.course_id)
        .join(Chunk, and_(Chunk.user_id == Lecture.user_id, Chunk.entry_id == Lecture.entry_id))
        .where(Chunk.embedding.is_(None)),
        select(Document.user_id, Document.course_id)
        .join(
            DocChunk,
            and_(DocChunk.user_id == Document.user_id, DocChunk.doc_id == Document.doc_id),
        )
        .where(DocChunk.embedding.is_(None)),
        select(Lecture.user_id, Lecture.course_id).where(legacy_lecture),
    ]
    found: set[tuple[str, str]] = set()
    with Session(engine) as session:
        for stmt in queries:
            found.update((r[0], r[1]) for r in session.execute(stmt.distinct()).all())
    return sorted(found)


def rows_without_embedding(
    kind: str, course_id: str, after_id: int, limit: int, *, user_id: str
) -> list[tuple[int, str]]:
    """(id, text) of up to `limit` chunks ("chunks") or document chunks ("doc_chunks") of one
    course with no embedding and an id above `after_id`, in id order."""
    model = _backfill_model(kind)
    if model is Chunk:
        owner = (Lecture, Lecture.entry_id == Chunk.entry_id)
        in_course = Lecture.course_id == course_id
    else:
        owner = (Document, Document.doc_id == DocChunk.doc_id)
        in_course = Document.course_id == course_id
    stmt = (
        select(model.id, model.text)
        .join(owner[0], and_(owner[0].user_id == model.user_id, owner[1]))
        .where(model.user_id == user_id, in_course, model.embedding.is_(None), model.id > after_id)
        .order_by(model.id)
        .limit(limit)
    )
    with Session(engine) as session:
        return [(r[0], r[1]) for r in session.execute(stmt).all()]


def set_embeddings(kind: str, rows: list[tuple[int, list[float]]]) -> None:
    """Store vectors for chunks or document chunks by id: one transaction, one batched UPDATE. A
    row deleted meanwhile (a re-sync replaced it) is simply not updated."""
    if not rows:
        return
    model = _backfill_model(kind)
    with Session(engine) as session, session.begin():
        session.execute(update(model), [{"id": i, "embedding": v} for i, v in rows])


def adopt_legacy_hashes(course_id: str, *, user_id: str) -> int:
    """Before the move to OpenRouter embeddings, a lecture's hash was sha256(version, local model,
    captions); it now also holds the model and the dimension, so every old lecture looks due. Its
    chunks (same text, same chunker) only lacked vectors. Once none of a lecture's chunks lacks
    one, give the lecture its current hash so it is not embedded a second time by the next sync.
    A lecture whose captions or chunker version changed has a different old hash and stays due.
    Returns the number of lectures adopted."""
    ensure_schema()
    missing = exists().where(
        Chunk.user_id == Lecture.user_id,
        Chunk.entry_id == Lecture.entry_id,
        Chunk.embedding.is_(None),
    )
    with Session(engine) as session, session.begin():
        return session.execute(
            update(Lecture)
            .where(
                Lecture.user_id == user_id,
                Lecture.course_id == course_id,
                Lecture.chunked_hash == _hash_of(_legacy_hash_prefix()),
                ~missing,
            )
            .values(chunked_hash=_current_hash())
        ).rowcount


def search_doc_chunks(
    course_id: str, query_vector: list[float], limit: int, *, user_id: str
) -> list[ChunkHit]:
    """The `limit` document chunks of one course closest to the vector, closest first. An exact
    scan: a course has a few thousand slide chunks at most, far fewer than caption chunks."""
    ensure_schema()
    distance = DocChunk.embedding.cosine_distance(query_vector).label("distance")
    stmt = (
        select(
            Document.doc_id,
            Document.name,
            Document.url,
            DocChunk.page,
            DocChunk.text,
            distance,
        )
        .join(
            Document,
            and_(Document.user_id == DocChunk.user_id, Document.doc_id == DocChunk.doc_id),
        )
        .where(
            Document.user_id == user_id,
            Document.course_id == course_id,
            DocChunk.embedding.is_not(None),
        )
        .order_by(distance)
        .limit(limit)
    )
    with Session(engine) as session, session.begin():
        session.execute(text("SELECT set_config('enable_indexscan', 'off', true)"))
        rows = session.execute(stmt).all()
    return [
        ChunkHit(doc_id, name, None, url, float(page), float(page), text_, dist, page=page)
        for doc_id, name, url, page, text_, dist in rows
    ]


def lecture_chunks(entry_id: str, *, user_id: str) -> list[ChunkHit]:
    """Every chunk of one lecture, in the order it was said. For the study tools, which read a
    whole lecture instead of searching it; `distance` is 0 because nothing was searched."""
    ensure_schema()
    stmt = (
        select(
            Chunk.entry_id,
            Lecture.title,
            Lecture.lecture_no,
            Lecture.media_url,
            Chunk.start_sec,
            Chunk.end_sec,
            Chunk.text,
        )
        .join(Lecture, and_(Lecture.user_id == Chunk.user_id, Lecture.entry_id == Chunk.entry_id))
        .where(Chunk.user_id == user_id, Chunk.entry_id == entry_id)
        .order_by(Chunk.start_sec)
    )
    with Session(engine) as session:
        return [ChunkHit(*row, 0.0) for row in session.execute(stmt).all()]


def lecture_course(entry_id: str, *, user_id: str) -> str | None:
    ensure_schema()
    with Session(engine) as session:
        lecture = session.get(Lecture, (user_id, entry_id))
        return lecture.course_id if lecture else None


def course_pages(
    course_id: str, limit: int = 6_001, *, user_id: str
) -> list[tuple[str, str, str, int, str]]:
    """Every document chunk of a course as (doc_id, name, url, page, text), page by page."""
    ensure_schema()
    stmt = (
        select(Document.doc_id, Document.name, Document.url, DocChunk.page, DocChunk.text)
        .join(
            Document,
            and_(Document.user_id == DocChunk.user_id, Document.doc_id == DocChunk.doc_id),
        )
        .where(Document.user_id == user_id, Document.course_id == course_id)
        .order_by(Document.doc_id, DocChunk.page, DocChunk.id)
        .limit(limit)
    )
    with Session(engine) as session:
        return [tuple(row) for row in session.execute(stmt).all()]


def lecture_exists(entry_id: str, *, user_id: str) -> bool:
    ensure_schema()
    with Session(engine) as session:
        return session.get(Lecture, (user_id, entry_id)) is not None


def _version_at_least(version: str, major: int, minor: int) -> bool:
    try:
        parts = tuple(int(p) for p in version.split(".")[:2])
    except ValueError:
        return False
    return parts >= (major, minor)


_warned_old_pgvector = False


def _search_statement(
    course_id: str,
    query_vector: list[float],
    limit: int,
    entry_id: str | None = None,
    *,
    user_id: str,
):
    distance = Chunk.embedding.cosine_distance(query_vector).label("distance")
    return (
        select(
            Chunk.entry_id,
            Lecture.title,
            Lecture.lecture_no,
            Lecture.media_url,
            Chunk.start_sec,
            Chunk.end_sec,
            Chunk.text,
            distance,
            Lecture.recorded_at,
        )
        .join(Lecture, and_(Lecture.user_id == Chunk.user_id, Lecture.entry_id == Chunk.entry_id))
        .where(
            Lecture.user_id == user_id,
            Lecture.course_id == course_id,
            Chunk.embedding.is_not(None),
            *([Chunk.entry_id == entry_id] if entry_id else []),
        )
        .order_by(distance)
        .limit(limit)
    )


def _to_hits(rows) -> list[ChunkHit]:
    # An index scan with iterative scanning can return rows slightly out of order, so sort.
    hits = (ChunkHit(*r[:8], recorded_at=r[8] if len(r) > 8 else None) for r in rows)
    return sorted(hits, key=lambda h: h.distance)


def find_lectures(
    course_id: str,
    *,
    numbers: frozenset[int] = frozenset(),
    days: frozenset[tuple[int, int]] = frozenset(),
    latest: bool = False,
    limit: int = 8,
    user_id: str,
) -> list[str]:
    """The entry ids of a course's lectures that a question names: by lecture number, by
    (month, day) of recording (any year, since a course spans one term), or the most recently
    recorded day. A lecture recorded for two sections gives two entries. At most `limit`."""
    if not (numbers or days or latest):
        return []
    ensure_schema()
    owned = and_(Lecture.user_id == user_id, Lecture.course_id == course_id)
    named = []
    if numbers:
        named.append(Lecture.lecture_no.in_(sorted(numbers)))
    for month, day in sorted(days):
        named.append(
            and_(
                func.extract("month", Lecture.recorded_at) == month,
                func.extract("day", Lecture.recorded_at) == day,
            )
        )
    with Session(engine) as session:
        if latest:
            newest = session.execute(select(func.max(Lecture.recorded_at)).where(owned)).scalar()
            if newest is not None:
                named.append(Lecture.recorded_at == newest)
        if not named:
            return []
        stmt = (
            select(Lecture.entry_id)
            .where(owned, or_(*named))
            .order_by(Lecture.lecture_no.asc().nulls_last(), Lecture.entry_id.collate("C"))
            .limit(limit)
        )
        return list(session.execute(stmt).scalars())


def search_chunks(
    course_id: str,
    query_vector: list[float],
    limit: int,
    entry_id: str | None = None,
    *,
    user_id: str,
) -> list[ChunkHit]:
    """The `limit` chunks of one course closest to the vector (cosine), closest first. With
    `entry_id`, only that lecture's chunks."""
    global _warned_old_pgvector
    ensure_schema()
    stmt = _search_statement(course_id, query_vector, limit, entry_id, user_id=user_id)
    with Session(engine) as session, session.begin():
        # Settings last for this transaction only. The index scan reads ef_search candidates and
        # the course filter is applied afterwards, so a small ef_search under-returns.
        ef = min(max(limit, 40), 1000)
        session.execute(text("SELECT set_config('hnsw.ef_search', :v, true)"), {"v": str(ef)})
        version = session.execute(
            text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        ).scalar()
        if version and _version_at_least(version, 0, 8):
            # Keep scanning the index until `limit` rows pass the course filter (pgvector 0.8+).
            session.execute(text("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)"))
        elif not _warned_old_pgvector:
            _warned_old_pgvector = True
            log.warning(
                "pgvector %s has no iterative index scan; searches may under-return", version
            )
        rows = session.execute(stmt).all()
        if len(rows) < limit:
            # Either the course has fewer chunks than asked for (the exact scan is cheap), or the
            # index gave up early (hnsw.max_scan_tuples) in a database with many courses. Scan
            # exactly, so "no rows" really means no embedded chunks.
            session.execute(text("SELECT set_config('enable_indexscan', 'off', true)"))
            exact = session.execute(stmt).all()
            if len(exact) > len(rows):
                log.info(
                    "vector index returned %d of %d rows; used an exact scan", len(rows), limit
                )
            rows = exact
    return _to_hits(rows)
