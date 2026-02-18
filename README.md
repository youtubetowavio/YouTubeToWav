# YouTube to WAV

## About

A small self-hosted HTTP service that converts a YouTube URL into a downloadable `.wav` file.

It works by:

- Extracting metadata with `yt-dlp` (to validate duration)
- Downloading the best available audio stream with `yt-dlp`
- Transcoding to WAV with `ffmpeg`
- Uploading the result to Cloudflare R2 (S3-compatible)
- Returning a public R2 download URL

This is designed to be used behind a frontend (for example a Cloudflare Pages app) that starts a job and then polls progress.

Try [YouTube to WAV onlie](https://youtubetowav.io/)

## Requisites

You’ll need:

- Docker (recommended), **or** Python 3.11+ to run locally
- `ffmpeg` (only required for local runs; the Docker image installs it)
- A Cloudflare R2 bucket + API credentials

## Limits

- Max supported duration is **hardcoded** to **120 minutes (7200 seconds)**. Longer videos will fail with an error message like:
  - `Video is too long (XXXXs). Max is 7200s.`

## Configuration

Environment variables:

- `TRANSCODER_API_TOKEN` (recommended): if set, all endpoints require `Authorization: Bearer <token>`
- `R2_ENDPOINT` (required): `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`
- `R2_ACCESS_KEY_ID` (required)
- `R2_SECRET_ACCESS_KEY` (required)
- `R2_BUCKET` (required)
- `R2_PUBLIC_BASE_URL` (required): public base URL for your bucket (custom domain recommended)
- `WAV_SAMPLE_RATE` (optional, default `44100`)
- `WAV_CHANNELS` (optional, default `2`)
- `MAX_CONCURRENCY` (optional, default `2`)

Notes:

- This service returns **public** download URLs (it does not generate presigned URLs). Your R2 bucket (or a custom domain in front of it) must allow public reads.
- Job state is stored **in-memory**; restarting the service will lose active jobs.

## Run with Docker

Build:

```bash
docker build -t youtube-wav-transcoder:local .
```

Run:

```bash
docker run --rm -p 8080:8080   -e TRANSCODER_API_TOKEN="change-me"   -e WAV_SAMPLE_RATE="44100"   -e WAV_CHANNELS="2"   -e MAX_CONCURRENCY="2"   -e R2_ENDPOINT="https://<ACCOUNT_ID>.r2.cloudflarestorage.com"   -e R2_ACCESS_KEY_ID="..."   -e R2_SECRET_ACCESS_KEY="..."   -e R2_BUCKET="youtubetowav"   -e R2_PUBLIC_BASE_URL="https://download.example.com"   youtube-wav-transcoder:local
```

## API

All endpoints (when `TRANSCODER_API_TOKEN` is set) require:

`Authorization: Bearer <TRANSCODER_API_TOKEN>`

- `GET /healthz`
- `POST /v1/jobs`
  - body: `{ "url": "https://www.youtube.com/watch?v=..." }`
- `GET /v1/jobs/{id}`

The response is “provider-style” so a frontend can be a thin wrapper:

- `id`: job id
- `status`: `queued|downloading|transcoding|uploading|done|error`
- `progress`: `0..1000`
- `text` / `message`
- `download_url`: public R2 URL when ready
- `info.title`, `info.image`

### Create a job

```bash
curl -sS -X POST "http://localhost:8080/v1/jobs"   -H "Authorization: Bearer change-me"   -H "Content-Type: application/json"   -d '{"url":"https://www.youtube.com/watch?v=SDk1RA4g8CA"}'
```

### Poll progress

```bash
curl -sS "http://localhost:8080/v1/jobs/<id>"   -H "Authorization: Bearer change-me"
```

When `status` becomes `done`, `download_url` is ready.

## Output

- Upload key pattern: `wav/<video_id>/<job_id>.wav`
- `Content-Type`: `audio/wav`
- `Content-Disposition`: downloaded filename is based on the YouTube title (sanitized)

## Cloudflare R2 notes

- Use a custom domain for downloads and set it as `R2_PUBLIC_BASE_URL`.
- Configure a lifecycle rule to delete objects after 30 days (if you need 1-month retention).

## Legal

Only download and convert audio you own or have permission to download. You are responsible for complying with YouTube’s Terms of Service and applicable laws.
