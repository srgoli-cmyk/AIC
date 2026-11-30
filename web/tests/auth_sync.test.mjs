import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.location ??= {
  origin: "http://localhost:8000",
  hostname: "localhost",
  search: "",
  pathname: "/app/",
};

const api = await import("../src/api.js");

const TEAM = "gdgflcpoijokbdnckcojphfoinhkbbmd";
const STORE = "abcdefghijklmnopabcdefghijklmnop";

function json(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

// Runs `fn` with a fake chrome.runtime and fetch. `installed` maps an extension id to its handler;
// ids not in it behave like a missing extension (lastError, no reply). Each test gets a fresh
// module so the cached id list does not leak between tests.
async function withFakes({ ids = [TEAM], installed = {}, codeStatus = 200 }, fn) {
  const prevChrome = globalThis.chrome;
  const prevFetch = globalThis.fetch;
  const sent = [];
  const fetched = [];
  const runtime = {
    lastError: undefined,
    sendMessage(extId, msg, cb) {
      sent.push({ extId, msg });
      const handler = installed[extId];
      if (!handler) {
        runtime.lastError = { message: "Could not establish connection." };
        cb(undefined);
        runtime.lastError = undefined;
        return;
      }
      cb(handler(msg));
    },
  };
  globalThis.chrome = { runtime };
  globalThis.fetch = async (url, init) => {
    fetched.push({ url, init });
    if (url.endsWith("/auth/extension/ids")) return json({ ids });
    if (url.endsWith("/auth/extension/code")) return json({ code: "one_time_code_123" }, codeStatus);
    return json({}, 404);
  };
  try {
    const fresh = await import(`../src/api.js?case=${Math.random()}`);
    await fn({ api: fresh, sent, fetched });
  } finally {
    globalThis.chrome = prevChrome;
    globalThis.fetch = prevFetch;
  }
}

const pairingExtension = (log = []) => (msg) => {
  log.push(msg);
  if (msg.type === "WEB_AUTH_CHALLENGE") return { ok: true, challenge: "a".repeat(43) };
  if (msg.type === "WEB_AUTH_CODE") return { ok: true };
  return { ok: true, cleared: true };
};

test("syncLoginToExtension returns false safely when chrome.runtime is absent", async () => {
  const prevChrome = globalThis.chrome;
  delete globalThis.chrome;
  try {
    assert.equal(await api.syncLoginToExtension("usr_1"), false);
  } finally {
    globalThis.chrome = prevChrome;
  }
});

test("pairing asks the extension for a challenge, mints a code, and hands it over", async () => {
  await withFakes({ installed: { [TEAM]: pairingExtension() } }, async ({ api, sent, fetched }) => {
    assert.equal(await api.syncLoginToExtension("usr_1"), true);
    assert.deepEqual(sent, [
      { extId: TEAM, msg: { type: "WEB_AUTH_CHALLENGE", userId: "usr_1" } },
      { extId: TEAM, msg: { type: "WEB_AUTH_CODE", code: "one_time_code_123" } },
    ]);
    const code = fetched.find((f) => f.url.endsWith("/auth/extension/code"));
    assert.deepEqual(JSON.parse(code.init.body), { challenge: "a".repeat(43) });
  });
});

test("an extension already signed in as this student answers paired: no code is minted", async () => {
  const ext = (msg) => (msg.type === "WEB_AUTH_CHALLENGE" ? { ok: true, paired: true } : { ok: false });
  await withFakes({ installed: { [TEAM]: ext } }, async ({ api, sent, fetched }) => {
    assert.equal(await api.syncLoginToExtension("usr_1"), true);
    assert.equal(sent.length, 1);
    assert.equal(fetched.some((f) => f.url.endsWith("/auth/extension/code")), false);
  });
});

test("with two trusted ids, the installed one is found and used", async () => {
  await withFakes({ ids: [TEAM, STORE], installed: { [STORE]: pairingExtension() } }, async ({ api, sent }) => {
    assert.equal(await api.syncLoginToExtension("usr_1"), true);
    assert.deepEqual(sent.map((s) => s.extId), [TEAM, STORE, STORE]);
    assert.equal(sent[2].msg.type, "WEB_AUTH_CODE");
  });
});

test("no trusted ids: the page never messages an extension", async () => {
  await withFakes({ ids: [], installed: { [TEAM]: pairingExtension() } }, async ({ api, sent }) => {
    assert.equal(await api.syncLoginToExtension("usr_1"), false);
    assert.equal(sent.length, 0);
  });
});

test("ids that are not Chrome extension ids are ignored", async () => {
  await withFakes({ ids: ["evil", 42, TEAM.toUpperCase()], installed: { [TEAM]: pairingExtension() } }, async ({ api, sent }) => {
    assert.equal(await api.syncLoginToExtension("usr_1"), false);
    assert.equal(sent.length, 0);
  });
});

test("a refused code is not sent to the extension", async () => {
  await withFakes({ installed: { [TEAM]: pairingExtension() }, codeStatus: 401 }, async ({ api, sent }) => {
    assert.equal(await api.syncLoginToExtension("usr_1"), false);
    assert.equal(sent.filter((s) => s.msg.type === "WEB_AUTH_CODE").length, 0);
  });
});

test("syncLogoutToExtension tells every trusted id", async () => {
  await withFakes({ ids: [TEAM, STORE], installed: { [TEAM]: pairingExtension() } }, async ({ api, sent }) => {
    await api.syncLogoutToExtension();
    assert.deepEqual(
      sent.map((s) => [s.extId, s.msg.type]),
      [
        [TEAM, "WEB_AUTH_LOGOUT"],
        [STORE, "WEB_AUTH_LOGOUT"],
      ]
    );
  });
});
