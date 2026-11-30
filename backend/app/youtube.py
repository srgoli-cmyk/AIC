"""Lectures from YouTube: a student pastes a video or playlist link, and each video's captions are
stored as a lecture of the course, the same as a Canvas recording.

A video is stored under entry_id "yt_<video id>" with media_url https://www.youtube.com/watch?v=<id>.
yt-dlp lists a playlist and reads each video's title and length; youtube-transcript-api reads the
captions (made by hand first, then YouTube's automatic ones, English first, then any language).

Nothing here logs caption text or the student's link: only video ids and exception types.
"""

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from .config import settings

log = logging.getLogger("aic")

MAX_VIDEOS = 100  # per link; a longer playlist is cut here
# Captions read at the same time. YouTube answers 429 to an address that reads many quickly, and
# keeps refusing it for a while, so this stays low and the first refusal stops the rest.
WORKERS = 2
VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
PLAYLIST_ID_RE = re.compile(r"[A-Za-z0-9_-]{10,64}")
ENTRY_PREFIX = "yt_"
ENTRY_ID_PATTERN = r"yt_[A-Za-z0-9_-]{11}"
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
LANGUAGES = ["en", "en-US", "en-GB"]


# Adds in progress. One uvicorn worker, so process-wide locks are enough. Each add holds a thread
# for minutes, so the number running at once is capped: one per student, two overall.
MAX_ADDS_TOTAL = 2
_total_slots = threading.BoundedSemaphore(MAX_ADDS_TOTAL)
_users_adding: set[str] = set()
_users_lock = threading.Lock()  # guards _users_adding only; never held while reading YouTube


class UserBusy(Exception):
    """This student already has an add in progress."""


class ServerBusy(Exception):
    """Every overall add slot is taken."""


@contextmanager
def add_slot(user_id: str):
    """Take this student's slot and one of the overall slots, without waiting; give both back on
    exit, however the add ends. Raises UserBusy or ServerBusy at once if it cannot."""
    with _users_lock:
        if user_id in _users_adding:
            raise UserBusy
        _users_adding.add(user_id)
    try:
        if not _total_slots.acquire(blocking=False):
            raise ServerBusy
        try:
            yield
        finally:
            _total_slots.release()
    finally:
        with _users_lock:
            _users_adding.discard(user_id)


class BadLink(ValueError):
    """Not a YouTube video or playlist link. The message is safe to show the student."""


class YouTubeUnavailable(Exception):
    """YouTube could not be read (blocked, down, or the video/playlist is private)."""


class Blocked(Exception):
    """YouTube refused to send captions just now (rate limit or a blocked address)."""


@dataclass(frozen=True)
class Link:
    kind: str  # "video" or "playlist"
    id: str


@dataclass(frozen=True)
class Video:
    id: str
    title: str
    duration_sec: float


@dataclass(frozen=True)
class Fetched:
    video: Video
    captions_srt: str | None  # None: no captions, or not read because YouTube refused (blocked)
    blocked: bool = False


def entry_id(video_id: str) -> str:
    return ENTRY_PREFIX + video_id


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def parse_link(url: str) -> Link:
    """A video or playlist link in any of YouTube's usual shapes. A link to a video inside a
    playlist (watch?v=..&list=..) is the playlist; YouTube's generated mixes (list=RD..) are not
    real playlists, so those are the video."""
    text = (url or "").strip()
    if not text:
        raise BadLink("Paste a YouTube link.")
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        raise BadLink("That is not a link.") from None
    if parts.scheme not in ("http", "https"):
        raise BadLink("That is not a YouTube link.")
    query = parse_qs(parts.query)
    path = [p for p in parts.path.split("/") if p]

    if host == "youtu.be":
        video = path[0] if path else ""
    elif host in HOSTS:
        playlist = (query.get("list") or [""])[0]
        if playlist and PLAYLIST_ID_RE.fullmatch(playlist) and not playlist.startswith("RD"):
            return Link("playlist", playlist)
        if path[:1] == ["watch"]:
            video = (query.get("v") or [""])[0]
        elif len(path) >= 2 and path[0] in ("shorts", "live", "embed", "v"):
            video = path[1]
        elif path[:1] == ["playlist"]:
            raise BadLink("That playlist link has no playlist id.")
        else:
            raise BadLink("Paste a link to a YouTube video or playlist.")
    else:
        raise BadLink("That is not a YouTube link.")
    if not VIDEO_ID_RE.fullmatch(video):
        raise BadLink("That YouTube link has no video id.")
    return Link("video", video)


def _ydl_options() -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "playlistend": MAX_VIDEOS,
        "socket_timeout": 20,
        "cachedir": False,  # the container's home is read-only; yt-dlp must not write a cache
        "logger": _QuietLogger(),
    }
    if settings.youtube_proxy_url:
        opts["proxy"] = settings.youtube_proxy_url
    return opts


class _QuietLogger:
    # yt-dlp prints URLs and titles; none of that goes to our log.
    def debug(self, _msg):
        pass

    def info(self, _msg):
        pass

    def warning(self, _msg):
        pass

    def error(self, _msg):
        pass


def list_videos(link: Link) -> list[Video]:
    """The videos behind a link: one for a video, up to MAX_VIDEOS for a playlist."""
    import yt_dlp

    url = (
        watch_url(link.id)
        if link.kind == "video"
        else f"https://www.youtube.com/playlist?list={link.id}"
    )
    try:
        with yt_dlp.YoutubeDL(_ydl_options()) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        log.warning("youtube %s %s could not be read: %s", link.kind, link.id, type(exc).__name__)
        raise YouTubeUnavailable from None
    entries = info.get("entries") if link.kind == "playlist" else [info]
    videos = []
    for e in entries or []:
        vid = (e or {}).get("id") or ""
        if not VIDEO_ID_RE.fullmatch(vid):
            continue
        title = str(e.get("title") or "").strip()
        # Deleted and private videos stay in a playlist with a placeholder title.
        if title in ("[Deleted video]", "[Private video]"):
            continue
        videos.append(
            Video(vid, title[:300] or f"YouTube video {vid}", float(e.get("duration") or 0))
        )
    seen = set()
    return [v for v in videos if not (v.id in seen or seen.add(v.id))][:MAX_VIDEOS]


def _timestamp(sec: float) -> str:
    ms = max(0, round(sec * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(snippets) -> str:
    """Snippets with .text, .start and .duration (seconds) as SRT. Empty snippets are dropped,
    and a cue never runs past the next one's start."""
    rows = [(float(s.start), float(s.duration), " ".join(str(s.text).split())) for s in snippets]
    rows = [r for r in rows if r[2]]
    out = []
    for i, (start, dur, text) in enumerate(rows):
        end = start + max(dur, 0.01)
        if i + 1 < len(rows):
            end = min(end, max(rows[i + 1][0], start + 0.01))
        out.append(f"{i + 1}\n{_timestamp(start)} --> {_timestamp(end)}\n{text}\n")
    return "\n".join(out)


def _transcript_api():
    from youtube_transcript_api import YouTubeTranscriptApi

    if settings.youtube_proxy_url:
        from youtube_transcript_api.proxies import GenericProxyConfig

        proxy = settings.youtube_proxy_url
        return YouTubeTranscriptApi(
            proxy_config=GenericProxyConfig(http_url=proxy, https_url=proxy)
        )
    return YouTubeTranscriptApi()


def captions(video_id: str, api=None) -> str | None:
    """The video's captions as SRT, or None when it has none. Raises Blocked when YouTube refused
    the request or it failed, so a refusal is never mistaken for "no captions"."""
    from youtube_transcript_api import (
        CouldNotRetrieveTranscript,
        IpBlocked,
        RequestBlocked,
        YouTubeRequestFailed,
    )

    api = api or _transcript_api()
    try:
        found = api.list(video_id)
        try:
            transcript = found.find_transcript(LANGUAGES)
        except (RequestBlocked, IpBlocked, YouTubeRequestFailed):
            raise
        except CouldNotRetrieveTranscript:
            transcript = next(iter(found), None)
        if transcript is None:
            return None
        srt = to_srt(transcript.fetch())
    except (RequestBlocked, IpBlocked, YouTubeRequestFailed) as exc:
        log.warning("youtube video %s: refused (%s)", video_id, type(exc).__name__)
        raise Blocked from None
    except CouldNotRetrieveTranscript as exc:
        log.info("youtube video %s: no captions (%s)", video_id, type(exc).__name__)
        return None
    except Exception as exc:
        log.warning("youtube video %s: captions failed (%s)", video_id, type(exc).__name__)
        raise Blocked from None
    return srt or None


def fetch(link: Link) -> list[Fetched]:
    """Every video of the link with its captions, in playlist order. After the first refusal the
    remaining videos are not asked for (more requests only extend the block); they come back
    with blocked=True, and adding the link again later reads them.

    Nothing but YouTubeUnavailable leaves here: an unexpected error from a library (whose message
    can hold a URL or the proxy address) is reduced to its type name, so no traceback with that
    text reaches the server log or a response."""
    try:
        return _fetch(link)
    except YouTubeUnavailable:
        raise
    except Exception as exc:
        log.warning("youtube %s %s failed: %s", link.kind, link.id, type(exc).__name__)
        raise YouTubeUnavailable from None


def _fetch(link: Link) -> list[Fetched]:
    videos = list_videos(link)
    api = _transcript_api()
    refused = threading.Event()

    def one(v: Video) -> Fetched:
        if refused.is_set():
            return Fetched(v, None, blocked=True)
        try:
            return Fetched(v, captions(v.id, api))
        except Blocked:
            refused.set()
            return Fetched(v, None, blocked=True)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        return list(pool.map(one, videos))
