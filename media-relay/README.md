# FOLEX PLAY media relay

A small Cloudflare Worker that forwards MovieBox media requests while preserving HTTP Range requests and streaming the response body. It is intentionally not an open proxy.

## Deploy

1. Create a Cloudflare Worker named `folexplay-media-relay`.
2. Upload/deploy `worker.js` (or deploy this directory with Wrangler).
3. In Worker Settings → Variables and Secrets, add a secret named `RELAY_TOKEN` with a long random value.
4. Deploy, then test the Worker URL using the authenticated request below.

With Wrangler:

```sh
npx wrangler secret put RELAY_TOKEN
npx wrangler deploy
```

## Test

Use a currently valid signed media URL returned by the MovieBox playback endpoint. Do not paste that URL into public issues or logs.

```sh
curl -i -H "Authorization: Bearer YOUR_RELAY_TOKEN" \
  -H "Range: bytes=0-31" \
  "https://YOUR-WORKER.workers.dev/?url=URL_ENCODED_SIGNED_MEDIA_URL"
```

A successful test should return HTTP 206 and a `Content-Range` header, with 32 bytes of video data. HTTP 200 may be valid for a server that ignores Range, but the body must begin with an MP4 signature (often `ftyp` after the first four bytes).

## Security and limits

- Only HTTPS URLs on the explicit MovieBox media-host allowlist are accepted.
- The relay requires the private `RELAY_TOKEN` secret.
- Range is forwarded; response status and relevant media headers are preserved.
- Signed media URLs are never logged by this Worker.
- Cloudflare egress acceptance is not guaranteed. Test the actual CDN before connecting this relay to the production downloader.
- Worker plan request, CPU, and bandwidth constraints apply. This relay does not bypass provider limits.
