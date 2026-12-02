# DownloadIt Backend

This is the FastAPI backend for the DownloadIt project.

## Overview

The backend provides authenticated media analysis, PostgreSQL-backed download jobs, and a replaceable provider registry. Direct MP4 uses exact HTTPS host allowlisting. When `YTDLP_ENABLED` is active, yt-dlp is attempted for safe HTTP/HTTPS URLs and its extractor is reported only after successful analysis.

Only download content you are authorized to download and that the applicable platform permits. yt-dlp jobs require an explicit user acknowledgement. The provider accepts no cookies, credentials, custom headers, proxies, or user-supplied yt-dlp options; playlists and access-control bypasses are not supported.

## Requirements

- Python 3.14 with the virtual environment in `backend/.venv`
- PostgreSQL 17 (provided by `frontend/docker-compose.yml`)
- **FFmpeg and ffprobe** on the API process's `PATH` (`brew install ffmpeg`). FFmpeg merges separate video and audio streams (most YouTube qualities above 360p); ffprobe validates every finished file. Without ffprobe every job fails; without FFmpeg only qualities that need merging are unavailable.
- For YouTube: **Deno** on `PATH` (`brew install deno`) plus the `yt-dlp-ejs` package from `requirements-ytdlp.txt`. YouTube requires yt-dlp to solve a JavaScript challenge; without a runtime, formats go missing and downloads are throttled or fail part-way with HTTP 403.

## Start locally

Copy `.env.example` to `.env`, replace the JWT/database placeholders, then start PostgreSQL from the repository root:

Existing local `.env` files must include matching `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD` values for Compose. Production credentials must come from deployment-managed secrets.

```bash
docker compose --env-file backend/.env -f frontend/docker-compose.yml up -d
```

Install dependencies and apply migrations:

```bash
cd backend
source .venv/bin/activate
pip install -r requirements-ytdlp.txt   # or requirements.txt without yt-dlp
alembic upgrade head
```

Start the API (watch only `app/`, so installing packages into `.venv` does not trigger reload loops):

```bash
cd backend
source .venv/bin/activate
uvicorn app.main:app --reload --reload-dir app --host 0.0.0.0 --port 8000
```

Start the frontend (port 5174 matches `FRONTEND_URL` in the local `.env`):

```bash
cd frontend
npm run dev -- --port 5174
```

Run backend tests with `pytest` from `backend/`. Tests use an isolated in-memory SQLite database and mocked providers; they never contact media websites. The application and migrations target PostgreSQL.

## Download architecture

```
Download button ─► POST /api/downloads ─► create_download_job ─► ProviderRegistry ─► provider.validate_*
                         │  (201 + job id)        └─ per-user active-job limit (429)
                         ▼
               InProcessDownloadJobQueue (bounded thread pool, DOWNLOAD_MAX_CONCURRENT_JOBS)
                         ▼
               process_download_job: analyze ─► select_format ─► disk-space check
                         ─► provider.download (yt-dlp / httpx stream ─► FFmpeg merge)
                         ─► size + container validation (ffprobe) ─► status 'completed'
                         ▼
Frontend polls GET /api/downloads/{id}/status (progress persisted ~1/s)
                         ▼
GET /api/downloads/{id}/file ─► FileResponse streamed from disk ─► browser writes to disk
```

- **Jobs** run in the API process on a dedicated, bounded thread pool, not on Starlette's request threadpool, so long downloads never block API requests. Jobs beyond the pool size wait as `pending`. Each user can have at most `DOWNLOAD_MAX_ACTIVE_JOBS_PER_USER` pending/processing jobs; further requests get HTTP 429.
- **Format selection is server-owned.** The frontend sends only `best`, `1080p`, `720p`, `480p`, `360p` or `audio` as reported by analysis. Qualities are bucketed by nominal height, so widescreen encodes such as 1920x804 count as 1080p and portrait 1080x1920 as 1080p. Within a quality H.264 is preferred (it plays everywhere) and the codec is pinned when several share a resolution, so the file matches what the UI showed. `best` is the highest resolution within the size limit.
- **Temporary storage**: each job writes to `DOWNLOAD_STORAGE_DIR/<job-id>/<random-hex>.<ext>` (`0700` directory, `0600` file). Names are never derived from user input or media titles. A failed job's directory is always removed. Completed files are served only through the owner-checked file endpoint and expire after `DOWNLOAD_FILE_EXPIRATION_MINUTES`. Expired and orphaned files are removed on startup and after every job.
- **Streaming**: media is never held in memory. yt-dlp/httpx write to disk; the file endpoint uses `FileResponse`, which reads fixed-size chunks, sets `Content-Length`, `Content-Disposition: attachment`, `Cache-Control: private, no-store`, supports `Range` requests, and stops reading if the client disconnects (the file stays available until it expires, so the user can retry). Measured: serving a 1 GiB file kept the API's memory flat (~118 MB RSS).
- **Restarts**: jobs run in-process, so a restart ends them. On shutdown running jobs stop at their next progress update and clean up; on startup any job still `pending`/`processing` is marked failed ("interrupted because the server restarted"). This assumes a **single API process** — do not run several uvicorn workers against the same database with the in-process queue.

## Maximum file size (1 GB)

`DOWNLOAD_MAX_BYTES` defaults to `1073741824` (1 GiB / 1024 MiB) and is enforced at every stage:

1. **Analysis** hides formats whose reported size exceeds the limit. A size is reported only when every stream's size is known; otherwise it is shown as unknown rather than understated.
2. **Before downloading**, free disk space is checked: the known size, or the full limit when unknown, doubled when FFmpeg must merge (both source streams and the output exist briefly).
3. **While downloading**, bytes are counted across all streams of a merge (yt-dlp's own `max_filesize` is per stream), and a stream yt-dlp skips for being too large is reported as a size failure.
4. **After downloading/merging**, the final file size is checked again, and again before the file is served (HTTP 413).

Unknown sizes are therefore never a bypass: the download is stopped as soon as it crosses the limit and its files are deleted. There is no reverse proxy in this repository; if you deploy behind one (nginx, a load balancer), make sure it does not buffer responses to memory/disk and allows long-running responses (e.g. nginx `proxy_buffering off; proxy_read_timeout 600s;`). The browser saves files with the File System Access API (Chrome/Edge) directly to disk; other browsers fall back to an in-memory save limited to 16 MiB.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | — (required) | SQLAlchemy URL, e.g. `postgresql+psycopg://user:pass@localhost:5432/downloadit` |
| `JWT_SECRET_KEY` | — (required) | Token signing secret |
| `FRONTEND_URL` | `http://localhost:5173` | Allowed CORS origin |
| `DOWNLOAD_ALLOWED_HOSTS` | empty | Exact HTTPS hosts for the direct MP4 provider |
| `YTDLP_ENABLED` | `false` | Enables the yt-dlp provider (install `requirements-ytdlp.txt` first) |
| `DOWNLOAD_MAX_BYTES` | `1073741824` | Per-file size limit (1 GiB) |
| `DOWNLOAD_FILE_EXPIRATION_MINUTES` | `30` | How long completed files stay downloadable |
| `DOWNLOAD_READ_TIMEOUT_SECONDS` | `120` | Max idle time between received chunks (socket timeout) |
| `DOWNLOAD_JOB_TIMEOUT_SECONDS` | `3600` | Max total duration of one job |
| `DOWNLOAD_VALIDATION_TIMEOUT_SECONDS` | `60` | ffprobe validation timeout |
| `DOWNLOAD_MAX_CONCURRENT_JOBS` | `3` | Jobs processed at the same time (per API process) |
| `DOWNLOAD_MAX_ACTIVE_JOBS_PER_USER` | `3` | Pending/processing jobs allowed per user |
| `DOWNLOAD_RECOVER_JOBS_ON_STARTUP` | `true` | Fail interrupted jobs and clean storage at startup |
| `DOWNLOAD_STORAGE_DIR` | `backend/storage/tmp` | Temporary media storage (needs room for active downloads ×2 plus retained files) |

The frontend reads `VITE_API_BASE_URL` (default `http://localhost:8000`).

## Troubleshooting

The API logs every job failure with its cause and traceback (`app.workers.download_worker`), every database error (`Database error during …`), and yt-dlp's warnings and errors (`app.providers.ytdlp_provider`). Start there; the message shown in the UI names the failure category.

| UI message | Cause and fix |
|---|---|
| *The DownloadIt database is unavailable.* | PostgreSQL is down or unreachable. Check `docker compose -f frontend/docker-compose.yml ps` and `… logs postgres`; start it with `… up -d`. The status page keeps retrying, and running jobs continue. |
| *The download service lost its database connection.* | The database went away during a job. Start PostgreSQL and retry. |
| *The download was interrupted because the server restarted.* | The API restarted (e.g. `--reload` after a code change) while the job ran. Retry. |
| *The media host refused the download (HTTP 403).* | Usually an outdated yt-dlp or a missing JavaScript runtime. `pip install -U -r requirements-ytdlp.txt`, check `deno --version`, and look for `n challenge solving failed` in the API log. Otherwise the media may be restricted. |
| *The media host is rate-limiting downloads.* | HTTP 429 from the platform. Wait and retry. |
| *FFmpeg is required…* / *ffprobe … is required…* | Install FFmpeg (`brew install ffmpeg`) and make sure it is on the `PATH` of the shell that starts uvicorn (`which ffmpeg ffprobe`). |
| *FFmpeg could not merge the video and audio streams.* | FFmpeg failed; the API log contains yt-dlp's postprocessor error. |
| *The media file exceeds the maximum supported download size…* | Choose a lower quality, or raise `DOWNLOAD_MAX_BYTES`. |
| *There is not enough temporary storage…* | Free space in `DOWNLOAD_STORAGE_DIR`. |
| *You already have N downloads in progress.* | Per-user limit; wait for a job to finish or raise `DOWNLOAD_MAX_ACTIVE_JOBS_PER_USER`. |
| *Media host could not be resolved.* | DNS failure on the API host; check network/DNS. |

Provider availability can change as site extractors and platform rules change. The application does not claim support for every yt-dlp extractor or website. Run `pytest tests/test_ytdlp_provider.py tests/test_download_reliability.py` for the mocked provider and pipeline checks.

## API docs

- Swagger UI: http://localhost:8000/docs
- ReDoc: http://localhost:8000/redoc
