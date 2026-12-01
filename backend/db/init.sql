-- Runs once when the Postgres container is first created, and is also applied by the backend at
-- startup and on first database use (app/db.py), so every statement must stay idempotent.
CREATE EXTENSION IF NOT EXISTS vector;

-- Students. A Google account has `google_sub` (Google's permanent, non-secret subject id); an
-- email + password account has `password_hash` (scrypt, see app/passwords.py) and no google_sub.
-- No Google OAuth access/refresh tokens and no plain passwords are stored.
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,              -- opaque "usr_<random>" id
    google_sub    TEXT UNIQUE,
    email         TEXT NOT NULL UNIQUE,          -- lowercased email
    name          TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    last_login_at TIMESTAMPTZ NOT NULL,
    password_hash TEXT
);

ALTER TABLE users ALTER COLUMN google_sub DROP NOT NULL;
ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT;

-- Active web cookie sessions ("web") and Chrome extension bearer tokens ("extension").
-- Only the SHA-256 hash of each 256-bit random token is stored so a DB dump cannot hijack logins.
CREATE TABLE IF NOT EXISTS sessions (
    id               TEXT PRIMARY KEY,                 -- opaque "ses_<random>" id
    user_id          TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash       TEXT NOT NULL UNIQUE,
    kind             TEXT NOT NULL CHECK (kind IN ('web', 'extension')),
    session_group_id TEXT,                             -- links paired web + extension sessions in one browser
    expires_at       TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL
);

ALTER TABLE sessions ADD COLUMN IF NOT EXISTS session_group_id TEXT;

CREATE INDEX IF NOT EXISTS sessions_user_idx ON sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expires_idx ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS sessions_group_idx ON sessions(session_group_id);

-- Short-lived single-use codes handed to the Chrome extension login tab and exchanged once for a
-- bearer token. Only the SHA-256 hash of the code is stored.
CREATE TABLE IF NOT EXISTS auth_exchange_codes (
    code_hash        TEXT PRIMARY KEY,
    user_id          TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at       TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL,
    -- base64url(SHA-256(nonce)) the extension sent at login. Rows without it (made before this
    -- column existed) are never accepted.
    nonce_hash       TEXT,
    session_group_id TEXT
);

ALTER TABLE auth_exchange_codes ADD COLUMN IF NOT EXISTS nonce_hash TEXT;
ALTER TABLE auth_exchange_codes ADD COLUMN IF NOT EXISTS session_group_id TEXT;

CREATE INDEX IF NOT EXISTS auth_exchange_codes_expires_idx ON auth_exchange_codes(expires_at);

-- Default local student account to support backwards-compatible dev/tests and composite foreign keys
INSERT INTO users (id, google_sub, email, name, created_at, last_login_at)
VALUES ('usr_local', 'sub_local', 'local@ucsd.edu', 'Local Student', now(), now())
ON CONFLICT (id) DO NOTHING;

-- All course data below is scoped by `user_id` using composite primary/foreign keys so two
-- students syncing the same Canvas class keep completely isolated courses, lectures, and slides.
CREATE TABLE IF NOT EXISTS courses (
    user_id          TEXT NOT NULL DEFAULT 'usr_local' REFERENCES users(id) ON DELETE CASCADE,
    course_id        TEXT NOT NULL,              -- "canvas-<id>"
    canvas_course_id INTEGER NOT NULL,
    code             TEXT NOT NULL,
    name             TEXT NOT NULL,
    term             TEXT,
    term_start       DATE,
    term_end         DATE,
    instructors      TEXT[],
    sections         TEXT[],
    synced_at        TIMESTAMPTZ NOT NULL,
    indexed          BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (user_id, course_id),
    UNIQUE (user_id, canvas_course_id)
);

CREATE TABLE IF NOT EXISTS lectures (
    user_id        TEXT NOT NULL DEFAULT 'usr_local',
    entry_id       TEXT NOT NULL,                -- Kaltura entry id
    course_id      TEXT NOT NULL,
    title          TEXT NOT NULL,
    lecture_no     INTEGER,
    section        TEXT,
    recorded_at    DATE,
    recorded_start TIMESTAMPTZ,
    duration_sec   REAL NOT NULL,
    media_url      TEXT NOT NULL,
    captions_srt   TEXT NOT NULL,
    summary        TEXT,
    chunked_hash   TEXT,
    PRIMARY KEY (user_id, entry_id),
    FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, course_id) ON DELETE CASCADE
);

-- Course files (metadata only). A sync never deletes rows here.
CREATE TABLE IF NOT EXISTS files (
    user_id        TEXT NOT NULL DEFAULT 'usr_local',
    canvas_file_id BIGINT NOT NULL,
    course_id      TEXT NOT NULL,
    name           TEXT NOT NULL,
    content_type   TEXT,
    PRIMARY KEY (user_id, canvas_file_id),
    FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, course_id) ON DELETE CASCADE
);

-- 1536 = openai/text-embedding-3-small through OpenRouter, stored as halfvec (16-bit floats) to
-- keep the database small. Change together with EMBEDDING_DIM (and see the conversion block
-- near the end, which moves databases that still hold vector(384)).
CREATE TABLE IF NOT EXISTS chunks (
    id         BIGSERIAL PRIMARY KEY,
    user_id    TEXT NOT NULL DEFAULT 'usr_local',
    entry_id   TEXT NOT NULL,
    start_sec  REAL NOT NULL,
    end_sec    REAL NOT NULL,
    text       TEXT NOT NULL,
    embedding  halfvec(1536),
    FOREIGN KEY (user_id, entry_id) REFERENCES lectures(user_id, entry_id) ON DELETE CASCADE
);

-- (The (user_id, ...) b-tree indexes and the HNSW vector indexes are created at the end, after
-- the migration below: on an older database the user_id column does not exist yet when the tables
-- are declared, and the embedding column may still be vector(384), which an HNSW index with
-- halfvec_cosine_ops cannot be built on.)

-- Course documents (slides and notes as PDF or PowerPoint) and their search chunks. `source` is
-- "canvas" (a Canvas file) or "web" (found on the course's own website). `version` is whatever
-- tells the sender the file has not changed; `page` is the 1-based page or slide.
CREATE TABLE IF NOT EXISTS documents (
    user_id      TEXT NOT NULL DEFAULT 'usr_local',
    doc_id       TEXT NOT NULL,                  -- "canvas-file-<id>" or "web-<hash of url>"
    course_id    TEXT NOT NULL,
    source       TEXT NOT NULL,
    name         TEXT NOT NULL,
    url          TEXT NOT NULL,
    version      TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    pages        INTEGER NOT NULL,
    lecture_no   INTEGER,
    synced_at    TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (user_id, doc_id),
    FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, course_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS doc_chunks (
    id         BIGSERIAL PRIMARY KEY,
    user_id    TEXT NOT NULL DEFAULT 'usr_local',
    doc_id     TEXT NOT NULL,
    page       INTEGER NOT NULL,
    text       TEXT NOT NULL,
    embedding  halfvec(1536),
    FOREIGN KEY (user_id, doc_id) REFERENCES documents(user_id, doc_id) ON DELETE CASCADE
);

-- The course's own website, once a search matched it or the student picked it, and how its
-- last sync went. Its material is stored as documents with source "web".
CREATE TABLE IF NOT EXISTS course_sites (
    user_id     TEXT NOT NULL DEFAULT 'usr_local',
    course_id   TEXT NOT NULL,
    url         TEXT NOT NULL,
    title       TEXT NOT NULL,
    chosen_by   TEXT NOT NULL,              -- "search" (matched without asking) or "student"
    status      TEXT NOT NULL,              -- "syncing", "done" or "failed"
    found       INTEGER NOT NULL DEFAULT 0,
    stored      INTEGER NOT NULL DEFAULT 0,
    unchanged   INTEGER NOT NULL DEFAULT 0,
    unreadable  INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (user_id, course_id),
    FOREIGN KEY (user_id, course_id) REFERENCES courses(user_id, course_id) ON DELETE CASCADE
);

-- OCR of scanned PDFs costs money, so a page is never read twice. ocr_pages caches the text per
-- student, keyed by the SHA-256 of the file and the 0-based page index; it is never shared between
-- students. It deliberately does not reference a course or document, so a re-upload, a renamed
-- file or a deleted document still finds its pages. claim_local_data does not copy it (the cache
-- only saves money and is rebuilt on demand); it stays with usr_local.
CREATE TABLE IF NOT EXISTS ocr_pages (
    user_id      TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    content_hash TEXT NOT NULL,
    page         INTEGER NOT NULL,
    text         TEXT NOT NULL,
    model        TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, content_hash, page)
);

-- Pages sent to OCR per student, course and UTC day, with what they cost. The daily limits are
-- enforced on `pages`, which is reserved before the calls, so they hold under concurrent uploads.
-- course_id has no foreign key: the usage must survive deleting a course, or deleting and
-- re-syncing would reset the day's budget.
CREATE TABLE IF NOT EXISTS ocr_usage (
    user_id           TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    course_id         TEXT NOT NULL,
    day               DATE NOT NULL,
    pages             INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     BIGINT NOT NULL DEFAULT 0,
    completion_tokens BIGINT NOT NULL DEFAULT 0,
    reasoning_tokens  BIGINT NOT NULL DEFAULT 0,
    cost_usd          NUMERIC(12,6) NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, course_id, day)
);

-- ---------------------------------------------------------------------------------------------
-- Migration of databases created from the older schema. `CREATE TABLE IF NOT EXISTS` above does
-- nothing on an existing table, so everything below brings an old database up to the same shape
-- as a fresh one. All of it is a no-op on a fresh or already migrated database, and it keeps
-- every row and embedding.
-- ---------------------------------------------------------------------------------------------

-- Columns added after the tables first shipped (lecture numbering, chunk hash, course details).
ALTER TABLE lectures ADD COLUMN IF NOT EXISTS lecture_no     INTEGER;
ALTER TABLE lectures ADD COLUMN IF NOT EXISTS section        TEXT;
ALTER TABLE lectures ADD COLUMN IF NOT EXISTS chunked_hash   TEXT;
ALTER TABLE lectures ADD COLUMN IF NOT EXISTS recorded_start TIMESTAMPTZ;
ALTER TABLE courses  ADD COLUMN IF NOT EXISTS term_start     DATE;
ALTER TABLE courses  ADD COLUMN IF NOT EXISTS term_end       DATE;
ALTER TABLE courses  ADD COLUMN IF NOT EXISTS instructors    TEXT[];
ALTER TABLE courses  ADD COLUMN IF NOT EXISTS sections       TEXT[];

-- Per-student ownership: every existing row becomes the local student's ('usr_local' is seeded
-- above).
ALTER TABLE courses      ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'usr_local';
ALTER TABLE lectures     ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'usr_local';
ALTER TABLE files        ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'usr_local';
ALTER TABLE chunks       ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'usr_local';
ALTER TABLE documents    ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'usr_local';
ALTER TABLE doc_chunks   ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'usr_local';
ALTER TABLE course_sites ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT 'usr_local';

-- (The blocks below build statements with || and quote_ident, not format(): the driver treats a
-- percent sign in this file as a parameter placeholder.)
-- Step 1: drop the old keys. Constraints are found by what they cover, not by guessing their
-- default names. Foreign keys go first, because they depend on the primary keys.
DO $$
DECLARE
    r record;
BEGIN
    -- Old single-column foreign keys to courses(course_id), lectures(entry_id), documents(doc_id).
    FOR r IN
        SELECT conrelid::regclass AS tbl, conname
        FROM pg_constraint
        WHERE contype = 'f'
          AND array_length(conkey, 1) = 1
          AND conrelid = ANY (ARRAY[
              'lectures'::regclass::oid, 'files'::regclass::oid, 'documents'::regclass::oid,
              'course_sites'::regclass::oid, 'chunks'::regclass::oid, 'doc_chunks'::regclass::oid])
          AND confrelid = ANY (ARRAY[
              'courses'::regclass::oid, 'lectures'::regclass::oid, 'documents'::regclass::oid])
    LOOP
        EXECUTE 'ALTER TABLE ' || r.tbl::text || ' DROP CONSTRAINT ' || quote_ident(r.conname);
    END LOOP;

    -- Old primary keys and the old UNIQUE(canvas_course_id): any primary key or unique
    -- constraint on these tables that does not include user_id.
    FOR r IN
        SELECT c.conrelid::regclass AS tbl, c.conname
        FROM pg_constraint c
        WHERE c.contype IN ('p', 'u')
          AND c.conrelid = ANY (ARRAY[
              'courses'::regclass::oid, 'lectures'::regclass::oid, 'files'::regclass::oid,
              'documents'::regclass::oid, 'course_sites'::regclass::oid])
          AND NOT EXISTS (
              SELECT 1 FROM pg_attribute a
              WHERE a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) AND a.attname = 'user_id')
    LOOP
        EXECUTE 'ALTER TABLE ' || r.tbl::text || ' DROP CONSTRAINT ' || quote_ident(r.conname);
    END LOOP;
END
$$;

-- Step 2: add the composite keys the CREATE TABLE statements declare, where missing. Primary
-- keys first, since the foreign keys point at them.
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT * FROM (VALUES
            ('courses', 'user_id, course_id'),
            ('lectures', 'user_id, entry_id'),
            ('files', 'user_id, canvas_file_id'),
            ('documents', 'user_id, doc_id'),
            ('course_sites', 'user_id, course_id')
        ) AS t(tbl, cols)
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conrelid = r.tbl::regclass AND contype = 'p'
        ) THEN
            EXECUTE 'ALTER TABLE ' || quote_ident(r.tbl) || ' ADD PRIMARY KEY (' || r.cols || ')';
        END IF;
    END LOOP;

    -- One course per (student, Canvas course): replaces UNIQUE(canvas_course_id).
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'courses'::regclass AND contype = 'u' AND array_length(conkey, 1) = 2
    ) THEN
        ALTER TABLE courses ADD UNIQUE (user_id, canvas_course_id);
    END IF;

    -- courses.user_id -> users(id).
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'courses'::regclass AND contype = 'f'
          AND confrelid = 'users'::regclass
    ) THEN
        ALTER TABLE courses
            ADD FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE;
    END IF;

    -- Composite foreign keys (child table, child columns, parent table, parent columns).
    FOR r IN
        SELECT * FROM (VALUES
            ('lectures', 'user_id, course_id', 'courses', 'user_id, course_id'),
            ('files', 'user_id, course_id', 'courses', 'user_id, course_id'),
            ('documents', 'user_id, course_id', 'courses', 'user_id, course_id'),
            ('course_sites', 'user_id, course_id', 'courses', 'user_id, course_id'),
            ('chunks', 'user_id, entry_id', 'lectures', 'user_id, entry_id'),
            ('doc_chunks', 'user_id, doc_id', 'documents', 'user_id, doc_id')
        ) AS t(child, child_cols, parent, parent_cols)
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = r.child::regclass AND contype = 'f'
              AND confrelid = r.parent::regclass AND array_length(conkey, 1) = 2
        ) THEN
            EXECUTE 'ALTER TABLE ' || quote_ident(r.child)
                || ' ADD FOREIGN KEY (' || r.child_cols || ') REFERENCES '
                || quote_ident(r.parent) || ' (' || r.parent_cols || ') ON DELETE CASCADE';
        END IF;
    END LOOP;
END
$$;

-- Step 3: the b-tree indexes on (user_id, ...). An old index of the same name that does not
-- cover user_id is dropped first, because CREATE INDEX IF NOT EXISTS would keep it.
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT i.indexrelid::regclass AS idx
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        WHERE c.relname IN ('chunks_entry_idx', 'documents_course_idx', 'doc_chunks_doc_idx')
          AND c.relnamespace = current_schema()::regnamespace
          AND NOT EXISTS (
              SELECT 1 FROM pg_attribute a
              WHERE a.attrelid = i.indexrelid AND a.attname = 'user_id')
    LOOP
        EXECUTE 'DROP INDEX ' || r.idx::text;
    END LOOP;
END
$$;

-- Step 4: embeddings moved from the local model (vector(384)) to OpenRouter's
-- text-embedding-3-small (halfvec(1536)). Vectors of different models cannot be compared, so the
-- old values are discarded (USING NULL), not converted: the rows and their text stay, and the
-- backfill job (app/backfill.py) embeds them again in the background. Until then those chunks
-- are not searched, and every course is marked not indexed. The HNSW index depends on the column
-- type, so it is dropped first and rebuilt below. A column that is already halfvec(1536) is not
-- touched, so this does nothing on a fresh or already converted database.
-- No parallel workers for the HNSW builds below: they reserve maintenance_work_mem (128MB) as shared
-- memory, and Docker's /dev/shm is only 64MB ("could not resize shared memory segment"). One vCPU
-- anyway. SET LOCAL lasts for the schema transaction; outside a transaction it only warns.
SET LOCAL max_parallel_maintenance_workers = 0;

DO $$
DECLARE
    r record;
    converted boolean := false;
BEGIN
    FOR r IN
        SELECT * FROM (VALUES
            ('chunks', 'chunks_embedding_idx'),
            ('doc_chunks', 'doc_chunks_embedding_idx')
        ) AS t(tbl, idx)
    LOOP
        IF (
            SELECT format_type(a.atttypid, a.atttypmod)
            FROM pg_attribute a
            WHERE a.attrelid = r.tbl::regclass AND a.attname = 'embedding' AND NOT a.attisdropped
        ) IS DISTINCT FROM 'halfvec(1536)' THEN
            EXECUTE 'DROP INDEX IF EXISTS ' || quote_ident(r.idx);
            EXECUTE 'ALTER TABLE ' || quote_ident(r.tbl)
                || ' ALTER COLUMN embedding TYPE halfvec(1536) USING NULL';
            converted := true;
        END IF;
    END LOOP;
    IF converted THEN
        UPDATE courses SET indexed = false;
    END IF;
END
$$;

CREATE INDEX IF NOT EXISTS chunks_embedding_idx ON chunks USING hnsw (embedding halfvec_cosine_ops);
CREATE INDEX IF NOT EXISTS doc_chunks_embedding_idx ON doc_chunks USING hnsw (embedding halfvec_cosine_ops);

CREATE INDEX IF NOT EXISTS chunks_entry_idx ON chunks(user_id, entry_id);
CREATE INDEX IF NOT EXISTS documents_course_idx ON documents(user_id, course_id);
CREATE INDEX IF NOT EXISTS doc_chunks_doc_idx ON doc_chunks(user_id, doc_id);
