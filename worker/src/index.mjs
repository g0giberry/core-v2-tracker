// Zero-dependency Cloudflare Worker that polls davdxpx/peanuts-native (core-v2)
// every minute, applies a 5-minute trailing debounce (15-minute max-wait cap),
// and triggers workflow_dispatch on g0giberry/core-v2-tracker.

const STATE_KEY = "watcher_state";
const USER_AGENT = "core-v2-tracker-watcher";
const GITHUB_API_BASE = "https://api.github.com";

/**
 * Matches Python's json.dumps(value, separators=(",", ":")) byte-for-byte,
 * escaping all non-ASCII UTF-16 code units as lowercase \uXXXX.
 */
export function jsonDumpsAscii(value) {
  return JSON.stringify(value).replace(
    /[\u007f-\uffff]/g,
    (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"),
  );
}

/**
 * Computes the same 12-char SHA-256 prefix as publish-tracker.yml.
 */
export async function computePrsHash(pulls) {
  const items = pulls.map((p) => {
    const row = [p.number, p.updated_at, p.title, Boolean(p.draft)];
    const sha = (p.head && p.head.sha) || "";
    if (sha) {
      row.push(sha);
    }
    return row;
  });
  items.sort((a, b) => a[0] - b[0]);
  const encoded = new TextEncoder().encode(jsonDumpsAscii(items));
  const digest = await crypto.subtle.digest("SHA-256", encoded);
  const hex = Array.from(new Uint8Array(digest), (b) =>
    b.toString(16).padStart(2, "0"),
  ).join("");
  return hex.slice(0, 12);
}

/**
 * Natural version comparison matching GNU `sort -V`.
 */
export function compareVersion(a, b) {
  const partsA = a.match(/(\d+|\D+)/g) || [];
  const partsB = b.match(/(\d+|\D+)/g) || [];
  const len = Math.max(partsA.length, partsB.length);
  for (let i = 0; i < len; i++) {
    if (i >= partsA.length) return -1;
    if (i >= partsB.length) return 1;
    const ta = partsA[i];
    const tb = partsB[i];
    if (ta === tb) continue;
    const numA = /^\d+$/.test(ta);
    const numB = /^\d+$/.test(tb);
    if (numA && numB) {
      const ba = BigInt(ta);
      const bb = BigInt(tb);
      if (ba !== bb) return ba < bb ? -1 : 1;
      if (ta.length !== tb.length) return ta.length - tb.length;
    } else if (ta < tb) {
      return -1;
    } else {
      return 1;
    }
  }
  return 0;
}

/**
 * Selects the highest version tag from GitHub matching-refs response items.
 */
export function selectLatestTag(refs) {
  if (!Array.isArray(refs) || refs.length === 0) return "";
  const tags = refs
    .map((r) => (r && typeof r.ref === "string" ? r.ref.replace(/^refs\/tags\//, "") : ""))
    .filter(Boolean);
  if (tags.length === 0) return "";
  tags.sort(compareVersion);
  return tags[tags.length - 1];
}

/**
 * Formats the combined state string matching publish-tracker.yml's .last-rev.
 */
export function formatState(tip, prsHash, latestTag) {
  return [tip, prsHash, latestTag].filter(Boolean).join(" ");
}

/**
 * Pure debounce state machine.
 * Returns { action: "noop" | "write" | "dispatch", nextState, reason }.
 */
export function evaluateDebounce(prevState, observedState, nowMs, debounceMs, maxWaitMs) {
  if (observedState === prevState.lastDispatchedState) {
    if (prevState.pendingState === null || prevState.pendingState === undefined) {
      return { action: "noop", nextState: prevState, reason: "unchanged" };
    }
    return {
      action: "write",
      nextState: {
        lastDispatchedState: prevState.lastDispatchedState,
        lastDispatchedAt: prevState.lastDispatchedAt ?? null,
        pendingState: null,
        firstChangeAt: null,
        lastChangeAt: null,
      },
      reason: "reverted_to_published",
    };
  }

  if (observedState !== prevState.pendingState) {
    const firstChangeAt = prevState.firstChangeAt ?? nowMs;
    const lastChangeAt = nowMs;
    if (nowMs - firstChangeAt >= maxWaitMs) {
      return {
        action: "dispatch",
        nextState: {
          lastDispatchedState: observedState,
          lastDispatchedAt: nowMs,
          pendingState: null,
          firstChangeAt: null,
          lastChangeAt: null,
        },
        reason: "max_wait_reached",
      };
    }
    return {
      action: "write",
      nextState: {
        lastDispatchedState: prevState.lastDispatchedState,
        lastDispatchedAt: prevState.lastDispatchedAt ?? null,
        pendingState: observedState,
        firstChangeAt,
        lastChangeAt,
      },
      reason: prevState.pendingState ? "debounce_extended" : "debounce_started",
    };
  }

  const quietMs = nowMs - prevState.lastChangeAt;
  const totalWaitMs = nowMs - prevState.firstChangeAt;
  if (quietMs >= debounceMs || totalWaitMs >= maxWaitMs) {
    return {
      action: "dispatch",
      nextState: {
        lastDispatchedState: observedState,
        lastDispatchedAt: nowMs,
        pendingState: null,
        firstChangeAt: null,
        lastChangeAt: null,
      },
      reason: quietMs >= debounceMs ? "debounce_elapsed" : "max_wait_reached",
    };
  }

  return { action: "noop", nextState: prevState, reason: "debouncing" };
}

function githubHeaders(token) {
  return {
    Accept: "application/vnd.github+json",
    "User-Agent": USER_AGENT,
    Authorization: `Bearer ${token}`,
  };
}

/**
 * Fetches upstream branch tip, open PRs hash, and latest core-* tag in parallel.
 */
export async function fetchUpstreamState(env, fetchImpl = fetch) {
  const headers = githubHeaders(env.GITHUB_TOKEN);
  const repo = env.UPSTREAM_REPO;
  const branch = env.UPSTREAM_BRANCH;

  const [refResp, prsResp, tagsResp] = await Promise.all([
    fetchImpl(`${GITHUB_API_BASE}/repos/${repo}/git/ref/heads/${branch}`, { headers }),
    fetchImpl(
      `${GITHUB_API_BASE}/repos/${repo}/pulls?state=open&sort=updated&direction=desc&per_page=30`,
      { headers },
    ),
    fetchImpl(`${GITHUB_API_BASE}/repos/${repo}/git/matching-refs/tags/core-`, { headers }),
  ]);

  if (!refResp.ok) {
    throw new Error(`Failed to fetch ref ${branch}: HTTP ${refResp.status}`);
  }
  if (!prsResp.ok) {
    throw new Error(`Failed to fetch open PRs: HTTP ${prsResp.status}`);
  }
  if (!tagsResp.ok && tagsResp.status !== 404) {
    throw new Error(`Failed to fetch core-* tags: HTTP ${tagsResp.status}`);
  }

  const refJson = await refResp.json();
  const prsJson = await prsResp.json();
  const tagsJson = tagsResp.status === 404 ? [] : await tagsResp.json();

  const tip = refJson && refJson.object && refJson.object.sha;
  if (!tip) {
    throw new Error("Missing object.sha in ref response");
  }
  const prsHash = await computePrsHash(Array.isArray(prsJson) ? prsJson : []);
  const latestTag = selectLatestTag(tagsJson);
  return formatState(tip, prsHash, latestTag);
}

/**
 * Reads .last-rev from the tracker repo. Returns null on failure.
 */
export async function fetchLastRev(env, fetchImpl = fetch) {
  const headers = githubHeaders(env.GITHUB_TOKEN);
  const url = `${GITHUB_API_BASE}/repos/${env.TRACKER_REPO}/contents/.last-rev?ref=${env.TRACKER_REF}`;
  try {
    const resp = await fetchImpl(url, { headers });
    if (!resp.ok) return null;
    const data = await resp.json();
    if (!data || typeof data.content !== "string") return null;
    const decoded = atob(data.content.replace(/\s+/g, ""));
    return decoded.trim() || null;
  } catch {
    return null;
  }
}

/**
 * Triggers workflow_dispatch on the tracker repo without extra inputs.
 */
export async function dispatchPublish(env, fetchImpl = fetch) {
  const url = `${GITHUB_API_BASE}/repos/${env.TRACKER_REPO}/actions/workflows/${env.TRACKER_WORKFLOW}/dispatches`;
  const resp = await fetchImpl(url, {
    method: "POST",
    headers: {
      ...githubHeaders(env.GITHUB_TOKEN),
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: env.TRACKER_REF }),
  });
  if (!resp.ok) {
    throw new Error(`Failed to dispatch workflow: HTTP ${resp.status}`);
  }
}

/**
 * Runs one scheduled poll + debounce tick.
 */
export async function runTick(env, nowMs = Date.now(), fetchImpl = fetch) {
  if (!env.GITHUB_TOKEN) {
    console.log(
      JSON.stringify({
        level: "warn",
        event: "missing_token",
        message: "GITHUB_TOKEN secret is not configured; skipping tick",
      }),
    );
    return { action: "missing_token" };
  }

  const prevState = await env.STATE_KV.get(STATE_KEY, "json");
  const observedState = await fetchUpstreamState(env, fetchImpl);
  const debounceMs = Number(env.DEBOUNCE_SECONDS || 300) * 1000;
  const maxWaitMs = Number(env.MAX_WAIT_SECONDS || 900) * 1000;

  if (prevState === null) {
    const lastRev = await fetchLastRev(env, fetchImpl);
    const seeded = lastRev || observedState;
    if (observedState === seeded) {
      const nextState = {
        lastDispatchedState: seeded,
        lastDispatchedAt: nowMs,
        pendingState: null,
        firstChangeAt: null,
        lastChangeAt: null,
      };
      await env.STATE_KV.put(STATE_KEY, JSON.stringify(nextState));
      console.log(JSON.stringify({ event: "initialized", state: seeded }));
      return { action: "initialized", state: seeded };
    }
    const nextState = {
      lastDispatchedState: seeded,
      lastDispatchedAt: null,
      pendingState: observedState,
      firstChangeAt: nowMs,
      lastChangeAt: nowMs,
    };
    await env.STATE_KV.put(STATE_KEY, JSON.stringify(nextState));
    console.log(
      JSON.stringify({ event: "initialized_pending", seeded, observedState }),
    );
    return { action: "initialized_pending", seeded, observedState };
  }

  const decision = evaluateDebounce(
    prevState,
    observedState,
    nowMs,
    debounceMs,
    maxWaitMs,
  );

  if (decision.action === "noop") {
    console.log(JSON.stringify({ event: decision.reason, observedState }));
    return decision;
  }

  if (decision.action === "write") {
    await env.STATE_KV.put(STATE_KEY, JSON.stringify(decision.nextState));
    console.log(
      JSON.stringify({
        event: decision.reason,
        observedState,
        firstChangeAt: decision.nextState.firstChangeAt,
        lastChangeAt: decision.nextState.lastChangeAt,
      }),
    );
    return decision;
  }

  // action === "dispatch"
  const liveLastRev = await fetchLastRev(env, fetchImpl);
  if (liveLastRev === observedState) {
    await env.STATE_KV.put(STATE_KEY, JSON.stringify(decision.nextState));
    console.log(JSON.stringify({ event: "already_published", observedState }));
    return { action: "already_published", observedState };
  }

  await dispatchPublish(env, fetchImpl);
  await env.STATE_KV.put(STATE_KEY, JSON.stringify(decision.nextState));
  console.log(
    JSON.stringify({
      event: "dispatched",
      reason: decision.reason,
      observedState,
    }),
  );
  return { action: "dispatched", reason: decision.reason, observedState };
}

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(
      runTick(env, controller.scheduledTime || Date.now()).catch((err) => {
        console.error(
          JSON.stringify({
            event: "tick_error",
            error: err instanceof Error ? err.message : String(err),
          }),
        );
      }),
    );
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      return Response.json({
        ok: true,
        worker: "core-v2-tracker-watcher",
        hasToken: Boolean(env.GITHUB_TOKEN),
      });
    }
    return Response.json({ ok: false, error: "not_found" }, { status: 404 });
  },
};
