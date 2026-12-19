// The browser origin and Cloud Run transport address have separate roles.
// Never derive the upstream, Host or login callback from forwarding headers.
const APP = "https://app.taffybop.io";
const UPSTREAM = "https://taffybop-api-1061605672294.asia-south1.run.app";
const METHODS = new Set(["GET", "HEAD", "POST", "DELETE"]);
const LOGIN = new Set(["/auth/login", "/auth/login/google", "/auth/login/email", "/auth/signup/email"]);

function upstreamHeaders(source) {
  const headers = new Headers({ "x-taffybop-route": "app.taffybop.io" });
  // Match CloudIngress. The runtime supplies Host and body framing. In
  // particular, never synthesize Origin for a caller missing CSRF evidence.
  for (const key of [
    "accept", "authorization", "content-type", "idempotency-key", "if-modified-since",
    "if-none-match", "origin", "range", "sec-fetch-mode", "sec-fetch-site",
  ]) {
    if (source.has(key)) headers.set(key, source.get(key));
  }
  // Do not forward registrar, parent-domain or Cloudflare cookies to the API.
  const cookies = (source.get("cookie") || "").split(";")
    .map(part => part.trim())
    .filter(part => /^__Host-taffybop_(oauth|session)=/.test(part));
  if (cookies.length) headers.set("cookie", cookies.join("; "));
  return headers;
}

function validRedirect(location, source, method) {
  const target = new URL(location, source);
  if (target.username || target.password) return false;
  if (target.origin === APP) return true;
  // Only a login navigation can leave the app. Fail closed if the backend
  // still directs Auth0 to the old run.app callback (a different cookie jar).
  const callbacks = target.searchParams.getAll("redirect_uri");
  return method === "GET" && LOGIN.has(source.pathname)
    && target.origin === "https://dev-8nu8gk8qaeu6cgug.jp.auth0.com"
    && target.pathname === "/authorize" && callbacks.length === 1
    && callbacks[0] === APP + "/auth/callback";
}

function failure(status) {
  return new Response(null, {
    status,
    headers: { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" },
  });
}

export default {
  async fetch(request) {
    try {
      const source = new URL(request.url);
      const host = request.headers.get("host");
      const read = request.method === "GET" || request.method === "HEAD";
      if (read && request.url === "http://app.taffybop.io/" &&
          (!host || host.toLowerCase() === "app.taffybop.io")) {
        return Response.redirect(APP + "/", 308);
      }
      if (source.origin !== APP || source.username || source.password ||
          (host !== null && !/^app\.taffybop\.io(?::443)?$/i.test(host))) return failure(421);
      if (!METHODS.has(request.method)) return failure(405);
      if (request.headers.has("upgrade") || source.pathname.startsWith("//")) return failure(400);
      if (read && ["/privacy", "/privacy/"].includes(source.pathname)) {
        return new Response(null, { status: 302, headers: {
          "Location": "https://taffybop.io/privacy/", "Cache-Control": "no-store",
          "Referrer-Policy": "no-referrer",
        } });
      }

      const target = new URL(UPSTREAM);
      target.pathname = source.pathname;
      target.search = source.search;
      // Single streaming request. Never replay a POST, follow an IdP redirect,
      // or serialize a query, credential or document into diagnostics.
      const upstream = await fetch(target.href, {
        method: request.method,
        headers: upstreamHeaders(request.headers),
        body: request.body,
        redirect: "manual",
        cache: "no-store",
      });
      const location = upstream.headers.get("location");
      if (location && !validRedirect(location, source, request.method)) return failure(502);

      // Pass the Response as the initializer so independent Set-Cookie headers
      // survive, including an OAuth cookie deletion and a fresh session cookie.
      const response = new Response(upstream.body, upstream);
      response.headers.set("Cache-Control", "private, no-store");
      response.headers.set("CDN-Cache-Control", "no-store");
      response.headers.set("Cloudflare-CDN-Cache-Control", "no-store");
      response.headers.set("Referrer-Policy", "no-referrer");
      return response;
    } catch {
      return failure(502);
    }
  },
};
