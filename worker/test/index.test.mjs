import test from "node:test";
import assert from "node:assert/strict";
import {
  jsonDumpsAscii,
  computePrsHash,
  compareVersion,
  selectLatestTag,
  formatState,
  evaluateDebounce,
  runTick,
} from "../src/index.mjs";

const DEBOUNCE_MS = 300_000; // 5 minutes
const MAX_WAIT_MS = 900_000; // 15 minutes

function makeMockKV(initial = null) {
  let value = initial === null ? null : JSON.stringify(initial);
  let writes = 0;
  return {
    get writes() {
      return writes;
    },
    get raw() {
      return value ? JSON.parse(value) : null;
    },
    async get(_key, type) {
      if (value === null) return null;
      return type === "json" ? JSON.parse(value) : value;
    },
    async put(_key, next) {
      writes += 1;
      value = next;
    },
  };
}

function makeEnv(overrides = {}) {
  return {
    STATE_KV: makeMockKV(),
    GITHUB_TOKEN: "test-token",
    UPSTREAM_REPO: "davdxpx/peanuts-native",
    UPSTREAM_BRANCH: "core-v2",
    TRACKER_REPO: "g0giberry/core-v2-tracker",
    TRACKER_WORKFLOW: "publish-tracker.yml",
    TRACKER_REF: "main",
    DEBOUNCE_SECONDS: "300",
    MAX_WAIT_SECONDS: "900",
    ...overrides,
  };
}

function makeFetch({
  tip = "abc123",
  pulls = [],
  tags = [{ ref: "refs/tags/core-0.1.6" }],
  lastRev = null,
  dispatchStatus = 204,
  onDispatch = null,
} = {}) {
  return async (url, init = {}) => {
    const u = String(url);
    if (u.includes("/git/ref/heads/")) {
      return new Response(JSON.stringify({ object: { sha: tip } }), { status: 200 });
    }
    if (u.includes("/pulls?")) {
      return new Response(JSON.stringify(pulls), { status: 200 });
    }
    if (u.includes("/git/matching-refs/tags/core-")) {
      return new Response(JSON.stringify(tags), { status: 200 });
    }
    if (u.includes("/contents/.last-rev")) {
      if (lastRev === null) {
        return new Response("not found", { status: 404 });
      }
      const b64 = Buffer.from(lastRev, "utf8").toString("base64");
      return new Response(JSON.stringify({ content: b64 }), { status: 200 });
    }
    if (u.includes("/actions/workflows/") && init.method === "POST") {
      if (onDispatch) onDispatch(u, init);
      return new Response(null, { status: dispatchStatus });
    }
    throw new Error(`Unexpected fetch URL: ${u}`);
  };
}

test("jsonDumpsAscii escapes non-ASCII and matches Python compact json.dumps", () => {
  const sample = [[12, "2026-12-22T00:00:00Z", "feat: A — B → C 🚀", false]];
  assert.equal(
    jsonDumpsAscii(sample),
    '[[12,"2026-12-22T00:00:00Z","feat: A \\u2014 B \\u2192 C \\ud83d\\ude80",false]]',
  );
});

test("computePrsHash matches Python SHA-256 prefix for unsorted PRs with unicode", async () => {
  const pulls = [
    {
      number: 42,
      updated_at: "2026-12-22T12:00:00Z",
      title: "Fix A — B → C 🚀",
      draft: true,
      head: { sha: "deadbeef1234" },
    },
    {
      number: 7,
      updated_at: "2026-12-21T08:30:00Z",
      title: "Simple PR",
      draft: false,
      head: {},
    },
  ];
  // Verified against:
  // python3 -c 'import hashlib,json; items=[[7,"2026-12-21T08:30:00Z","Simple PR",False],[42,"2026-12-22T12:00:00Z","Fix A \u2014 B \u2192 C \U0001f680",True,"deadbeef1234"]]; print(hashlib.sha256(json.dumps(items,separators=(",",":")).encode()).hexdigest()[:12])'
  assert.equal(await computePrsHash(pulls), "8a082886989f");
});

test("compareVersion and selectLatestTag match sort -V order", () => {
  assert.ok(compareVersion("core-0.1.9", "core-0.1.10") < 0);
  assert.ok(compareVersion("core-0.1.6", "core-0.1.6") === 0);
  assert.equal(
    selectLatestTag([
      { ref: "refs/tags/core-0.1.5" },
      { ref: "refs/tags/core-0.1.10" },
      { ref: "refs/tags/core-0.1.6" },
      { ref: "refs/tags/core-0.1.9" },
    ]),
    "core-0.1.10",
  );
  assert.equal(selectLatestTag([]), "");
});

test("formatState omits empty parts", () => {
  assert.equal(formatState("sha1", "hash1", "core-0.1.6"), "sha1 hash1 core-0.1.6");
  assert.equal(formatState("sha1", "", "core-0.1.6"), "sha1 core-0.1.6");
});

test("evaluateDebounce handles all state transitions", () => {
  const base = {
    lastDispatchedState: "s0",
    lastDispatchedAt: 0,
    pendingState: null,
    firstChangeAt: null,
    lastChangeAt: null,
  };

  // Unchanged steady state -> noop
  let res = evaluateDebounce(base, "s0", 60_000, DEBOUNCE_MS, MAX_WAIT_MS);
  assert.equal(res.action, "noop");
  assert.equal(res.reason, "unchanged");

  // First change -> write pending
  res = evaluateDebounce(base, "s1", 60_000, DEBOUNCE_MS, MAX_WAIT_MS);
  assert.equal(res.action, "write");
  assert.equal(res.reason, "debounce_started");
  assert.equal(res.nextState.pendingState, "s1");
  assert.equal(res.nextState.firstChangeAt, 60_000);
  assert.equal(res.nextState.lastChangeAt, 60_000);

  // Pending unchanged within 5m -> noop (0 KV writes)
  const pending1 = res.nextState;
  res = evaluateDebounce(pending1, "s1", 240_000, DEBOUNCE_MS, MAX_WAIT_MS);
  assert.equal(res.action, "noop");
  assert.equal(res.reason, "debouncing");

  // Second change arrives -> extend debounce, keep firstChangeAt
  res = evaluateDebounce(pending1, "s2", 240_000, DEBOUNCE_MS, MAX_WAIT_MS);
  assert.equal(res.action, "write");
  assert.equal(res.reason, "debounce_extended");
  assert.equal(res.nextState.pendingState, "s2");
  assert.equal(res.nextState.firstChangeAt, 60_000);
  assert.equal(res.nextState.lastChangeAt, 240_000);

  // Reverts back to published state before debounce fires -> clear pending
  const pending2 = res.nextState;
  res = evaluateDebounce(pending2, "s0", 300_000, DEBOUNCE_MS, MAX_WAIT_MS);
  assert.equal(res.action, "write");
  assert.equal(res.reason, "reverted_to_published");
  assert.equal(res.nextState.pendingState, null);
  assert.equal(res.nextState.firstChangeAt, null);

  // Quiet period >= 5m -> dispatch
  res = evaluateDebounce(pending2, "s2", 540_000, DEBOUNCE_MS, MAX_WAIT_MS);
  assert.equal(res.action, "dispatch");
  assert.equal(res.reason, "debounce_elapsed");
  assert.equal(res.nextState.lastDispatchedState, "s2");
  assert.equal(res.nextState.pendingState, null);

  // Continuous commits every 3m hit 15m max-wait cap -> dispatch
  let cur = evaluateDebounce(base, "c1", 0, DEBOUNCE_MS, MAX_WAIT_MS).nextState;
  cur = evaluateDebounce(cur, "c2", 180_000, DEBOUNCE_MS, MAX_WAIT_MS).nextState;
  cur = evaluateDebounce(cur, "c3", 360_000, DEBOUNCE_MS, MAX_WAIT_MS).nextState;
  cur = evaluateDebounce(cur, "c4", 540_000, DEBOUNCE_MS, MAX_WAIT_MS).nextState;
  cur = evaluateDebounce(cur, "c5", 720_000, DEBOUNCE_MS, MAX_WAIT_MS).nextState;
  res = evaluateDebounce(cur, "c6", 900_000, DEBOUNCE_MS, MAX_WAIT_MS);
  assert.equal(res.action, "dispatch");
  assert.equal(res.reason, "max_wait_reached");
  assert.equal(res.nextState.lastDispatchedState, "c6");
});

test("runTick skips cleanly when GITHUB_TOKEN is missing", async () => {
  const env = makeEnv({ GITHUB_TOKEN: "" });
  const res = await runTick(env, 1000, () => {
    throw new Error("should not fetch");
  });
  assert.equal(res.action, "missing_token");
  assert.equal(env.STATE_KV.writes, 0);
});

test("runTick seeds from .last-rev on cold start", async () => {
  const env = makeEnv();
  const emptyHash = await computePrsHash([]);
  const lastRev = `oldtip ${emptyHash} core-0.1.6`;
  const res = await runTick(
    env,
    10_000,
    makeFetch({ tip: "newtip", pulls: [], lastRev }),
  );
  assert.equal(res.action, "initialized_pending");
  assert.equal(env.STATE_KV.raw.lastDispatchedState, lastRev);
  assert.equal(env.STATE_KV.raw.pendingState, `newtip ${emptyHash} core-0.1.6`);
});

test("runTick skips dispatch when .last-rev already matches observedState", async () => {
  const emptyHash = await computePrsHash([]);
  const observed = `newtip ${emptyHash} core-0.1.6`;
  const env = makeEnv({
    STATE_KV: makeMockKV({
      lastDispatchedState: `oldtip ${emptyHash} core-0.1.6`,
      lastDispatchedAt: 0,
      pendingState: observed,
      firstChangeAt: 0,
      lastChangeAt: 0,
    }),
  });
  let dispatched = false;
  const res = await runTick(
    env,
    300_000,
    makeFetch({
      tip: "newtip",
      pulls: [],
      lastRev: observed,
      onDispatch: () => {
        dispatched = true;
      },
    }),
  );
  assert.equal(res.action, "already_published");
  assert.equal(dispatched, false);
  assert.equal(env.STATE_KV.raw.lastDispatchedState, observed);
  assert.equal(env.STATE_KV.raw.pendingState, null);
});

test("runTick preserves KV when dispatch fails with HTTP 500", async () => {
  const emptyHash = await computePrsHash([]);
  const initialState = {
    lastDispatchedState: `oldtip ${emptyHash} core-0.1.6`,
    lastDispatchedAt: 0,
    pendingState: `newtip ${emptyHash} core-0.1.6`,
    firstChangeAt: 0,
    lastChangeAt: 0,
  };
  const env = makeEnv({ STATE_KV: makeMockKV(initialState) });
  await assert.rejects(
    runTick(
      env,
      300_000,
      makeFetch({
        tip: "newtip",
        pulls: [],
        lastRev: initialState.lastDispatchedState,
        dispatchStatus: 500,
      }),
    ),
    /HTTP 500/,
  );
  assert.equal(env.STATE_KV.writes, 0);
  assert.deepEqual(env.STATE_KV.raw, initialState);
});

test("runTick dispatches workflow_dispatch with { ref: 'main' } and updates KV on success", async () => {
  const emptyHash = await computePrsHash([]);
  const observed = `newtip ${emptyHash} core-0.1.6`;
  const env = makeEnv({
    STATE_KV: makeMockKV({
      lastDispatchedState: `oldtip ${emptyHash} core-0.1.6`,
      lastDispatchedAt: 0,
      pendingState: observed,
      firstChangeAt: 0,
      lastChangeAt: 0,
    }),
  });
  let dispatchedBody = null;
  const res = await runTick(
    env,
    300_000,
    makeFetch({
      tip: "newtip",
      pulls: [],
      lastRev: `oldtip ${emptyHash} core-0.1.6`,
      dispatchStatus: 204,
      onDispatch: (_u, init) => {
        dispatchedBody = JSON.parse(init.body);
      },
    }),
  );
  assert.equal(res.action, "dispatched");
  assert.deepEqual(dispatchedBody, { ref: "main" });
  assert.equal(env.STATE_KV.raw.lastDispatchedState, observed);
  assert.equal(env.STATE_KV.raw.pendingState, null);
});
