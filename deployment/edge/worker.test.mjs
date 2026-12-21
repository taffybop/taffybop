// Offline contract checks. Run with node --test deployment/edge/worker.test.mjs
import { strict as assert } from "node:assert";
import { readFileSync } from "node:fs";
import test from "node:test";
import worker from "./worker.mjs";

const app = "https://app.taffybop.io";
const api = "https://taffybop-api-1061605672294.asia-south1.run.app";
const auth = "https://dev-8nu8gk8qaeu6cgug.jp.auth0.com/authorize?redirect_uri=";
const oauth = "__Host-taffybop_oauth=test";
const session = "__Host-taffybop_session=demo";

function intercept(t, reply) {
  return t.mock.method(globalThis, "fetch", async (url, init) => {
    if (reply instanceof Error) throw reply;
    return reply;
  }).mock;
}

test("publish only the application domain with invocation logs and previews off", () => {
  const cfg = JSON.parse(readFileSync(new URL("./wrangler.jsonc", import.meta.url), "utf8"));
  assert.deepEqual(cfg.routes, [{ pattern: "app.taffybop.io", custom_domain: true }]);
  assert.equal(cfg.main, "worker.mjs");
  for (const flag of [cfg.workers_dev, cfg.preview_urls, cfg.logpush, cfg.upload_source_maps,
    cfg.observability.enabled, cfg.observability.logs.enabled, cfg.observability.logs.persist,
    cfg.observability.logs.invocation_logs, cfg.observability.traces.enabled]) assert.equal(flag, false);
});

test("reject other hosts, protocols, tunnels and ambiguous paths locally", async t => {
  const stub = intercept(t, new Error());
  for (const [url, init, status] of [
    ["http://app.taffybop.io/auth/callback?code=ignored", {}, 421], [app + ":9443/", {}, 421],
    ["https://taffybop.io/", {}, 421], [app + ".invalid/", {}, 421],
    [app, { headers: { Host: "another.example" } }, 421],
    [app + "//other.invalid", {}, 400], [app, { headers: { Upgrade: "websocket" } }, 400],
    [app, { method: "PUT" }, 405],
  ]) {
    const res = await worker.fetch(new Request(url, init));
    assert.equal(res.status, status);
    assert.equal(res.headers.get("cache-control"), "no-store");
  }
  assert.equal(stub.callCount(), 0);
});

test("upgrade a bare public address and link to the public privacy page without leaking queries", async t => {
  const stub = intercept(t, new Error());
  const upgrade = await worker.fetch(new Request("http://app.taffybop.io/"));
  assert.equal(upgrade.status, 308);
  assert.equal(upgrade.headers.get("location"), app + "/");
  const privacy = await worker.fetch(new Request(app + "/privacy?never=forward"));
  assert.equal(privacy.headers.get("location"), "https://taffybop.io/privacy/");
  assert.equal(privacy.headers.get("referrer-policy"), "no-referrer");
  assert.equal(stub.callCount(), 0);
});

test("one byte-exact multipart request to the managed origin with no forwarding metadata", async t => {
  const bytes = Uint8Array.from([0, 255, 37, 80, 68, 70, 10, 13]);
  const kind = "multipart/form-data; boundary=fixture";
  const req = new Request(app + "/v2/documents", {
    method: "POST", body: bytes, headers: {
      host: "app.taffybop.io:443", origin: app, cookie: "other=ignored; " + session + "; " + oauth,
      "content-type": kind, "sec-fetch-mode": "cors", "sec-fetch-site": "same-origin",
      "x-forwarded-host": "invalid.example", forwarded: "proto=http", "x-forwarded-proto": "http",
      "x-forwarded-for": "192.0.2.1", "x-forwarded-user": "someone", "x-serverless-authorization": "discard",
      "x-taffybop-route": "other.example",
      "cf-connecting-ip": "192.0.2.2", "idempotency-key": "fixture", referer: "https://ignored.invalid/",
    },
  });
  const stub = intercept(t, new Response("saved", { status: 201 }));
  const res = await worker.fetch(req);
  assert.equal(res.status, 201);
  assert.equal(stub.callCount(), 1);
  const [url, init] = stub.calls[0].arguments;
  assert.equal(url, api + "/v2/documents");
  assert.equal(init.method, "POST");
  assert.equal(init.redirect, "manual");
  assert.equal(init.cache, "no-store");
  assert.deepEqual(Object.fromEntries(init.headers), {
    "x-taffybop-route": "app.taffybop.io",
    "content-type": kind, origin: app, cookie: session + "; " + oauth,
    "sec-fetch-mode": "cors", "sec-fetch-site": "same-origin", "idempotency-key": "fixture",
  });
  assert.equal(init.body, req.body);
  assert.deepEqual(new Uint8Array(await new Response(init.body).arrayBuffer()), bytes);
});

test("no synthesized or rewritten Origin on rejected writes", async t => {
  const stub = intercept(t, new Response(null, { status: 403 }));
  for (const origin of [null, "https://taffybop.io", "null", "https://third.invalid"]) {
    const headers = { "sec-fetch-site": "cross-site" };
    if (origin !== null) headers.origin = origin;
    const r = await worker.fetch(new Request(app + "/v2/documents/example", { method: "DELETE", headers }));
    const [, init] = stub.calls.at(-1).arguments;
    assert.equal(r.status, 403);
    assert.equal(init.headers.get("origin"), origin);
    assert.equal(init.headers.get("sec-fetch-site"), "cross-site");
  }
});

test("the login redirect goes to the browser with the custom-domain callback", async t => {
  const location = auth + encodeURIComponent(app + "/auth/callback") + "&state=fixture";
  const stub = intercept(t, new Response(null, { status: 302, headers: { location } }));
  const r = await worker.fetch(new Request(app + "/auth/login/google"));
  assert.equal(stub.callCount(), 1);
  assert.equal(stub.calls[0].arguments[1].redirect, "manual");
  assert.equal(r.status, 302);
  assert.equal(r.headers.get("location"), location);
});

for (const location of [
  "https://other.jp.auth0.com/authorize?redirect_uri=" + encodeURIComponent(app + "/auth/callback"),
  auth + encodeURIComponent(api + "/auth/callback"), "//elsewhere.invalid/",
  auth + encodeURIComponent(app + "/auth/callback") + "&redirect_uri=x",
]) {
  test("reject an unexpected login destination " + location, async t => {
    const stub = intercept(t, new Response(null, { status: 302, headers: { location } }));
    const r = await worker.fetch(new Request(app + "/auth/login/email"));
    assert.equal(stub.callCount(), 1);
    assert.equal(r.status, 502);
    assert.equal(r.headers.has("location"), false);
  });
}

test("OAuth callback keeps raw duplicate parameters, both host cookies and the local redirect", async t => {
  const path = "/auth/callback?code=a%2Fb%3Dc%2Bd&state=x+y&state=duplicate&iss=https%3A%2F%2Fexample.jp.auth0.com%2F";
  const cookies = [session + "; HttpOnly; Path=/; SameSite=Lax; Secure",
    oauth + "; expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/; Secure; HttpOnly"];
  const headers = new Headers({ location: "/documents" });
  for (const cookie of cookies) headers.append("Set-Cookie", cookie);
  const stub = intercept(t, new Response(null, { status: 303, headers }));
  const r = await worker.fetch(new Request(app + path, { headers: { cookie: oauth } }));
  const [url, init] = stub.calls[0].arguments;
  assert.equal(url, api + path);
  assert.equal(init.headers.get("cookie"), oauth);
  assert.equal(r.headers.get("referrer-policy"), "no-referrer");
  assert.equal(r.headers.get("location"), "/documents");
  assert.deepEqual(r.headers.getSetCookie(), cookies);
});

test("stream partial binary downloads and preserve integrity and evidence headers without caching", async t => {
  const bytes = Uint8Array.from([0, 255, 128, 42]);
  const headers = {
    "content-disposition": "attachment; filename=sample.pdf", "content-type": "application/pdf",
    "content-range": "bytes 0-3/100", "x-taffybop-evidence": "original", etag: '"test"',
  };
  const stub = intercept(t, new Response(bytes, {
    status: 206, headers: { ...headers, "cache-control": "public, max-age=3600" },
  }));
  const incoming = { authorization: "Bearer example", range: "bytes=0-3", "if-none-match": '"prior"' };
  const r = await worker.fetch(new Request(app + "/v2/documents/example/original", { headers: incoming }));
  assert.deepEqual(Object.fromEntries(stub.calls[0].arguments[1].headers), {
    ...incoming, "x-taffybop-route": "app.taffybop.io",
  });
  assert.equal(r.status, 206);
  for (const [key, value] of Object.entries(headers)) assert.equal(r.headers.get(key), value);
  for (const key of ["cache-control", "cdn-cache-control", "cloudflare-cdn-cache-control"]) {
    assert.match(r.headers.get(key), /no-store/);
  }
  assert.deepEqual(new Uint8Array(await r.arrayBuffer()), bytes);
});

test("transport failure cannot cause another submission or leak diagnostics", async t => {
  const stub = intercept(t, new Error("synthetic private value"));
  const r = await worker.fetch(new Request(app + "/v2/extractions", { method: "POST", body: "{}" }));
  assert.equal(stub.callCount(), 1);
  assert.equal(r.status, 502);
  assert.equal(await r.text(), "");
});
