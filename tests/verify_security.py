from datetime import datetime, timedelta, timezone
import importlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

SERVICE_DIR = Path("/tmp/moviebox-api/docker").resolve()
sys.path.insert(0, str(SERVICE_DIR))

# Test 1: Startup fails when MOVIEBOX_API_KEY is empty or missing
bad_env = {**os.environ, "MOVIEBOX_API_KEY": ""}
res = subprocess.run(
    [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(SERVICE_DIR)!r}); import moviebox_service"],
    env=bad_env,
    capture_output=True,
    text=True,
)
assert res.returncode != 0 and "CRITICAL: MOVIEBOX_API_KEY" in res.stderr, (
    f"Expected startup refusal. rc={res.returncode}, stderr={res.stderr}"
)
print("PASS: Startup correctly refused without MOVIEBOX_API_KEY")

# Test 2: Invalid MAX_WORKERS and TIMEOUT rejected at startup
for val in ("0", "65", "not-an-int"):
    env = {**os.environ, "MOVIEBOX_API_KEY": "test-key", "MOVIEBOX_MAX_WORKERS": val}
    r = subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(SERVICE_DIR)!r}); import moviebox_service"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode != 0 and "Invalid MOVIEBOX_MAX_WORKERS" in r.stderr, (
        f"Expected MAX_WORKERS={val} rejection, got rc={r.returncode}, stderr={r.stderr}"
    )
print("PASS: Invalid MOVIEBOX_MAX_WORKERS values (0, 65, non-int) rejected at startup")

for val in ("5", "90000", "bad"):
    env = {**os.environ, "MOVIEBOX_API_KEY": "test-key", "MOVIEBOX_MAX_WORKERS": "2", "MOVIEBOX_TIMEOUT": val}
    r = subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(SERVICE_DIR)!r}); import moviebox_service"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode != 0 and "Invalid MOVIEBOX_TIMEOUT" in r.stderr, (
        f"Expected TIMEOUT={val} rejection, got rc={r.returncode}, stderr={r.stderr}"
    )
print("PASS: Invalid MOVIEBOX_TIMEOUT values (5, 90000, non-int) rejected at startup")

# Test 3: Custom MOVIEBOX_DOWNLOAD_ROOT creation at startup and dynamic default dirs
custom_parent = Path(tempfile.mkdtemp(prefix="mb_custom_root_"))
custom_root = custom_parent / "nested_downloads"
try:
    os.environ["MOVIEBOX_API_KEY"] = "my-secret-key"
    os.environ["MOVIEBOX_MAX_WORKERS"] = "2"
    os.environ["MOVIEBOX_TIMEOUT"] = "7200"
    os.environ["MOVIEBOX_DOWNLOAD_ROOT"] = str(custom_root)
    os.environ["MOVIEBOX_CLEANUP_INTERVAL"] = "0.05"

    import moviebox_service
    importlib.reload(moviebox_service)

    assert custom_root.exists() and custom_root.is_dir(), "DOWNLOAD_ROOT was not created at startup"
    assert moviebox_service.DOWNLOAD_ROOT == custom_root.resolve()

    movie_req = moviebox_service.MovieDownloadRequest(title="Avatar")
    series_req = moviebox_service.SeriesDownloadRequest(title="Merlin")
    assert movie_req.download_dir == str(custom_root.resolve() / "movies")
    assert movie_req.caption_dir == str(custom_root.resolve() / "subtitles")
    assert series_req.download_dir == str(custom_root.resolve() / "series")
    assert series_req.caption_dir == str(custom_root.resolve() / "subtitles")
    print("PASS: Custom MOVIEBOX_DOWNLOAD_ROOT created at startup and dynamic defaults derived correctly")

    from fastapi import HTTPException
    from fastapi.testclient import TestClient
    from pydantic import ValidationError

    # Test 4: Genuine FastAPI lifespan startup, periodic cleanup, running-job preservation, and shutdown
    old_time = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    recent_time = datetime.now(timezone.utc).isoformat()
    with moviebox_service.jobs_lock:
        moviebox_service.jobs.clear()
        moviebox_service.jobs["expired_done"] = {
            "id": "expired_done",
            "status": "succeeded",
            "ended_at": old_time,
        }
        moviebox_service.jobs["expired_failed"] = {
            "id": "expired_failed",
            "status": "failed",
            "ended_at": old_time,
        }
        moviebox_service.jobs["running_old"] = {
            "id": "running_old",
            "status": "running",
            "started_at": old_time,
            "ended_at": None,
        }
        moviebox_service.jobs["recent_done"] = {
            "id": "recent_done",
            "status": "succeeded",
            "ended_at": recent_time,
        }

    with TestClient(moviebox_service.app) as client:
        cleanup_task = moviebox_service.app.state.cleanup_task
        assert not cleanup_task.done(), "Cleanup background task should be running after lifespan startup"

        # Wait for periodic_job_cleanup() background loop to run naturally
        time.sleep(0.2)

        resp = client.get("/jobs", headers={"X-API-Key": "my-secret-key"})
        assert resp.status_code == 200
        remaining_ids = {j["id"] for j in resp.json()["jobs"]}
        assert "expired_done" not in remaining_ids, "Expired succeeded job was not pruned by lifespan task"
        assert "expired_failed" not in remaining_ids, "Expired failed job was not pruned by lifespan task"
        assert "running_old" in remaining_ids, "Running job was deleted by periodic cleanup"
        assert "recent_done" in remaining_ids, "Recent completed job was deleted prematurely"
        print("PASS: Lifespan started periodic_job_cleanup(), pruned >24h jobs, and preserved running/recent jobs")

        # Auth tests including non-ASCII X-API-Key
        resp = client.get("/health")
        assert resp.status_code == 200 and resp.json() == {"status": "ok"}
        print("PASS: /health is public and returns {'status': 'ok'}")

        resp = client.post("/movies/details", json={"title": "Avatar"})
        assert resp.status_code in (401, 403), f"Expected 401/403 without auth, got {resp.status_code}"
        print("PASS: Protected endpoint rejected missing X-API-Key")

        resp = client.post("/movies/details", json={"title": "Avatar"}, headers={"X-API-Key": "wrong"})
        assert resp.status_code == 401, f"Expected 401 with wrong key, got {resp.status_code}"
        print("PASS: Protected endpoint rejected invalid X-API-Key with HTTP 401")

        import asyncio
        try:
            asyncio.run(moviebox_service.verify_api_key("é-malformed-non-ascii"))
            raise AssertionError("Expected HTTPException(401) for non-ASCII key")
        except HTTPException as exc:
            assert exc.status_code == 401, f"Expected 401 with non-ASCII key, got {exc.status_code}"
        resp = client.post("/movies/details", json={"title": "Avatar"}, headers=[(b"x-api-key", b"\xe9-malformed")])
        assert resp.status_code == 401, f"Expected 401 with raw non-ASCII header bytes, got {resp.status_code}"
        print("PASS: Non-ASCII X-API-Key returned HTTP 401 (no 500 TypeError)")

    # Verify shutdown cancelled the background task cleanly
    assert cleanup_task.done() and cleanup_task.cancelled(), (
        "Expected cleanup_task to be cancelled and done after TestClient shutdown"
    )
    print("PASS: Lifespan shutdown cleanly cancelled periodic_job_cleanup() task")

    # Test 5: CLI argument injection protections & command construction
    bad_payloads = [
        (moviebox_service.MovieDownloadRequest, {"title": "-d"}),
        (moviebox_service.MovieDownloadRequest, {"title": " -d /evil"}),
        (moviebox_service.MovieDownloadRequest, {"title": "Avatar", "languages": ["English", "-d", "/evil"]}),
        (moviebox_service.MovieDownloadRequest, {"title": "Avatar", "quality": "-d"}),
        (moviebox_service.MovieDownloadRequest, {"title": "Avatar", "dub": "--help"}),
        (moviebox_service.MovieDownloadRequest, {"title": "Avatar", "subject_type": "-s"}),
        (moviebox_service.SeriesDownloadRequest, {"title": "Merlin", "languages": ["-D", "/outside"]}),
        (moviebox_service.DetailsRequest, {"title": "--version"}),
        (moviebox_service.DetailsRequest, {"title": "Avatar", "subject_type": "-J"}),
    ]
    for model_cls, kwargs in bad_payloads:
        try:
            model_cls(**kwargs)
            raise AssertionError(f"Expected ValidationError for {model_cls.__name__}({kwargs})")
        except ValidationError:
            pass

    cmd = moviebox_service.movie_download_command(
        moviebox_service.MovieDownloadRequest(title="Avatar", languages=["English", "French"])
    )
    d_idx = cmd.index("-d")
    cap_idx = cmd.index("-D")
    sep_idx = cmd.index("--")
    assert cmd[d_idx + 1] == str(custom_root.resolve() / "movies")
    assert cmd[cap_idx + 1] == str(custom_root.resolve() / "subtitles")
    assert cmd[sep_idx + 1] == "Avatar"
    assert cmd.count("-d") == 1 and cmd.count("-D") == 1
    print("PASS: CLI argument injection blocked and '--' separator + sanitized -d/-D directories verified")

    # Test 6: Path containment checks (valid relative/nested, sibling prefix, traversal, symlink)
    valid_nested = moviebox_service.ensure_dir("movies/sci-fi")
    assert Path(valid_nested).resolve() == (custom_root / "movies" / "sci-fi").resolve()
    print("PASS: Valid relative path inside custom DOWNLOAD_ROOT accepted")

    sibling_evil = str(custom_root) + "-evil"
    for bad_path in (sibling_evil, "/downloads-evil", "../etc/passwd", str(custom_root / ".." / "outside")):
        try:
            moviebox_service.ensure_dir(bad_path)
            raise AssertionError(f"Expected HTTPException for {bad_path}")
        except HTTPException as exc:
            assert exc.status_code == 400
    print("PASS: Sibling-prefix and ../ traversal paths rejected with HTTP 400")

    symlink_target = custom_root / "symlink_escape"
    outside_dir = custom_parent / "outside_secret"
    outside_dir.mkdir(exist_ok=True)
    symlink_target.symlink_to(outside_dir, target_is_directory=True)
    try:
        moviebox_service.ensure_dir(str(symlink_target / "sub"))
        raise AssertionError("Expected HTTPException for symlink escape")
    except HTTPException as exc:
        assert exc.status_code == 400
    print("PASS: Symlink escape outside DOWNLOAD_ROOT rejected with HTTP 400")

    # Test 7: Atomic job limit under simultaneous submissions from empty queue
    with moviebox_service.jobs_lock:
        moviebox_service.jobs.clear()

    limit = moviebox_service.MAX_WORKERS * 4  # 8
    total_attempts = limit + 6
    barrier = threading.Barrier(total_attempts)
    results = {"created": 0, "rate_limited": 0, "other": 0}
    res_lock = threading.Lock()

    def slow_noop(args, timeout):
        time.sleep(0.25)
        return {"command": args, "exit_code": 0, "stdout": "", "stderr": "", "json": None}

    orig_run_moviebox = moviebox_service.run_moviebox
    moviebox_service.run_moviebox = slow_noop
    try:
      with TestClient(moviebox_service.app):
          def submit():
              barrier.wait()
              try:
                  moviebox_service.create_job(["echo", "ok"], 10)
                  with res_lock:
                      results["created"] += 1
              except HTTPException as exc:
                  with res_lock:
                      if exc.status_code == 429:
                          results["rate_limited"] += 1
                      else:
                          results["other"] += 1

          threads = [threading.Thread(target=submit) for _ in range(total_attempts)]
          for t in threads:
              t.start()
          for t in threads:
              t.join()

          assert results["created"] == limit, f"Expected {limit} created jobs, got {results}"
          assert results["rate_limited"] == 6, f"Expected 6 HTTP 429s, got {results}"
          assert results["other"] == 0
          print(
              f"PASS: Atomic job limit enforced under {total_attempts} simultaneous requests "
              f"({results['created']} created, {results['rate_limited']} HTTP 429)"
          )
    finally:
        time.sleep(0.3)
        moviebox_service.run_moviebox = orig_run_moviebox
        with moviebox_service.jobs_lock:
            moviebox_service.jobs.clear()

    print("ALL SECURITY & ROBUSTNESS TESTS PASSED SUCCESSFULLY.")
finally:
    shutil.rmtree(custom_parent, ignore_errors=True)
