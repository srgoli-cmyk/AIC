"""YouTube lectures: reading links, turning captions into SRT, and the add/remove endpoints.
YouTube itself is replaced; no test reaches the network."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import answer, db, ingest
from app import youtube as yt
from app.main import app

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = json.loads((ROOT / "contracts/fixtures/sync_sample.json").read_text())
CID = "canvas-999999"
client = TestClient(app)

VID = "aircAruvnKk"
PL = "PLZHQObOWTQDNU6R1_67000Dx_ZCJB-3pi"


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/watch?v={VID}",
        f"https://youtube.com/watch?v={VID}&t=30s",
        f"youtu.be/{VID}?si=abc",
        f"https://m.youtube.com/watch?v={VID}",
        f"https://www.youtube.com/shorts/{VID}",
        f"https://www.youtube.com/live/{VID}",
        f"https://www.youtube.com/embed/{VID}",
        f"https://www.youtube.com/watch?v={VID}&list=RD{VID}",  # a mix is not a playlist
    ],
)
def test_video_links(url):
    assert yt.parse_link(url) == yt.Link("video", VID)


@pytest.mark.parametrize(
    "url",
    [
        f"https://www.youtube.com/playlist?list={PL}",
        f"https://www.youtube.com/watch?v={VID}&list={PL}&index=2",
    ],
)
def test_playlist_links(url):
    assert yt.parse_link(url) == yt.Link("playlist", PL)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "https://vimeo.com/123",
        "https://www.youtube.com/watch?v=short",
        "https://www.youtube.com/@3blue1brown",
        "https://www.youtube.com/playlist",
        "javascript:alert(1)",
        "https://evilyoutube.com/watch?v=aircAruvnKk",
    ],
)
def test_bad_links(url):
    with pytest.raises(yt.BadLink):
        yt.parse_link(url)


def snip(text, start, duration):
    return SimpleNamespace(text=text, start=start, duration=duration)


def test_to_srt_keeps_cues_apart_and_drops_empty_ones():
    srt = yt.to_srt([snip("Hello\nthere", 0.5, 3), snip("  ", 2, 1), snip("Vectors", 2.0, 5.25)])
    assert srt == (
        "1\n00:00:00,500 --> 00:00:02,000\nHello there\n\n"
        "2\n00:00:02,000 --> 00:00:07,250\nVectors\n"
    )


def test_to_srt_long_times():
    assert "01:01:01,001 --> " in yt.to_srt([snip("x", 3661.001, 1)])


def test_source_url_on_youtube_uses_t():
    assert (
        answer.source_url(yt.watch_url(VID), 64.9) == f"https://www.youtube.com/watch?v={VID}&t=61"
    )


SRT = "1\n00:00:01,000 --> 00:00:04,000\nA neural network is layers of numbers.\n"


@pytest.fixture
def course(monkeypatch):
    assert client.post("/sync", json=SAMPLE).status_code == 200
    ingested = []
    monkeypatch.setattr(ingest, "ingest_course", lambda cid, *, user_id: ingested.append(cid))

    def fake_fetch(link):
        if link.kind == "video":
            return [yt.Fetched(yt.Video(link.id, "Neural networks", 1120.0), SRT)]
        return [
            yt.Fetched(yt.Video("aaaaaaaaaaa", "Lecture 1: Intro", 3000.0), SRT),
            yt.Fetched(yt.Video("bbbbbbbbbbb", "Lecture 2: No captions", 2900.0), None),
        ]

    monkeypatch.setattr(yt, "fetch", fake_fetch)
    return ingested


@pytest.mark.integration
def test_adding_a_video_stores_a_lecture(course):
    r = client.post(f"/courses/{CID}/youtube", json={"url": f"https://youtu.be/{VID}"})
    assert r.status_code == 200
    assert r.json() == {
        "kind": "video",
        "found": 1,
        "added": 1,
        "blocked": 0,
        "videos": [
            {
                "entry_id": f"yt_{VID}",
                "title": "Neural networks",
                "has_captions": True,
                "blocked": False,
            }
        ],
    }
    assert course == [CID]
    lectures = {x["entry_id"]: x for x in client.get(f"/courses/{CID}").json()["lectures"]}
    assert lectures[f"yt_{VID}"]["media_url"] == f"https://www.youtube.com/watch?v={VID}"
    assert db.lecture_captions(f"yt_{VID}", user_id=db.LOCAL_USER_ID) == SRT


@pytest.mark.integration
def test_a_playlist_stores_only_videos_with_captions(course):
    r = client.post(
        f"/courses/{CID}/youtube", json={"url": f"https://www.youtube.com/playlist?list={PL}"}
    )
    body = r.json()
    assert (body["kind"], body["found"], body["added"]) == ("playlist", 2, 1)
    assert [v["has_captions"] for v in body["videos"]] == [True, False]
    ids = {x["entry_id"] for x in client.get(f"/courses/{CID}").json()["lectures"]}
    assert "yt_aaaaaaaaaaa" in ids and "yt_bbbbbbbbbbb" not in ids
    lec = next(
        x
        for x in client.get(f"/courses/{CID}").json()["lectures"]
        if x["entry_id"] == "yt_aaaaaaaaaaa"
    )
    assert lec["lecture_no"] == 1


@pytest.mark.integration
def test_removing_a_youtube_lecture(course):
    client.post(f"/courses/{CID}/youtube", json={"url": f"https://youtu.be/{VID}"})
    assert client.delete(f"/courses/{CID}/youtube/{VID}").status_code == 204
    assert client.delete(f"/courses/{CID}/youtube/{VID}").status_code == 404
    assert client.delete(f"/courses/{CID}/youtube/bad").status_code == 422


@pytest.mark.integration
def test_bad_link_and_unknown_course(course):
    r = client.post(f"/courses/{CID}/youtube", json={"url": "https://vimeo.com/1"})
    assert r.status_code == 422 and "YouTube" in r.json()["detail"]
    r = client.post("/courses/canvas-1/youtube", json={"url": f"https://youtu.be/{VID}"})
    assert r.status_code == 404


@pytest.mark.integration
def test_youtube_down_is_502(course, monkeypatch):
    def down(link):
        raise yt.YouTubeUnavailable

    monkeypatch.setattr(yt, "fetch", down)
    r = client.post(f"/courses/{CID}/youtube", json={"url": f"https://youtu.be/{VID}"})
    assert r.status_code == 502


@pytest.mark.integration
def test_ask_accepts_a_youtube_lecture_id():
    from app.schemas import AskRequest, StudyRequest

    AskRequest(course_id=CID, question="q", entry_id=f"yt_{VID}")
    StudyRequest(entry_id=f"yt_{VID}", kind="teach")


@pytest.mark.integration
def test_refused_captions_are_not_reported_as_missing(course, monkeypatch):
    def partly(link):
        return [
            yt.Fetched(yt.Video("aaaaaaaaaaa", "Lecture 1", 3000.0), SRT),
            yt.Fetched(yt.Video("bbbbbbbbbbb", "Lecture 2", 2900.0), None, blocked=True),
        ]

    monkeypatch.setattr(yt, "fetch", partly)
    body = client.post(f"/courses/{CID}/youtube", json={"url": f"https://youtu.be/{VID}"}).json()
    assert (body["added"], body["blocked"]) == (1, 1)
    assert [v["blocked"] for v in body["videos"]] == [False, True]


@pytest.mark.integration
def test_all_refused_is_503(course, monkeypatch):
    monkeypatch.setattr(
        yt, "fetch", lambda link: [yt.Fetched(yt.Video(VID, "x", 1.0), None, blocked=True)]
    )
    r = client.post(f"/courses/{CID}/youtube", json={"url": f"https://youtu.be/{VID}"})
    assert r.status_code == 503 and "Try again" in r.json()["detail"]


def test_fetch_stops_asking_after_the_first_refusal(monkeypatch):
    videos = [yt.Video(c * 11, c, 1.0) for c in "abcdef"]
    asked = []

    def fake_captions(vid, api=None):
        asked.append(vid)
        if vid == "b" * 11:
            raise yt.Blocked
        return SRT

    monkeypatch.setattr(yt, "WORKERS", 1)
    monkeypatch.setattr(yt, "list_videos", lambda link: videos)
    monkeypatch.setattr(yt, "_transcript_api", lambda: None)
    monkeypatch.setattr(yt, "captions", fake_captions)
    out = yt.fetch(yt.Link("playlist", PL))
    assert asked == ["a" * 11, "b" * 11]
    assert [f.blocked for f in out] == [False, True, True, True, True, True]
    assert out[0].captions_srt == SRT


def test_captions_tell_refusal_from_no_captions():
    from youtube_transcript_api import IpBlocked, TranscriptsDisabled

    class Api:
        def __init__(self, exc):
            self.exc = exc

        def list(self, vid):
            raise self.exc(vid)

    assert yt.captions(VID, Api(TranscriptsDisabled)) is None
    with pytest.raises(yt.Blocked):
        yt.captions(VID, Api(IpBlocked))
