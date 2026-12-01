const ALLOWED_HOSTS = new Set([
  "bcdnxw.hakunaymatata.com",
  "bcdn.hakunaymatata.com",
  "pbcdnw.aoneroom.com",
  "cacdn.hakunaymatata.com",
]);

const UPSTREAM_HEADERS = {
  "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
  "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.8",
  "Accept-Language": "en-US,en;q=0.9",
  "Referer": "https://moviebox.ph/",
  "Origin": "https://moviebox.ph",
};

function safeTarget(raw) {
  let url;
  try { url = new URL(raw); } catch { return null; }
  if (url.protocol !== "https:" || !ALLOWED_HOSTS.has(url.hostname)) return null;
  if (url.username || url.password || url.port) return null;
  return url;
}

function copyResponseHeaders(source) {
  const headers = new Headers();
  for (const name of [
    "content-type", "content-length", "content-range",
    "accept-ranges", "last-modified", "etag", "cache-control",
  ]) {
    const value = source.headers.get(name);
    if (value) headers.set(name, value);
  }
  headers.set("Cache-Control", "no-store");
  headers.set("Access-Control-Allow-Origin", "*");
  headers.set("Access-Control-Expose-Headers",
    "Content-Length, Content-Range, Accept-Ranges, Content-Type");
  return headers;
}

export default {
  async fetch(request, env) {
    const cors = {
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
      "Access-Control-Allow-Headers": "Authorization, Range, Content-Type",
      "Access-Control-Max-Age": "86400",
    };
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers: cors });
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed", { status: 405, headers: cors });
    }
    const secret = env.RELAY_TOKEN;
    const supplied = request.headers.get("Authorization") || "";
    if (!secret || supplied !== `Bearer ${secret}`) {
      return new Response("Unauthorized", { status: 401, headers: cors });
    }

    const target = safeTarget(new URL(request.url).searchParams.get("url") || "");
    if (!target) return new Response("Unsupported media host", { status: 400, headers: cors });

    const headers = new Headers(UPSTREAM_HEADERS);
    const range = request.headers.get("Range");
    if (range) headers.set("Range", range);

    let upstream;
    let current = target;
    for (let hop = 0; hop <= 3; hop++) {
      upstream = await fetch(current.toString(), {
        method: request.method,
        headers,
        redirect: "manual",
      });
      if (![301, 302, 303, 307, 308].includes(upstream.status)) break;
      const location = upstream.headers.get("Location");
      if (!location || hop === 3) {
        return new Response("Upstream redirect limit reached", { status: 502, headers: cors });
      }
      const next = safeTarget(new URL(location, current).toString());
      if (!next) return new Response("Redirect to unsupported media host", { status: 502, headers: cors });
      current = next;
    }

    const responseHeaders = copyResponseHeaders(upstream.headers);
    for (const [key, value] of Object.entries(cors)) responseHeaders.set(key, value);
    return new Response(request.method === "HEAD" ? null : upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    });
  },
};
