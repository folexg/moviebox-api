import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from threading import Lock
from typing import Any, Literal
import uuid

from fastapi import FastAPI, HTTPException, Security, status
from fastapi.responses import FileResponse
from fastapi.security.api_key import APIKeyHeader
import pydantic
from pydantic import BaseModel, Field

API_KEY = os.getenv("MOVIEBOX_API_KEY", "").strip()
if not API_KEY:
    raise RuntimeError(
        "CRITICAL: MOVIEBOX_API_KEY environment variable is not set. Refusing startup."
    )

try:
    MAX_WORKERS = int(os.getenv("MOVIEBOX_MAX_WORKERS", "2"))
    if not (1 <= MAX_WORKERS <= 64):
        raise ValueError("MOVIEBOX_MAX_WORKERS must be between 1 and 64.")
except Exception as e:
    raise RuntimeError(f"Invalid MOVIEBOX_MAX_WORKERS configuration: {e}")

try:
    DEFAULT_TIMEOUT = int(os.getenv("MOVIEBOX_TIMEOUT", "7200"))
    if not (10 <= DEFAULT_TIMEOUT <= 86400):
        raise ValueError("MOVIEBOX_TIMEOUT must be between 10 and 86400 seconds.")
except Exception as e:
    raise RuntimeError(f"Invalid MOVIEBOX_TIMEOUT configuration: {e}")

DOWNLOAD_ROOT = Path(os.getenv("MOVIEBOX_DOWNLOAD_ROOT", "/downloads")).resolve()
DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)
CLEANUP_INTERVAL_SECONDS = float(os.getenv("MOVIEBOX_CLEANUP_INTERVAL", "300"))

executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
jobs: dict[str, dict[str, Any]] = {}
jobs_lock = Lock()

SUBJECT_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
QUALITY_RE = re.compile(r"^[A-Za-z0-9]{1,16}$")


if hasattr(pydantic, "field_validator"):
    def _before_validator(*fields: str):
        def decorator(fn):
            return pydantic.field_validator(*fields, mode="before")(classmethod(fn))
        return decorator
else:
    def _before_validator(*fields: str):
        return pydantic.validator(*fields, pre=True, allow_reuse=True)


def _validate_safe_arg(value: Any, field_name: str, max_len: int = 200) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty.")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} exceeds maximum length of {max_len}.")
    if cleaned.startswith("-"):
        raise ValueError(f"{field_name} cannot start with '-' (CLI flag injection prohibited).")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name} contains invalid control characters.")
    return cleaned


def cleanup_old_jobs() -> None:
    now = datetime.now(timezone.utc)
    with jobs_lock:
        to_delete = []
        for job_id, job in jobs.items():
            if job["status"] in ("succeeded", "failed") and job.get("ended_at"):
                try:
                    ended_at = datetime.fromisoformat(job["ended_at"])
                    if (now - ended_at).total_seconds() > 86400:
                        to_delete.append(job_id)
                except Exception:
                    pass
        for jid in to_delete:
            del jobs[jid]


async def periodic_job_cleanup() -> None:
    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
            cleanup_old_jobs()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


async def _start_background_tasks(target_app: FastAPI) -> None:
    global executor
    if getattr(executor, "_shutdown", False):
        executor = ThreadPoolExecutor(max_workers=MAX_WORKERS)
    cleanup_task = asyncio.create_task(periodic_job_cleanup())
    target_app.state.cleanup_task = cleanup_task


async def _stop_background_tasks(target_app: FastAPI) -> None:
    cleanup_task = getattr(target_app.state, "cleanup_task", None)
    if cleanup_task is not None:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass
    executor.shutdown(wait=False, cancel_futures=True)


@asynccontextmanager
async def lifespan(target_app: FastAPI):
    await _start_background_tasks(target_app)
    try:
        yield
    finally:
        await _stop_background_tasks(target_app)


_SUPPORTS_LIFESPAN = "lifespan" in inspect.signature(FastAPI.__init__).parameters
_app_kwargs: dict[str, Any] = {
    "title": "Moviebox API Service",
    "version": "1.0.0",
    "description": "Secured HTTP wrapper around moviebox-api CLI for orchestrators.",
}
if _SUPPORTS_LIFESPAN:
    _app_kwargs["lifespan"] = lifespan

app = FastAPI(**_app_kwargs)

if not _SUPPORTS_LIFESPAN:
    @app.on_event("startup")
    async def _on_startup() -> None:
        await _start_background_tasks(app)

    @app.on_event("shutdown")
    async def _on_shutdown() -> None:
        await _stop_background_tasks(app)

API_KEY_NAME = "X-API-Key"
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=True)


async def verify_api_key(api_key: str = Security(api_key_header)) -> str:
    try:
        client_bytes = api_key.encode("utf-8")
        server_bytes = API_KEY.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API Key encoding",
        )
    if not secrets.compare_digest(client_bytes, server_bytes):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API Key",
        )
    return api_key


class DetailsRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    year: int = Field(default=0, ge=0, le=2100)
    subject_type: str = "all"
    yes: bool = True
    full: bool = False
    timeout: int = Field(default=90, ge=5, le=600)

    @_before_validator("title")
    def _validate_title(cls, v: Any) -> str:
        return _validate_safe_arg(v, "title", max_len=200)

    @_before_validator("subject_type")
    def _validate_subject_type(cls, v: Any) -> str:
        cleaned = _validate_safe_arg(v, "subject_type", max_len=32)
        if not SUBJECT_TYPE_RE.fullmatch(cleaned):
            raise ValueError("Invalid subject_type format.")
        return cleaned


class MovieDownloadRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    year: int = Field(default=0, ge=0, le=2100)
    subject_type: str = "movies"
    quality: str = "720p"
    dub: str = "Original"
    languages: list[str] = Field(default_factory=lambda: ["English"])
    download_dir: str = Field(default_factory=lambda: str(DOWNLOAD_ROOT / "movies"), max_length=512)
    caption_dir: str = Field(default_factory=lambda: str(DOWNLOAD_ROOT / "subtitles"), max_length=512)
    caption: bool = True
    ignore_missing_caption: bool = True
    test: bool = False
    background: bool = True
    timeout: int = Field(default=DEFAULT_TIMEOUT, ge=10, le=86400)

    @_before_validator("title")
    def _validate_title(cls, v: Any) -> str:
        return _validate_safe_arg(v, "title", max_len=200)

    @_before_validator("subject_type")
    def _validate_subject_type(cls, v: Any) -> str:
        cleaned = _validate_safe_arg(v, "subject_type", max_len=32)
        if not SUBJECT_TYPE_RE.fullmatch(cleaned):
            raise ValueError("Invalid subject_type format.")
        return cleaned

    @_before_validator("quality")
    def _validate_quality(cls, v: Any) -> str:
        cleaned = _validate_safe_arg(v, "quality", max_len=16)
        if not QUALITY_RE.fullmatch(cleaned):
            raise ValueError("Invalid quality format.")
        return cleaned

    @_before_validator("dub")
    def _validate_dub(cls, v: Any) -> str:
        return _validate_safe_arg(v, "dub", max_len=64)

    @_before_validator("languages")
    def _validate_languages(cls, v: Any) -> list[str]:
        if not isinstance(v, list) or len(v) > 10:
            raise ValueError("languages must be a list of at most 10 items.")
        return [_validate_safe_arg(lang, "language", max_len=64) for lang in v]


class SeriesDownloadRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    year: int = Field(default=0, ge=0, le=2100)
    season: int = Field(default=1, ge=1, le=100)
    episode: int = Field(default=1, ge=1, le=1000)
    limit: int = Field(default=1, ge=1, le=1000)
    quality: str = "720p"
    dub: str = "Original"
    languages: list[str] = Field(default_factory=lambda: ["English"])
    download_dir: str = Field(default_factory=lambda: str(DOWNLOAD_ROOT / "series"), max_length=512)
    caption_dir: str = Field(default_factory=lambda: str(DOWNLOAD_ROOT / "subtitles"), max_length=512)
    format: Literal["standard", "group", "struct"] = "standard"
    caption: bool = True
    ignore_missing_caption: bool = True
    auto_mode: bool = False
    test: bool = False
    background: bool = True
    timeout: int = Field(default=DEFAULT_TIMEOUT, ge=10, le=86400)

    @_before_validator("title")
    def _validate_title(cls, v: Any) -> str:
        return _validate_safe_arg(v, "title", max_len=200)

    @_before_validator("quality")
    def _validate_quality(cls, v: Any) -> str:
        cleaned = _validate_safe_arg(v, "quality", max_len=16)
        if not QUALITY_RE.fullmatch(cleaned):
            raise ValueError("Invalid quality format.")
        return cleaned

    @_before_validator("dub")
    def _validate_dub(cls, v: Any) -> str:
        return _validate_safe_arg(v, "dub", max_len=64)

    @_before_validator("languages")
    def _validate_languages(cls, v: Any) -> list[str]:
        if not isinstance(v, list) or len(v) > 10:
            raise ValueError("languages must be a list of at most 10 items.")
        return [_validate_safe_arg(lang, "language", max_len=64) for lang in v]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_dir(path: str) -> str:
    if not path or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise HTTPException(status_code=400, detail="Invalid directory path.")
    resolved = Path(path)
    if not resolved.is_absolute():
        resolved = DOWNLOAD_ROOT / resolved
    resolved = resolved.resolve(strict=False)
    try:
        resolved.relative_to(DOWNLOAD_ROOT)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid path: traversal outside download root is prohibited.",
        )
    resolved.mkdir(parents=True, exist_ok=True)
    return str(resolved)


def parse_first_json(text: str) -> Any | None:
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char not in "{[":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
            return value
        except json.JSONDecodeError:
            continue
    return None


def run_moviebox(args: list[str], timeout: int) -> dict[str, Any]:
    if args and args[0] == "moviebox-h5":
        from moviebox_h5 import download_title
        def value(flag: str, default: str = "") -> str:
            return args[args.index(flag) + 1] if flag in args else default
        return asyncio.run(download_title(
            title=value("--title"),
            year=int(value("--year", "0")),
            quality=value("--quality", "1080p"),
            subject_type=value("--type", "movies"),
            season=int(value("--season", "1")),
            episode=int(value("--episode", "1")),
            download_dir=value("-d"),
        ))
    completed = subprocess.run(
        args,
        cwd=str(DOWNLOAD_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    output = {
        "command": args,
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr,
        "json": parse_first_json(completed.stdout),
    }
    if completed.returncode != 0:
        raise RuntimeError(json.dumps(output, ensure_ascii=False))
    return output


def create_job(command: list[str], timeout: int) -> dict[str, Any]:
    cleanup_old_jobs()
    job_id = uuid.uuid4().hex
    with jobs_lock:
        active_count = sum(1 for j in jobs.values() if j["status"] in ("queued", "running"))
        if active_count >= MAX_WORKERS * 4:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many active/queued background jobs. Please retry later.",
            )
        job = {
            "id": job_id,
            "status": "queued",
            "command": command,
            "created_at": utc_now(),
            "started_at": None,
            "ended_at": None,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "json": None,
            "error": None,
            "download_dir": command[command.index("-d") + 1] if "-d" in command else None,
        }
        jobs[job_id] = job
    try:
        executor.submit(run_job, job_id, command, timeout)
    except Exception:
        with jobs_lock:
            jobs.pop(job_id, None)
        raise
    return job


def run_job(job_id: str, command: list[str], timeout: int) -> None:
    with jobs_lock:
        jobs[job_id]["status"] = "running"
        jobs[job_id]["started_at"] = utc_now()
    try:
        result = run_moviebox(command, timeout)
        with jobs_lock:
            jobs[job_id].update(result)
            jobs[job_id]["status"] = "succeeded"
            jobs[job_id]["ended_at"] = utc_now()
    except Exception as exc:
        error_text = str(exc)
        parsed_error = parse_first_json(error_text)
        with jobs_lock:
            if isinstance(parsed_error, dict):
                jobs[job_id].update(parsed_error)
            jobs[job_id]["status"] = "failed"
            jobs[job_id]["error"] = error_text
            jobs[job_id]["ended_at"] = utc_now()


def details_command(payload: DetailsRequest) -> list[str]:
    command = ["moviebox-v3", "item-details", "-s", payload.subject_type]
    if payload.year:
        command += ["-y", str(payload.year)]
    if payload.yes:
        command.append("-Y")
    command.append("-J")
    if payload.full:
        command.append("-F")
    command += ["--", payload.title]
    return command


def movie_download_command(payload: MovieDownloadRequest) -> list[str]:
    download_dir = ensure_dir(payload.download_dir)
    caption_dir = ensure_dir(payload.caption_dir)
    command = [
        "moviebox-v3",
        "download-movie",
        "-s",
        payload.subject_type,
        "-q",
        payload.quality,
        "-u",
        payload.dub,
        "-d",
        download_dir,
        "-D",
        caption_dir,
        "-Y",
    ]
    if payload.year:
        command += ["-y", str(payload.year)]
    for language in payload.languages:
        command += ["-x", language]
    if not payload.caption:
        command.append("--no-caption")
    if payload.ignore_missing_caption:
        command.append("-I")
    if payload.test:
        command.append("-T")
    command += ["--", payload.title]
    return command


def series_download_command(payload: SeriesDownloadRequest) -> list[str]:
    download_dir = ensure_dir(payload.download_dir)
    caption_dir = ensure_dir(payload.caption_dir)
    command = [
        "moviebox-v3",
        "download-series",
        "-s",
        str(payload.season),
        "-e",
        str(payload.episode),
        "-l",
        str(payload.limit),
        "-q",
        payload.quality,
        "-u",
        payload.dub,
        "-d",
        download_dir,
        "-D",
        caption_dir,
        "-f",
        payload.format,
        "-Y",
    ]
    if payload.year:
        command += ["-y", str(payload.year)]
    for language in payload.languages:
        command += ["-x", language]
    if not payload.caption:
        command.append("--no-caption")
    if payload.ignore_missing_caption:
        command.append("-I")
    if payload.auto_mode:
        command.append("-A")
    if payload.test:
        command.append("-T")
    command += ["--", payload.title]
    return command


def sync_or_background(
    command: list[str], timeout: int, background: bool
) -> dict[str, Any]:
    if background:
        return {"job": create_job(command, timeout)}
    try:
        return run_moviebox(command, timeout)
    except RuntimeError as exc:
        parsed = parse_first_json(str(exc))
        raise HTTPException(status_code=502, detail=parsed or str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail=f"Command timed out: {exc}") from exc


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok"}

@app.get("/diagnostics/h5", dependencies=[Security(verify_api_key)])
async def h5_diagnostic(title: str = "The Matrix"):
    from moviebox_h5 import probe_h5
    try:
        return await probe_h5(title)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/movies/details", dependencies=[Security(verify_api_key)])
def movie_details(payload: DetailsRequest) -> dict[str, Any]:
    if not payload.subject_type or payload.subject_type == "all":
        payload.subject_type = "movies"
    return sync_or_background(details_command(payload), payload.timeout, False)


@app.post("/series/details", dependencies=[Security(verify_api_key)])
def series_details(payload: DetailsRequest) -> dict[str, Any]:
    payload.subject_type = "tv_series"
    return sync_or_background(details_command(payload), payload.timeout, False)


@app.post("/movies/download", dependencies=[Security(verify_api_key)])
def movie_download(payload: MovieDownloadRequest) -> dict[str, Any]:
    payload.download_dir = ensure_dir(str(DOWNLOAD_ROOT / "jobs" / uuid.uuid4().hex))
    command = [
        "moviebox-h5", "--title", payload.title, "--year", str(payload.year),
        "--quality", payload.quality, "--type", "movies", "-d", payload.download_dir,
    ]
    return sync_or_background(command, payload.timeout, payload.background)


@app.post("/series/download", dependencies=[Security(verify_api_key)])
def series_download(payload: SeriesDownloadRequest) -> dict[str, Any]:
    payload.download_dir = ensure_dir(str(DOWNLOAD_ROOT / "jobs" / uuid.uuid4().hex))
    command = [
        "moviebox-h5", "--title", payload.title, "--year", str(payload.year),
        "--quality", payload.quality, "--type", "tv_series",
        "--season", str(payload.season), "--episode", str(payload.episode),
        "-d", payload.download_dir,
    ]
    return sync_or_background(command, payload.timeout, payload.background)


@app.get("/jobs", dependencies=[Security(verify_api_key)])
def list_jobs() -> dict[str, Any]:
    cleanup_old_jobs()
    with jobs_lock:
        return {"jobs": list(jobs.values())}


@app.get("/jobs/{job_id}", dependencies=[Security(verify_api_key)])
def get_job(job_id: str) -> dict[str, Any]:
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.get("/jobs/{job_id}/file", dependencies=[Security(verify_api_key)])
def download_job_file(job_id: str) -> FileResponse:
    with jobs_lock:
        job = jobs.get(job_id)
        job_snapshot = dict(job) if job else None
    if not job_snapshot:
        raise HTTPException(status_code=404, detail="Job not found")
    if job_snapshot.get("status") != "succeeded":
        raise HTTPException(status_code=409, detail="Download is not ready yet.")

    raw_dir = job_snapshot.get("download_dir")
    if not raw_dir:
        raise HTTPException(status_code=404, detail="No download folder is associated with this job.")
    download_dir = Path(raw_dir).resolve()
    try:
        download_dir.relative_to(DOWNLOAD_ROOT)
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid download location.")

    allowed_extensions = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v"}
    files = [
        candidate for candidate in download_dir.rglob("*")
        if candidate.is_file() and candidate.suffix.lower() in allowed_extensions
    ]
    if not files:
        raise HTTPException(status_code=404, detail="The completed job did not produce a video file.")
    selected = max(files, key=lambda candidate: candidate.stat().st_mtime)
    try:
        selected.resolve().relative_to(download_dir)
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid downloaded file path.")
    return FileResponse(
        path=selected,
        filename=selected.name,
        media_type="application/octet-stream",
        content_disposition_type="attachment",
    )
