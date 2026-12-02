# AI Lecture Search

AI Lecture Search turns a UCSD student's lectures into something they can ask
questions about. A Chrome extension copies the captions from each class's Canvas
recordings, plus the course's PDF and PowerPoint slides, into the student's own
account. A web page then answers questions about the course and cites the exact
lecture minute or slide page, and turns any lecture into a lesson, flashcards or
practice problems.

**Status:** live at [ailecture.app](https://ailecture.app). Sign in with UCSD
Google (`@ucsd.edu`; while the Google client is in testing only its listed test
users can) or with any email and a password. The extension is on the
[Chrome Web Store](https://chromewebstore.google.com/detail/ai-lecture-search/feknbgfjpgpknahajommlgjlhjdkjfoe).
Anyone can also run the whole stack on their own computer, see
[docs/SETUP.md](docs/SETUP.md).

Project board: https://miro.com/app/board/uXjVETB4KbI=/

## Using it

1. **Install the extension.** Add
   [AI Lecture Search](https://chromewebstore.google.com/detail/ai-lecture-search/feknbgfjpgpknahajommlgjlhjdkjfoe)
   from the Chrome Web Store. To work on the extension itself, load `extension/`
   unpacked instead (`chrome://extensions`, **Developer mode**, **Load unpacked**);
   that team build's id is `gdgflcpoijokbdnckcojphfoinhkbbmd`.
2. **Sign in.** On [ailecture.app/app/](https://ailecture.app/app/), use **Sign in
   with UCSD Google** or create an account with your email and a password. Signing
   in on the site signs the extension in too, and signing out of one signs out of
   both. The extension's own **Sign in** button uses UCSD Google.
3. **Sync your classes.** Log in to canvas.ucsd.edu, click the extension, then
   **Sync all my classes**. It goes through every active Canvas course: the
   recordings in its Media Gallery, then its PDF and PowerPoint files. A course
   with only slides still gets them. **Sync this Canvas course** does only the
   course open in the tab. **Keep updated** re-syncs a course once a day.
4. **Ask.** Open the web page, pick a course and ask a question. The answer
   streams in and cites lecture moments (click to play from that second) and
   slide pages.
5. **Study a lecture.** Pick a lecture and use **Teach me** (a lesson built from
   the lecture with its own worked problems), **Flashcards** or **Practice**
   (leveled problems with worked solutions).
6. **Add more sources.** The course page can find the course's own website (for
   example dsc10.com) and index its lectures and slides, and the **YouTube** tab
   adds a video or a whole playlist as extra lectures.

Each student sees only their own courses. Video is never stored, only captions
and slide text.

## How it works

```
Chrome extension --(captions, slide files)--> backend (FastAPI) <-- web page (/app/)
                                                    |
                                     Postgres + pgvector, OpenRouter models
```

1. **Sync:** the extension reads the Canvas Media Gallery and asks Kaltura for
   each recording's captions, then downloads the course's PDF and PowerPoint
   files. It posts them to the backend with the student's sign-in token.
2. **Captions:** `chunking.py` cuts the captions into 45 to 60 second stretches
   on cue boundaries, so every stretch has a start time to cite.
3. **Slides:** `slides.py` reads the text of each page. Scanned PDFs with almost
   no text go through an OCR vision model, under daily page limits.
4. **Search:** every chunk is embedded through OpenRouter and stored in pgvector.
   A question pulls the closest lecture and slide chunks for that course,
   dropping near-duplicates.
5. **Answer:** a language model writes the answer from those chunks only, and
   each citation is checked against a chunk that was actually retrieved before
   it becomes a link.
6. **Study tools:** `study.py` builds the lesson, flashcards and practice from
   the whole lecture. `slidematch.py` finds the slides that go with the lecture,
   and a reasoning model redoes the math in every problem before it is shown.
7. **Extra sources:** `coursesite.py` searches for the course's website and only
   accepts it when the course code, school, term and lecture dates match.
   `youtube.py` reads YouTube captions for added videos.

The API between the extension, the page and the backend is in
[contracts/api.md](contracts/api.md).

## Built with

| Part | Technologies |
| --- | --- |
| Chrome extension | Manifest V3, plain JavaScript, Canvas and Kaltura caption APIs |
| Backend | Python 3.11, FastAPI, SQLAlchemy, pypdf, pypdfium2 and python-pptx for slides, BeautifulSoup for course websites, yt-dlp and youtube-transcript-api for YouTube |
| Database and search | PostgreSQL 16 with pgvector (halfvec, 1536 dims) |
| Models | OpenRouter: Claude Haiku 5.5, GPT-5.6 Luna, text-embedding-3-small, Gemini 3.5 Flash Lite and Flash (see below) |
| Web page | Plain HTML, CSS and JavaScript, KaTeX for math, streamed answers over server-sent events |
| Sign-in | Google OAuth for `@ucsd.edu`, or email and password (scrypt hashes); server-side sessions |
| Hosting | One Ubuntu server, Docker Compose, Caddy for HTTPS, daily database backups |
| Testing and CI | pytest, Node's test runner, ruff, GitHub Actions on every pull request |

## Models and why we picked them

All model calls go through OpenRouter, so each one is a setting
(see [docs/SETUP.md](docs/SETUP.md#settings-env)).

| Step | Model (default) | Why |
| --- | --- | --- |
| Answers | `anthropic/claude-haiku-5.5`, reasoning off | Fast first token (about 0.8 s when streamed) and follows the citation rules |
| Study tools | Same as answers, or `OPENROUTER_STUDY_MODEL` | Lessons need a whole lecture in one call. A stronger model can be set separately |
| Math check | `openai/gpt-5.6-luna` | Smaller models got matrix math wrong in lesson problems. This one re-solves every problem and drops ones with more than one right answer |
| Embeddings | `openai/text-embedding-3-small` (1536 dims) | Moved from a local model to an API so the server needs no model download |
| OCR | `google/gemini-3.5-flash-lite`, then `google/gemini-3.5-flash` | Reads scanned answer keys and handwritten notes. The second model re-reads pages the first left empty or cut off |

## Setup

Quick start on macOS or Linux with Docker Desktop, Python 3.11+ and an
[OpenRouter API key](https://openrouter.ai/keys):

```bash
git clone https://github.com/srgoli-cmyk/AIC.git aic && cd aic
cp .env.example .env    # fill in OPENROUTER_API_KEY, SESSION_SECRET and the Google client
make setup              # Python packages
make start              # database + backend on http://localhost:8000
```

Then open http://localhost:8000/app/ and sign in, load `extension/` unpacked at
`chrome://extensions` (Developer mode on), open Canvas and click **Sync all my
classes**. The full steps, with where each setting comes from, are below.

Running the stack on your own computer, the Google sign-in client, every
setting and the `make` commands are in [docs/SETUP.md](docs/SETUP.md). Putting it
on a server is in [DEPLOY.md](DEPLOY.md).

| I want to... | Go to |
| --- | --- |
| Run everything locally | [docs/SETUP.md](docs/SETUP.md#run-it-locally) |
| Work on the backend or the page | [docs/SETUP.md](docs/SETUP.md#working-on-it) |
| Build the extension for the team or the Web Store | [docs/SETUP.md](docs/SETUP.md#working-on-it) |
| Deploy to a server | [DEPLOY.md](DEPLOY.md) |

## Repository structure

```text
.
├── backend/
│   ├── app/                 # FastAPI app: routes, auth, search, answers, study tools, slides, YouTube
│   ├── db/init.sql          # Database schema
│   └── tests/
├── contracts/               # API contract and the sync payload schema
├── deploy/Caddyfile         # Production reverse proxy with automatic HTTPS
├── docs/SETUP.md            # Local setup, settings and commands
├── extension/               # Chrome extension (MV3): popup, Canvas sync, sign-in
│   └── tests/
├── scripts/                 # start, checks, smoke test, backups, extension builds
├── web/                     # Course page at /app/ (plain JS, no build step)
│   ├── site/                # Public home and privacy pages
│   └── tests/
├── DEPLOY.md                # Server deployment guide
├── docker-compose.yml       # Local database
└── docker-compose.prod.yml  # Production stack
```

## Docs

| Doc | What it covers |
| --- | --- |
| [docs/SETUP.md](docs/SETUP.md) | Local setup, Google sign-in client, settings and commands |
| [contracts/api.md](contracts/api.md) | Every endpoint and response shape. Read it before changing one |
| [DEPLOY.md](DEPLOY.md) | Ubuntu server with Docker Compose, Caddy HTTPS and daily backups |

## Testing

`make check` runs the linter and every test: about 670 backend tests (pytest,
needs the database from `make db`) and about 300 extension and page tests
(Node). `make smoke` runs one real question end to end against a running
backend. There is no CI yet, so run `make check` before every pull request.

## Limitations

- Captions come from Kaltura's automatic captions, so a misheard word in class
  is misheard in the answer too. Recordings with no captions yet stay pending
  until the next sync.
- Some courses close their Canvas Files page (DSC 10 does), so their slides only
  come in through the course website.
- YouTube limits caption reads per IP address. A large playlist can stop partway
  and has to be retried later.
- Answers and lessons are written by a language model. They cite their sources,
  but the wording can still be wrong, so check the cited moment.
- English only, and UCSD only: Canvas and Kaltura are UCSD's. Email accounts
  can sign in, but there is nothing to sync without a UCSD Canvas login.
- Email addresses for password accounts are not verified, and there is no
  password reset yet.

## Contributing

Work on your own branch and open a pull request into `main`. Changes to
`contracts/api.md`, `extension/manifest.json` or extension permissions need the
maintainer's approval.

- Never commit `.env`, course content (captions, slides, sync payloads) or
  tokens. Never log tokens, cookies, emails or `.env` contents; the sync rejects
  unknown fields for this reason.
- Every query and background job takes the signed-in student's id explicitly.
  There is no default student.
- Keep tests next to the code they cover: `backend/tests/`, `extension/tests/`,
  `web/tests/`.
