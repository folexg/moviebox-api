"""MovieBox H5 web API client used by the download worker."""
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

import httpx

API_BASE = "https://h5-api.aoneroom.com/wefeed-h5api-bff"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/148.0.0.0 Safari/537.36")
HOST = "moviebox.ph"
BASE_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://moviebox.ph/",
    "Origin": "https://moviebox.ph",
    "X-Request-Lang": "en",
    "Accept": "application/json",
    "Content-Type": "application/json",
}
PLAYER_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json",
    "Accept-Language": "en-US,en;q=0.9",
    "X-Client-Info": '{"timezone":"Africa/Lagos"}',
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}


def _token_from_response(response: httpx.Response) -> str:
    raw = response.headers.get("x-user")
    if raw:
        try:
            token = json.loads(raw).get("token")
            if token:
                return token
        except (ValueError, AttributeError):
            pass
    match = re.search(r"token=([^;]+)", response.headers.get("set-cookie", ""))
    return match.group(1) if match else ""


async def _fresh_token(client: httpx.AsyncClient) -> str:
    # Use a separate clean session: stale cookies and browser fetch headers
    # can prevent the upstream from issuing a fresh x-user guest token.
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as clean:
        response = await clean.get(
            f"{API_BASE}/home?host={HOST}",
            headers={"User-Agent": UA, "Referer": "https://moviebox.ph/"},
        )
    if response.status_code != 200:
        raise RuntimeError(f"MovieBox guest-token request failed: HTTP {response.status_code}")
    token = _token_from_response(response)
    if not token:
        raise RuntimeError("MovieBox did not issue a guest token (missing x-user header)")
    return token


async def _api_get(client, path, token):
    response = await client.get(
        f"{API_BASE}{path}",
        headers={**BASE_HEADERS, "Authorization": f"Bearer {token}"},
    )
    if response.status_code in (400, 401):
        body = response.text.lower()
        if "invalid token" in body or response.status_code == 401:
            token = await _fresh_token(client)
            response = await client.get(
                f"{API_BASE}{path}",
                headers={**BASE_HEADERS, "Authorization": f"Bearer {token}"},
            )
    if response.status_code != 200:
        raise RuntimeError(f"MovieBox API request failed: HTTP {response.status_code}: {response.text[:300]}")
    return response.json(), token


async def probe_h5(title: str) -> dict:
    async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
        token = await _fresh_token(client)
        response = await client.post(
            f"{API_BASE}/subject/search?host={HOST}",
            headers={**BASE_HEADERS, "Authorization": f"Bearer {token}"},
            json={"keyword": title, "page": 1, "perPage": 5},
        )
        if response.status_code != 200:
            raise RuntimeError(f"MovieBox search failed: HTTP {response.status_code}: {response.text[:300]}")
        data = response.json().get("data") or {}
        items = data.get("items") or data.get("list") or []
        return {
            "guest_token": "acquired",
            "search_status": "ok",
            "result_count": len(items),
            "results": [
                {"title": item.get("title"), "year": item.get("releaseDate"),
                 "subject_id": item.get("subjectId"), "detail_path": item.get("detailPath")}
                for item in items[:5]
            ],
        }


async def download_title(title: str, year: int, quality: str, subject_type: str,
                         season: int, episode: int, download_dir: str) -> dict:
    timeout = httpx.Timeout(180, connect=20)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        token = await _fresh_token(client)
        search_response = await client.post(
            f"{API_BASE}/subject/search?host={HOST}",
            headers={**BASE_HEADERS, "Authorization": f"Bearer {token}"},
            json={"keyword": title, "page": 1, "perPage": 20},
        )
        if search_response.status_code != 200:
            raise RuntimeError(f"MovieBox search failed: HTTP {search_response.status_code}: {search_response.text[:300]}")
        search_data = search_response.json().get("data") or {}
        items = search_data.get("items") or search_data.get("list") or []
        if year:
            exact = [x for x in items if str(x.get("releaseDate") or x.get("year") or "").startswith(str(year))]
            if exact:
                items = exact
        if not items:
            raise RuntimeError(f'MovieBox could not find "{title}"')
        item = items[0]
        subject_id = str(item.get("subjectId") or "")
        detail_path = str(item.get("detailPath") or "")
        if not subject_id or not detail_path:
            raise RuntimeError("MovieBox search result is missing playback identifiers")

        domain_data, token = await _api_get(client, f"/media-player/get-domain?host={HOST}", token)
        player_domain = str(domain_data.get("data") or "https://netfilm.world").rstrip("/")
        se = season if subject_type == "tv_series" else 0
        ep = episode if subject_type == "tv_series" else 0
        referer = (
            f"{player_domain}/spa/videoPlayPage/movies/{detail_path}"
            f"?id={subject_id}&type=/movie/detail&detailSe={se}&detailEp={ep}&lang=en"
        )
        play_path = (
            f"/subject/play?subjectId={quote(subject_id)}&se={se}&ep={ep}"
            f"&detailPath={quote(detail_path, safe='')}&host={HOST}"
        )
        play_response = await client.get(
            f"{API_BASE}{play_path}",
            headers={
                **PLAYER_HEADERS,
                "Referer": referer,
                "Authorization": f"Bearer {token}",
            },
        )
        if play_response.status_code in (400, 401):
            token = await _fresh_token(client)
            play_response = await client.get(
                f"{API_BASE}{play_path}",
                headers={
                    **PLAYER_HEADERS,
                    "Referer": referer,
                    "Authorization": f"Bearer {token}",
                },
            )
        if play_response.status_code != 200:
            raise RuntimeError(f"MovieBox playback request failed: HTTP {play_response.status_code}: {play_response.text[:300]}")
        play_data = play_response.json()
        media = play_data.get("data") or {}
        if not media.get("hasResource"):
            raise RuntimeError("MovieBox found the title, but no playable resource is available for that episode")
        streams = media.get("streams") or []
        if not streams:
            raise RuntimeError("MovieBox returned no downloadable MP4 streams")
        def resolution(source):
            try:
                return int(source.get("resolutions") or 0)
            except (TypeError, ValueError):
                return 0
        wanted = 2160 if quality.lower() in ("4k", "2160p", "4k hdr") else int(re.search(r"\d+", quality).group()) if re.search(r"\d+", quality) else 1080
        ranked = sorted(streams, key=resolution, reverse=True)
        source = next((s for s in ranked if resolution(s) <= wanted), None) or ranked[0]
        stream_url = source.get("url")
        if not stream_url:
            raise RuntimeError("Selected MovieBox stream has no URL")

        target_dir = Path(download_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9._ -]+", "", title).strip(" .") or "movie"
        suffix = ".mp4"
        output = target_dir / f"{safe_name}{f' S{season:02d}E{episode:02d}' if subject_type == 'tv_series' else ''}{suffix}"
        # Prefer the separately hosted relay when configured. Keep direct
        # CDN access as the default until the relay has passed a real byte test.
        relay_url = os.getenv("MEDIA_RELAY_URL", "").strip()
        relay_token = os.getenv("MEDIA_RELAY_TOKEN", "").strip()
        if relay_url and relay_token:
            request_url = relay_url.rstrip("/") + "/"
            request_headers = {"Authorization": f"Bearer {relay_token}"}
            request_params = {"url": stream_url}
        else:
            request_url = stream_url
            request_headers = {
                "User-Agent": (
                    "com.community.oneroom/50020044 (Linux; U; Android 13; en_US; "
                    "23078RKD5C; Build/TQ2A.230405.003; Cronet/135.0.7012.3)"
                ),
                "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.8",
                "Referer": referer,
                "Origin": player_domain,
            }
            request_params = None

        # The CDN has returned HTTP 426 to the HTTP/1.1 downloader. Negotiate
        # HTTP/2 via ALPN for the media transfer; httpx falls back to HTTP/1.1
        # automatically when the upstream does not advertise HTTP/2.
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=True, http2=True
        ) as media_client:
            async with media_client.stream(
                "GET", request_url, headers=request_headers, params=request_params
            ) as video:
                if video.status_code != 200:
                    error_body = (await video.aread()).decode("utf-8", errors="replace")[:500]
                    upgrade = video.headers.get("upgrade", "")
                    content_type = video.headers.get("content-type", "")
                    server = video.headers.get("server", "")
                    # Report only hostnames and protocol metadata, never signed URLs.
                    try:
                        requested_host = httpx.URL(stream_url).host
                        final_host = video.url.host
                    except Exception:
                        requested_host = final_host = "unknown"
                    raise RuntimeError(
                        f"MovieBox video server returned HTTP {video.status_code}; "
                        f"requested_host={requested_host!r}; final_host={final_host!r}; "
                        f"http_version={video.http_version!r}; upgrade={upgrade!r}; "
                        f"content_type={content_type!r}; server={server!r}; "
                        f"body={error_body!r}"
                    )
                content_length = int(video.headers.get("content-length") or 0)
                written = 0
                with output.open("wb") as handle:
                    async for chunk in video.aiter_bytes(1024 * 1024):
                        if chunk:
                            handle.write(chunk)
                            written += len(chunk)
        if written < 1_000_000:
            output.unlink(missing_ok=True)
            raise RuntimeError(f"Resolved stream was suspiciously small ({written} bytes); refusing to mark it complete")
        if content_length and written != content_length:
            output.unlink(missing_ok=True)
            raise RuntimeError(f"Incomplete video download: received {written} of {content_length} bytes")
        return {
            "exit_code": 0,
            "stdout": f"Downloaded {output.name} ({written} bytes) at {resolution(source)}p",
            "stderr": "",
            "json": {"title": title, "quality": f"{resolution(source)}p", "bytes": written},
        }
