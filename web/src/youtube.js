// The YouTube tab: paste a video or playlist link and its captions become lectures of the course
// (contracts/api.md, "YouTube lectures"). Videos added this way are listed with a Remove button.
import * as api from "./api.js";
import { $, el } from "./dom.js";

const pane = () => $("youtube");
const YT_PREFIX = "yt_";

let busy = false;
let message = null; // { text, error, missing: [titles] }
let ctx = null; // { course, onChange }

const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export function isYoutubeLecture(l) {
  return typeof l?.entry_id === "string" && l.entry_id.startsWith(YT_PREFIX);
}

/** What an add did, in words. */
export function addedText(res) {
  const blocked = res.blocked || 0;
  const missing = res.videos.filter((v) => !v.has_captions && !v.blocked).length;
  const retry = blocked ? ` YouTube wouldn't send captions for ${plural(blocked, "video")} right now. Add the same link again later to get ${blocked === 1 ? "it" : "them"}.` : "";
  if (res.kind === "video") {
    return res.added ? "Added. It's being indexed and shows up in the lecture list." : "That video has no captions, so there's nothing to search. Nothing was added.";
  }
  const parts = [`Added ${res.added} of ${plural(res.found, "video")} from the playlist.`];
  if (missing) parts.push(`${plural(missing, "video")} had no captions and ${missing === 1 ? "was" : "were"} skipped.`);
  if (res.found >= 100) parts.push("Only the first 100 videos are read.");
  return parts.join(" ") + retry;
}

export function hideYoutube() {
  ctx = null;
  pane().hidden = true;
}

/** Show the tab for a course. `onChange` reloads the course after videos are added or removed. */
export function showYoutube(course, onChange) {
  if (ctx?.course.course_id !== course.course_id) message = null;
  ctx = { course, onChange };
  pane().hidden = false;
  render();
}

async function add(e) {
  e.preventDefault();
  const input = $("yt-url");
  const url = input.value.trim();
  if (busy || !url || !ctx) return;
  const { course, onChange } = ctx;
  busy = true;
  message = null;
  render();
  try {
    const res = await api.addYoutube(course.course_id, url);
    message = { text: addedText(res), missing: res.kind === "playlist" ? res.videos.filter((v) => !v.has_captions && !v.blocked).map((v) => v.title) : [] };
    busy = false;
    await onChange();
    $("yt-url").value = "";
  } catch (err) {
    busy = false;
    message = { text: err.message || "Something went wrong.", error: true };
    render();
  }
}

async function remove(l) {
  if (busy || !ctx) return;
  busy = true;
  message = null;
  render();
  try {
    await api.removeYoutube(ctx.course.course_id, l.entry_id.slice(YT_PREFIX.length));
    busy = false;
    await ctx.onChange();
  } catch (err) {
    busy = false;
    message = { text: err.message || "Something went wrong.", error: true };
    render();
  }
}

function render() {
  if (!ctx) return;
  const typed = $("yt-url")?.value || "";
  const added = ctx.course.lectures.filter(isYoutubeLecture);
  pane().replaceChildren(
    el(
      "div",
      { class: "study-card yt-card" },
      el("h3", {}, "Add lectures from YouTube"),
      el("p", {}, "Paste a link to a lecture video or a whole playlist, from your professor or anyone else. Each video's captions become a lecture you can ask about and study."),
      el(
        "form",
        { class: "ask yt-form", autocomplete: "off", on: { submit: add } },
        el("label", { class: "sr", for: "yt-url" }, "YouTube link"),
        el("input", { id: "yt-url", type: "url", inputmode: "url", placeholder: "https://www.youtube.com/playlist?list=…", maxlength: "2000", value: typed, disabled: busy || null }),
        el("button", { class: "cta small", type: "submit", disabled: busy || null }, busy ? "Reading…" : "Add")
      ),
      busy ? el("p", { class: "yt-note" }, "Reading the captions. A long playlist can take a few minutes.") : null,
      message ? el("p", { class: message.error ? "yt-note error" : "yt-note" }, message.text) : null,
      message?.missing?.length
        ? el("ul", { class: "yt-missing" }, ...message.missing.slice(0, 20).map((t) => el("li", {}, t)))
        : null
    ),
    added.length
      ? el(
          "div",
          { class: "study-card yt-card" },
          el("h3", {}, `From YouTube (${added.length})`),
          el(
            "ul",
            { class: "yt-list" },
            ...added.map((l) =>
              el(
                "li",
                {},
                el("a", { href: `https://www.youtube.com/watch?v=${encodeURIComponent(l.entry_id.slice(YT_PREFIX.length))}`, target: "_blank", rel: "noopener noreferrer" }, l.title),
                el("button", { type: "button", class: "clear", disabled: busy || null, on: { click: () => remove(l) } }, "Remove")
              )
            )
          )
        )
      : null
  );
}
