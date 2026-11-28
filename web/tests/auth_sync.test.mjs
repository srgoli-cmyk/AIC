import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.location ??= {
  origin: "http://localhost:8000",
  hostname: "localhost",
  search: "",
  pathname: "/app/",
};

const api = await import("../src/api.js");

test("syncLoginToExtension returns false safely when chrome.runtime is absent", async () => {
  const prevChrome = globalThis.chrome;
  delete globalThis.chrome;
  try {
    assert.equal(await api.syncLoginToExtension(), false);
  } finally {
    globalThis.chrome = prevChrome;
  }
});

test("syncLoginToExtension exchanges challenge for one-time code and sends it to the extension", async () => {
  const prevChrome = globalThis.chrome;
  const prevFetch = globalThis.fetch;
  const sent = [];
  const fetched = [];

  globalThis.chrome = {
    runtime: {
      sendMessage(extId, msg, cb) {
        sent.push({ extId, msg });
        if (msg.type === "WEB_AUTH_CHALLENGE") {
          cb({ ok: true, challenge: "a".repeat(43) });
        } else if (msg.type === "WEB_AUTH_CODE") {
          cb({ ok: true });
        } else {
          cb({ ok: false });
        }
      },
    },
  };
  globalThis.fetch = async (url, init) => {
    fetched.push({ url, init });
    return new Response(JSON.stringify({ code: "one_time_code_123" }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  };

  try {
    const ok = await api.syncLoginToExtension();
    assert.equal(ok, true);
    assert.equal(sent.length, 2);
    assert.equal(sent[0].extId, api.EXTENSION_ID);
    assert.deepEqual(sent[0].msg, { type: "WEB_AUTH_CHALLENGE" });
    assert.equal(fetched.length, 1);
    assert.ok(fetched[0].url.endsWith("/auth/extension/code"));
    assert.deepEqual(JSON.parse(fetched[0].init.body), { challenge: "a".repeat(43) });
    assert.deepEqual(sent[1].msg, { type: "WEB_AUTH_CODE", code: "one_time_code_123" });
  } finally {
    globalThis.chrome = prevChrome;
    globalThis.fetch = prevFetch;
  }
});

test("syncLogoutToExtension sends WEB_AUTH_LOGOUT to the extension", async () => {
  const prevChrome = globalThis.chrome;
  const sent = [];
  globalThis.chrome = {
    runtime: {
      sendMessage(extId, msg, cb) {
        sent.push({ extId, msg });
        cb({ ok: true, cleared: true });
      },
    },
  };
  try {
    await api.syncLogoutToExtension();
    assert.deepEqual(sent, [{ extId: api.EXTENSION_ID, msg: { type: "WEB_AUTH_LOGOUT" } }]);
  } finally {
    globalThis.chrome = prevChrome;
  }
});
