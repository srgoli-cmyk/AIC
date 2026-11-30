// Authentication helpers for the Chrome extension (Google OIDC flow with a nonce/challenge pair).
//
// Login binding: the extension makes a random nonce, sends only its SHA-256 challenge in the login
// URL, and remembers the nonce and the login tab in chrome.storage.session. The handoff page is
// exchanged only in that tab, once, within PENDING_TTL_MS, together with the nonce. A code obtained
// elsewhere (an attacker's own login) can't be exchanged because it was not bound to this nonce.
import { AUTH_ERR, BACKEND_AUTH_ERRORS } from "./authErrors.js";
import { BACKEND_URL } from "./config.js";

export const PENDING_KEY = "pendingLogin";
export const PENDING_TTL_MS = 10 * 60 * 1000;
export const WEB_PENDING_KEY = "pendingWebLogin";
export const WEB_PENDING_TTL_MS = 2 * 60 * 1000;

function base64url(bytes) {
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** 32 random bytes (256 bits), base64url without padding. */
export function makeNonce() {
  return base64url(crypto.getRandomValues(new Uint8Array(32)));
}

/** base64url (no padding) of SHA-256 over the nonce's UTF-8 bytes. */
export async function challengeFor(nonce) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(nonce));
  return base64url(new Uint8Array(digest));
}

/** URL to begin Google OIDC authentication in a new browser tab. */
export function authLoginUrl(challenge, backendUrl = BACKEND_URL) {
  return `${backendUrl}/auth/google/login?client=extension&nonce=${encodeURIComponent(challenge)}`;
}

/**
 * Start a login: new nonce, open the login tab with the challenge, remember the pending login in
 * chrome.storage.session. A new login replaces any previous pending one.
 */
export async function startLogin({ chrome, backendUrl = BACKEND_URL, now = Date.now }) {
  const nonce = makeNonce();
  const challenge = await challengeFor(nonce);
  await chrome.storage.session.remove(PENDING_KEY);
  const tab = await chrome.tabs.create({ url: authLoginUrl(challenge, backendUrl) });
  if (!Number.isInteger(tab?.id)) return false;
  await chrome.storage.session.set({ [PENDING_KEY]: { nonce, tabId: tab.id, startedAt: now() } });
  return true;
}

let queue = Promise.resolve();

/**
 * Handle tab navigation to the extension auth handoff page (/auth/extension/done).
 * Only the tab opened by the pending login, within the time limit, is handled; everything else is
 * ignored without a request, a stored error or closing the tab. The pending login is cleared after
 * this one attempt, before the exchange result is awaited.
 * Returns true if the URL was handled.
 */
export function handleAuthRedirect(args) {
  // Serialized so two tab events for the same page can't both read the pending login.
  const run = queue.then(() => handleOne(args));
  queue = run.catch(() => {});
  return run;
}

async function handleOne({ url, tabId, chrome, fetchFn = fetch, backendUrl = BACKEND_URL, now = Date.now }) {
  if (!url || typeof url !== "string") return false;
  let parsed;
  try {
    parsed = new URL(url);
    const backend = new URL(backendUrl);
    const isLocalhost =
      (parsed.hostname === "localhost" || parsed.hostname === "127.0.0.1") &&
      (backend.hostname === "localhost" || backend.hostname === "127.0.0.1") &&
      parsed.port === backend.port;
    if (!(parsed.origin === backend.origin || isLocalhost) || !parsed.pathname.endsWith("/auth/extension/done")) {
      return false;
    }
  } catch {
    return false;
  }

  let pending;
  try {
    pending = (await chrome.storage.session.get(PENDING_KEY))?.[PENDING_KEY];
  } catch {
    return false;
  }
  if (
    !pending ||
    typeof pending.nonce !== "string" ||
    !Number.isInteger(tabId) ||
    pending.tabId !== tabId ||
    !Number.isFinite(pending.startedAt) ||
    now() - pending.startedAt > PENDING_TTL_MS ||
    now() < pending.startedAt
  ) {
    return false;
  }

  const code = parsed.searchParams.get("code");
  const error = parsed.searchParams.get("error");
  // A bare done page carries nothing to act on: keep the pending login and leave the tab alone.
  if (!code && !error) return false;

  // One attempt only: clear before awaiting the exchange.
  await chrome.storage.session.remove(PENDING_KEY);

  if (code) {
    try {
      const res = await fetchFn(`${backendUrl}/auth/extension/exchange`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code, nonce: pending.nonce }),
      });
      if (res.ok) {
        const data = await res.json();
        await chrome.storage.local.set({
          authToken: data.token,
          authUser: data.user,
          authError: null,
        });
      } else {
        await chrome.storage.local.set({ authError: AUTH_ERR.EXCHANGE_FAILED });
      }
    } catch {
      await chrome.storage.local.set({ authError: AUTH_ERR.NETWORK_ERROR });
    }
  } else if (error) {
    const known = BACKEND_AUTH_ERRORS.includes(error) ? error : AUTH_ERR.LOGIN_FAILED;
    await chrome.storage.local.set({ authError: known });
  }

  // Close the login handoff tab
  if (chrome.tabs?.remove) {
    try {
      Promise.resolve(chrome.tabs.remove(tabId)).catch(() => {});
    } catch {
      // Closing is cosmetic
    }
  }
  return true;
}

/**
 * Clear stored extension auth and sync state from chrome.storage.local and reset the badge.
 */
export async function clearLocalAuth({ chrome }) {
  await chrome.storage.local.remove([
    "authToken",
    "authUser",
    "authError",
    "lastSync",
    "syncState",
    "auto",
  ]);
  try {
    await chrome.action?.setBadgeText?.({ text: "" });
  } catch {
    // Badge cleanup is cosmetic
  }
}

/**
 * Revoke the current extension session on the backend and clear local storage.
 */
export async function authLogout({ token, fetchFn = fetch, backendUrl = BACKEND_URL, chrome }) {
  if (token) {
    try {
      await fetchFn(`${backendUrl}/auth/logout`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      });
    } catch {
      // Best-effort remote revocation
    }
  }
  await clearLocalAuth({ chrome });
}

/**
 * True only when `origin` matches `backendUrl` (allowing localhost/127.0.0.1 interchangeability
 * on the same port in local development).
 */
export function isAllowedWebOrigin(origin, backendUrl = BACKEND_URL) {
  if (!origin || typeof origin !== "string") return false;
  try {
    const parsed = new URL(origin);
    const backend = new URL(backendUrl);
    if (parsed.origin === backend.origin) return true;
    return (
      parsed.protocol === backend.protocol &&
      (parsed.hostname === "localhost" || parsed.hostname === "127.0.0.1") &&
      (backend.hostname === "localhost" || backend.hostname === "127.0.0.1") &&
      parsed.port === backend.port
    );
  } catch {
    return false;
  }
}

export async function createWebSyncChallenge({ chrome, now = Date.now }) {
  const nonce = makeNonce();
  const challenge = await challengeFor(nonce);
  await chrome.storage.session.set({ [WEB_PENDING_KEY]: { nonce, startedAt: now() } });
  return { ok: true, challenge };
}

export async function completeWebSyncCode({
  code,
  chrome,
  fetchFn = fetch,
  backendUrl = BACKEND_URL,
  now = Date.now,
}) {
  if (typeof code !== "string" || !code || code.length > 200) return { ok: false };
  let pending;
  try {
    pending = (await chrome.storage.session.get(WEB_PENDING_KEY))?.[WEB_PENDING_KEY];
    await chrome.storage.session.remove(WEB_PENDING_KEY);
  } catch {
    return { ok: false };
  }
  if (
    !pending ||
    typeof pending.nonce !== "string" ||
    !Number.isFinite(pending.startedAt) ||
    now() - pending.startedAt > WEB_PENDING_TTL_MS ||
    now() < pending.startedAt
  ) {
    return { ok: false };
  }
  try {
    const { authToken: oldToken } = await chrome.storage.local.get("authToken");
    const res = await fetchFn(`${backendUrl}/auth/extension/exchange`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, nonce: pending.nonce }),
    });
    if (!res.ok) return { ok: false };
    const data = await res.json();
    await chrome.storage.local.set({
      authToken: data.token,
      authUser: data.user,
      authError: null,
    });
    // Revoke the replaced session after the new one is stored; best effort.
    if (typeof oldToken === "string" && oldToken && oldToken !== data.token) {
      try {
        await fetchFn(`${backendUrl}/auth/logout`, {
          method: "POST",
          headers: { Authorization: `Bearer ${oldToken}` },
        });
      } catch {
        // Old session expires on its own
      }
    }
    return { ok: true };
  } catch {
    return { ok: false };
  }
}

/**
 * Verify the stored extension token against GET /auth/me. Clears local auth only on 401.
 * Returns true if still signed in (or unreachable), false if cleared.
 */
export async function verifySession({ chrome, fetchFn = fetch, backendUrl = BACKEND_URL }) {
  const { authToken } = await chrome.storage.local.get("authToken");
  if (!authToken) return false;
  try {
    const res = await fetchFn(`${backendUrl}/auth/me`, {
      headers: { Authorization: `Bearer ${authToken}` },
    });
    if (res.status === 401) {
      await clearLocalAuth({ chrome });
      return false;
    }
  } catch {
    // Keep stored state when backend is offline
  }
  return true;
}

export async function handleWebLogout({ chrome, fetchFn = fetch, backendUrl = BACKEND_URL }) {
  const { authToken } = await chrome.storage.local.get("authToken");
  if (!authToken) {
    await clearLocalAuth({ chrome });
    return { ok: true, cleared: true };
  }
  const stillValid = await verifySession({ chrome, fetchFn, backendUrl });
  return { ok: !stillValid, cleared: !stillValid };
}

/**
 * Handle externally_connectable messages from /app/. Only allows auth-sync messages from the
 * configured backend origin.
 */
export async function handleExternalMessage({
  msg,
  sender,
  chrome,
  fetchFn = fetch,
  backendUrl = BACKEND_URL,
  now = Date.now,
}) {
  if (!isAllowedWebOrigin(sender?.origin, backendUrl)) return { ok: false };
  if (msg?.type === "WEB_AUTH_CHALLENGE") {
    const userId =
      typeof msg.userId === "string" && msg.userId.length > 0 && msg.userId.length <= 100
        ? msg.userId
        : null;
    if (userId) {
      try {
        const { authToken, authUser } = await chrome.storage.local.get(["authToken", "authUser"]);
        if (
          authToken &&
          typeof authUser?.id === "string" &&
          authUser.id === userId &&
          (await verifySession({ chrome, fetchFn, backendUrl }))
        ) {
          return { ok: true, paired: true };
        }
      } catch {
        // Fall through to a normal challenge
      }
    }
    return createWebSyncChallenge({ chrome, now });
  }
  if (msg?.type === "WEB_AUTH_CODE") {
    return completeWebSyncCode({ code: msg.code, chrome, fetchFn, backendUrl, now });
  }
  if (msg?.type === "WEB_AUTH_LOGOUT") {
    return handleWebLogout({ chrome, fetchFn, backendUrl });
  }
  return { ok: false };
}
