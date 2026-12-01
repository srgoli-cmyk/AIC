// Calls to the FastAPI backend (contracts/api.md). Errors carry a message that is safe to show.
import { DEMO_COURSES, demoAnswer, demoCourse, demoStudy } from "./demo.js";
import { BackendError, Stopped, StreamUnavailable, onSignedOut, signedOut } from "./errors.js";
import { backendFor } from "./backendurl.js";
import { streamAnswer } from "./stream.js";

export { BackendError, Stopped, StreamUnavailable, onSignedOut };

const params = new URLSearchParams(location.search);
// Its own origin at /app/; ?backend= only for another local port (src/backendurl.js).
export const BACKEND = backendFor(location, params);
export let demo = params.has("demo");


export function useDemo() {
  demo = true;
}

async function call(path, init, timeoutMs) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  // The caller's signal (the Stop button) aborts the request too.
  const outer = init?.signal;
  if (outer?.aborted) {
    clearTimeout(timer);
    throw new Stopped("stopped");
  }
  const onAbort = () => ctrl.abort();
  outer?.addEventListener("abort", onAbort, { once: true });
  let res;
  try {
    // Include credentials so the aic_session cookie is sent on same-origin & cross-origin dev requests
    res = await fetch(`${BACKEND}${path}`, { credentials: "include", ...init, signal: ctrl.signal });
  } catch (e) {
    if (outer?.aborted) throw new Stopped("stopped");
    throw new BackendError(
      e.name === "AbortError" ? "The backend took too long to answer." : "Could not reach the backend. Is `make start` running?"
    );
  } finally {
    clearTimeout(timer);
    outer?.removeEventListener("abort", onAbort);
  }
  if (res.status === 204) return null;
  let body;
  try {
    body = await res.json();
  } catch {
    const err = new BackendError(`The backend returned ${res.status}.`);
    err.status = res.status;
    throw err;
  }
  if (!res.ok) {
    const err = new BackendError(typeof body?.detail === "string" ? body.detail : `The backend returned ${res.status}.`);
    err.status = res.status;
    // /auth/me answers 401 for "not signed in yet", which start() handles itself.
    if (res.status === 401 && path !== "/auth/me") signedOut();
    throw err;
  }
  return body;
}

const pause = (ms) => new Promise((r) => setTimeout(r, ms));

/**
 * Fetch profile of currently logged-in student (GET /auth/me).
 * Returns { id, email, name } or null when unauthenticated.
 */
export async function me() {
  if (demo) {
    return { id: "usr_demo", email: "student@ucsd.edu", name: "Demo Student" };
  }
  try {
    return await call("/auth/me", {}, 5000);
  } catch (err) {
    if (err.status === 401 || err.message === "not authenticated") {
      return null;
    }
    throw err;
  }
}

/**
 * Revoke session and log out (POST /auth/logout).
 */
export async function logout() {
  if (demo) return;
  await call("/auth/logout", { method: "POST" }, 5000);
}

/**
 * Email + password: create an account, or sign in to one (POST /auth/password/signup|login).
 * Both set the session cookie and return { id, email, name }; errors carry the backend's text.
 */
export async function passwordSignup(email, password, name) {
  return call("/auth/password/signup", jsonPost({ email, password, name }), 15000);
}

export async function passwordLogin(email, password) {
  return call("/auth/password/login", jsonPost({ email, password }), 15000);
}

function jsonPost(body) {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

/**
 * URL to initiate Google OIDC login with PKCE for web client.
 */
export function loginUrl() {
  return `${BACKEND}/auth/google/login?client=web`;
}

// The extension ids this backend trusts (env EXTENSION_ID: the team build and the Web Store build).
// Asked once; an empty list means the page never talks to an extension.
let extensionIdsPromise = null;
export function extensionIds() {
  if (demo) return Promise.resolve([]);
  extensionIdsPromise ??= call("/auth/extension/ids", {}, 5000)
    .then((res) => (Array.isArray(res?.ids) ? res.ids.filter((id) => typeof id === "string" && /^[a-p]{32}$/.test(id)) : []))
    .catch(() => {
      extensionIdsPromise = null; // try again next time
      return [];
    });
  return extensionIdsPromise;
}

export async function requestExtensionCode(challenge) {
  return call("/auth/extension/code", { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ challenge }) }, 5000);
}

/** Send a message to one extension id. Resolves to its reply, or null if it is not installed or does not answer. */
export function sendToExtension(msg, extensionId) {
  const send = globalThis.chrome?.runtime?.sendMessage;
  if (typeof send !== "function" || !extensionId) return Promise.resolve(null);
  return new Promise((resolve) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) {
        settled = true;
        resolve(null);
      }
    }, 2000);
    try {
      send.call(globalThis.chrome.runtime, extensionId, msg, (res) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (globalThis.chrome?.runtime?.lastError) resolve(null);
        else resolve(res ?? null);
      });
    } catch {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        resolve(null);
      }
    }
  });
}

/**
 * Hand this page's sign-in to the installed extension. Tries each trusted id; the first that
 * answers is used. The extension answers `paired` when it is already signed in as `userId`, and
 * then nothing more happens (no new code, no new extension session).
 */
export async function syncLoginToExtension(userId) {
  try {
    for (const id of await extensionIds()) {
      const chal = await sendToExtension({ type: "WEB_AUTH_CHALLENGE", userId }, id);
      if (!chal?.ok) continue;
      if (chal.paired) return true;
      if (!chal.challenge) return false;
      const res = await requestExtensionCode(chal.challenge);
      if (!res?.code) return false;
      const done = await sendToExtension({ type: "WEB_AUTH_CODE", code: res.code }, id);
      return Boolean(done?.ok);
    }
    return false;
  } catch {
    return false;
  }
}

export async function syncLogoutToExtension() {
  const ids = await extensionIds();
  await Promise.all(ids.map((id) => sendToExtension({ type: "WEB_AUTH_LOGOUT" }, id)));
}

export async function health() {
  if (demo) return true;
  try {
    await call("/health", {}, 4000);
    return true;
  } catch {
    return false;
  }
}

export async function courses() {
  if (demo) return DEMO_COURSES;
  const list = await call("/courses", {}, 10000);
  if (!Array.isArray(list)) throw new BackendError("The backend sent a list this page cannot read.");
  return list;
}

export async function course(courseId) {
  if (demo) {
    await pause(250);
    const c = demoCourse(courseId);
    if (!c) throw new BackendError("course not synced");
    return c;
  }
  const c = await call(`/courses/${encodeURIComponent(courseId)}`, {}, 10000);
  if (typeof c?.code !== "string" || !Array.isArray(c.lectures)) throw new BackendError("The backend sent a course this page cannot read.");
  return c;
}

export async function ask(courseId, question, entryId, signal) {
  if (demo) {
    await pause(1400);
    return demoAnswer(question, entryId);
  }
  const body = { course_id: courseId, question };
  if (entryId) body.entry_id = entryId;
  const res = await call(
    "/ask",
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal },
    120000
  );
  if (typeof res?.answer !== "string" || !Array.isArray(res.sources)) {
    throw new BackendError("The backend sent an answer this page cannot read.");
  }
  return res;
}

/**
 * The same question over POST /ask/stream: onDelta(text) gets each piece as it is written, and the
 * result is the final answer, as /ask returns it. Throws StreamUnavailable when /ask should be used
 * instead, Stopped when `signal` aborts, BackendError otherwise. Gives up after two minutes, like /ask.
 */
export async function askStream(courseId, question, entryId, { onDelta, signal } = {}) {
  if (demo) return demoStream(demoAnswer(question, entryId), onDelta, signal);
  const body = { course_id: courseId, question };
  if (entryId) body.entry_id = entryId;
  if (signal?.aborted) throw new Stopped("stopped");
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 120000);
  const onAbort = () => ctrl.abort();
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    return await streamAnswer(fetch, `${BACKEND}/ask/stream`, body, { onDelta, signal: ctrl.signal });
  } catch (e) {
    // Our own two-minute limit, not Stop: say so, and don't fall back for another two minutes.
    if (e instanceof Stopped && !signal?.aborted) throw new BackendError("The backend took too long to answer.");
    throw e;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}

async function demoStream(res, onDelta, signal) {
  for (const word of res.answer.match(/\S+\s*/g) || []) {
    if (signal?.aborted) throw new Stopped("stopped");
    await pause(25);
    onDelta?.(word);
  }
  return res;
}

/**
 * A lesson ("teach"), flashcards or practice problems ("quiz") written from one lecture
 * (POST /study). `{ empty: true }` when the lecture has nothing indexed yet.
 */
export async function study(entryId, kind) {
  if (demo) {
    await pause(1200);
    return demoStudy(kind);
  }
  let res;
  try {
    // A lesson is a long reply, and practice problems are written and then checked.
    res = await call("/study", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ entry_id: entryId, kind }) }, 300000); // writing, then a second model checks the math
  } catch (err) {
    if (err.message === "lecture not indexed") return { empty: true };
    throw err;
  }
  const list = kind === "teach" ? res?.sections : kind === "flashcards" ? res?.cards : res?.questions;
  if (!Array.isArray(list) || !list.length) throw new BackendError("The backend sent a study set this page cannot read.");
  if (kind !== "teach") return res;
  return {
    sections: res.sections.map((x) => ({ ...x, problems: (x.problems || []).map((q) => ({ ...q, steps: q.steps || [], fromLecture: q.from_lecture === true })) })),
    check: Array.isArray(res.check) ? res.check : [],
  };
}

// ---------- Slides and the course website ----------

const enc = encodeURIComponent;
const JSON_HEADERS = { "Content-Type": "application/json" };

/** The course's documents (Canvas files and pages from its website). */
export async function documents(courseId) {
  if (demo) return [];
  const list = await call(`/courses/${enc(courseId)}/documents`, {}, 10000);
  return Array.isArray(list) ? list : [];
}

/** The course's website and how its sync is going, or null. */
export async function site(courseId) {
  if (demo) return null;
  return call(`/courses/${enc(courseId)}/site`, {}, 10000);
}

/** Search the web for the course's website: { site, candidates }. Up to a minute. */
export async function searchSite(courseId) {
  const res = await call(`/courses/${enc(courseId)}/site/search`, { method: "POST" }, 120000);
  return { site: res?.site ?? null, candidates: Array.isArray(res?.candidates) ? res.candidates : [] };
}

export async function pickSite(courseId, url) {
  return call(`/courses/${enc(courseId)}/site`, { method: "PUT", headers: JSON_HEADERS, body: JSON.stringify({ url }) }, 30000);
}

export async function resyncSite(courseId) {
  return call(`/courses/${enc(courseId)}/site/sync`, { method: "POST" }, 10000);
}

export async function forgetSite(courseId) {
  return call(`/courses/${enc(courseId)}/site`, { method: "DELETE" }, 10000);
}

// ---------- YouTube lectures ----------

/** Add a YouTube video or playlist to the course: { kind, found, added, videos }. Minutes for a long playlist. */
export async function addYoutube(courseId, url) {
  const res = await call(`/courses/${enc(courseId)}/youtube`, { method: "POST", headers: JSON_HEADERS, body: JSON.stringify({ url }) }, 600000);
  if (!Array.isArray(res?.videos)) throw new BackendError("The backend sent an answer this page cannot read.");
  return res;
}

export async function removeYoutube(courseId, videoId) {
  return call(`/courses/${enc(courseId)}/youtube/${enc(videoId)}`, { method: "DELETE" }, 10000);
}
