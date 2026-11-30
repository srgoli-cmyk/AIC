// The YouTube tab's wording, which lectures count as YouTube ones, and YouTube links being linkable.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.location = new URL("http://localhost:5173/"); // api.js reads it when loaded
const { addedText, isYoutubeLecture } = await import("../src/youtube.js");
const { safeUrl } = await import("../src/render.js");

const v = (has_captions) => ({ entry_id: "yt_aaaaaaaaaaa", title: "t", has_captions });

test("one video, with or without captions", () => {
  assert.match(addedText({ kind: "video", found: 1, added: 1, videos: [v(true)] }), /^Added\./);
  assert.match(addedText({ kind: "video", found: 1, added: 0, videos: [v(false)] }), /no captions/);
});

test("a playlist says how many were added and skipped", () => {
  assert.equal(
    addedText({ kind: "playlist", found: 3, added: 2, videos: [v(true), v(true), v(false)] }),
    "Added 2 of 3 videos from the playlist. 1 video had no captions and was skipped."
  );
  assert.match(addedText({ kind: "playlist", found: 100, added: 100, videos: Array(100).fill(v(true)) }), /first 100/);
});

test("videos YouTube refused are not called captionless, and the student is told to retry", () => {
  const blocked = { ...v(false), blocked: true };
  assert.equal(
    addedText({ kind: "playlist", found: 3, added: 1, blocked: 2, videos: [v(true), blocked, blocked] }),
    "Added 1 of 3 videos from the playlist. YouTube wouldn't send captions for 2 videos right now. Add the same link again later to get them."
  );
});

test("YouTube lectures are told apart by their id", () => {
  assert.ok(isYoutubeLecture({ entry_id: "yt_aircAruvnKk" }));
  assert.ok(!isYoutubeLecture({ entry_id: "1_abcdefgh" }));
  assert.ok(!isYoutubeLecture(null));
});

test("a YouTube source link is linked, other YouTube URLs are not", () => {
  assert.equal(safeUrl("https://www.youtube.com/watch?v=aircAruvnKk&t=61"), "https://www.youtube.com/watch?v=aircAruvnKk&t=61");
  assert.equal(safeUrl("https://www.youtube.com/watch?v=aircAruvnKk"), "https://www.youtube.com/watch?v=aircAruvnKk");
  assert.equal(safeUrl("https://www.youtube.com/watch?v=aircAruvnKk&list=x"), null);
  assert.equal(safeUrl("https://youtube.com.evil.example/watch?v=aircAruvnKk"), null);
});
