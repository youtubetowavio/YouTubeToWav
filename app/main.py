import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Optional
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from boto3.s3.transfer import TransferConfig
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from yt_dlp import YoutubeDL


@dataclass
class Job:
	id: str
	url: str
	created_at: float
	updated_at: float
	status: str = "queued"  # queued|downloading|transcoding|uploading|done|error
	progress: int = 0  # 0..1000
	text: str = "Queued"
	message: str = ""
	download_url: Optional[str] = None
	download_urls: Optional[list[str]] = None
	info: Optional[dict[str, Any]] = None
	error: Optional[str] = None
	r2_key: Optional[str] = None


class CreateJobRequest(BaseModel):
	url: str


def env_int(name: str, default: int) -> int:
	raw = os.getenv(name, "").strip()
	if not raw:
		return default
	try:
		return int(raw, 10)
	except ValueError:
		return default


API_TOKEN = os.getenv("TRANSCODER_API_TOKEN", "").strip()
MAX_DURATION_SECONDS = 120 * 60
WAV_SAMPLE_RATE = env_int("WAV_SAMPLE_RATE", 44100)
WAV_CHANNELS = env_int("WAV_CHANNELS", 2)
MAX_CONCURRENCY = max(1, env_int("MAX_CONCURRENCY", 2))

R2_ENDPOINT = os.getenv("R2_ENDPOINT", "").strip()
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET = os.getenv("R2_BUCKET", "").strip()
R2_PUBLIC_BASE_URL = os.getenv("R2_PUBLIC_BASE_URL", "").strip()

UPLOAD_CONFIG = TransferConfig(
	multipart_threshold=64 * 1024 * 1024,
	multipart_chunksize=64 * 1024 * 1024,
	max_concurrency=4,
	use_threads=True,
)

jobs: dict[str, Job] = {}
jobs_lock = asyncio.Lock()
semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

app = FastAPI()


def now_s() -> float:
	return time.time()


def clamp_progress(value: int) -> int:
	return max(0, min(1000, int(value)))


def is_youtube_url(url: str) -> bool:
	try:
		parsed = urlparse(url)
	except Exception:
		return False

	host = (parsed.hostname or "").lower()
	return host == "youtu.be" or host.endswith(".youtu.be") or host.endswith(
		"youtube.com",
	) or host.endswith(".youtube.com")


def sanitize_filename(value: str) -> str:
	name = (value or "").strip()
	if not name:
		return "audio"
	name = re.sub(r'[\\\\/:*?"<>|]+', "_", name)
	name = re.sub(r"\\s+", " ", name).strip()
	name = name.strip(".")
	if len(name) > 160:
		name = name[:160].rstrip()
	return name or "audio"


def require_auth(request: Request) -> None:
	if not API_TOKEN:
		return
	auth = request.headers.get("authorization") or ""
	if not auth.lower().startswith("bearer "):
		raise HTTPException(status_code=401, detail="Missing bearer token.")
	token = auth.split(" ", 1)[1].strip()
	if token != API_TOKEN:
		raise HTTPException(status_code=403, detail="Invalid token.")


def get_s3_client():
	if (
		not R2_ENDPOINT
		or not R2_ACCESS_KEY_ID
		or not R2_SECRET_ACCESS_KEY
		or not R2_BUCKET
	):
		raise RuntimeError("Missing required R2 configuration.")
	return boto3.client(
		"s3",
		endpoint_url=R2_ENDPOINT,
		aws_access_key_id=R2_ACCESS_KEY_ID,
		aws_secret_access_key=R2_SECRET_ACCESS_KEY,
		region_name="auto",
		config=Config(signature_version="s3v4"),
	)


def build_public_url(key: str) -> str:
	if not R2_PUBLIC_BASE_URL:
		raise RuntimeError("Missing R2_PUBLIC_BASE_URL (bucket must be public).")
	return f"{R2_PUBLIC_BASE_URL.rstrip('/')}/{key.lstrip('/')}"


def update_job(job: Job, **fields: Any) -> None:
	for k, v in fields.items():
		setattr(job, k, v)
	job.updated_at = now_s()


async def create_job(url: str) -> Job:
	job_id = uuid.uuid4().hex
	job = Job(id=job_id, url=url, created_at=now_s(), updated_at=now_s())
	async with jobs_lock:
		jobs[job_id] = job
	return job


async def get_job(job_id: str) -> Job:
	async with jobs_lock:
		job = jobs.get(job_id)
	if not job:
		raise HTTPException(status_code=404, detail="Job not found.")
	return job


async def process_job(job: Job) -> None:
	async with semaphore:
		tmpdir = tempfile.mkdtemp(prefix="wavjob-")
		try:
			update_job(job, status="downloading", progress=50, text="Downloading…")

			if not is_youtube_url(job.url):
				raise RuntimeError("Only YouTube URLs are supported.")

			info_opts = {
				"quiet": True,
				"no_warnings": True,
				"noplaylist": True,
			}
			with YoutubeDL(info_opts) as ydl:
				info = ydl.extract_info(job.url, download=False)

			title = (info or {}).get("title") if isinstance(info, dict) else None
			image = (info or {}).get("thumbnail") if isinstance(info, dict) else None
			duration = (info or {}).get("duration") if isinstance(info, dict) else None
			video_id = (info or {}).get("id") if isinstance(info, dict) else None

			if isinstance(duration, (int, float)) and duration > MAX_DURATION_SECONDS:
				raise RuntimeError(
					f"Video is too long ({int(duration)}s). Max is {MAX_DURATION_SECONDS}s.",
				)

			update_job(
				job,
				info={"title": title, "image": image},
				progress=120,
				text="Downloading…",
				message="Fetching audio…",
			)

			outtmpl = os.path.join(tmpdir, "source.%(ext)s")
			dl_opts = {
				"format": "bestaudio/best",
				"outtmpl": outtmpl,
				"quiet": True,
				"no_warnings": True,
				"noplaylist": True,
				"retries": 3,
				"fragment_retries": 3,
				"concurrent_fragment_downloads": 4,
			}
			with YoutubeDL(dl_opts) as ydl:
				ydl.extract_info(job.url, download=True)

			candidates = [
				os.path.join(tmpdir, f)
				for f in os.listdir(tmpdir)
				if f.startswith("source.")
			]
			if not candidates:
				raise RuntimeError("Download failed (no source file).")
			src_path = max(candidates, key=lambda p: os.path.getsize(p))

			update_job(job, status="transcoding", progress=300, text="Transcoding…")
			out_path = os.path.join(tmpdir, "output.wav")

			cmd = [
				"ffmpeg",
				"-y",
				"-i",
				src_path,
				"-vn",
				"-acodec",
				"pcm_s16le",
				"-ar",
				str(WAV_SAMPLE_RATE),
				"-ac",
				str(WAV_CHANNELS),
				"-f",
				"wav",
				"-progress",
				"pipe:1",
				"-nostats",
				out_path,
			]
			proc = subprocess.Popen(
				cmd,
				stdout=subprocess.PIPE,
				stderr=subprocess.STDOUT,
			)
			assert proc.stdout is not None

			duration_s: Optional[float] = (
				float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
			)
			for raw in iter(proc.stdout.readline, b""):
				line = raw.decode("utf-8", errors="ignore").strip()
				if not line:
					continue
				if line.startswith("out_time_ms=") and duration_s:
					try:
						out_time_ms = int(line.split("=", 1)[1])
					except ValueError:
						continue
					pct = min(1.0, max(0.0, out_time_ms / (duration_s * 1_000_000)))
					update_job(
						job,
						progress=clamp_progress(300 + int(pct * 600)),
						text="Transcoding…",
					)
				elif line.startswith("progress=") and line.endswith("end"):
					break

			code = proc.wait()
			if code != 0:
				raise RuntimeError(f"ffmpeg failed (exit={code}).")
			if not os.path.exists(out_path) or os.path.getsize(out_path) < 44:
				raise RuntimeError("ffmpeg output is missing or invalid.")

			update_job(job, status="uploading", progress=900, text="Uploading…")

			s3 = get_s3_client()
			safe_title = sanitize_filename(title or "audio")
			download_name = f"{safe_title}.wav"
			key = f"wav/{video_id or 'unknown'}/{job.id}.wav"

			total = os.path.getsize(out_path)
			transferred = 0

			def cb(bytes_amount: int) -> None:
				nonlocal transferred
				transferred += int(bytes_amount or 0)
				pct = min(1.0, transferred / total) if total else 1.0
				update_job(job, progress=clamp_progress(900 + int(pct * 90)))

			s3.upload_file(
				out_path,
				R2_BUCKET,
				key,
				ExtraArgs={
					"ContentType": "audio/wav",
					"ContentDisposition": f'attachment; filename="{download_name}"',
				},
				Config=UPLOAD_CONFIG,
				Callback=cb,
			)

			public_url = build_public_url(key)
			update_job(
				job,
				status="done",
				progress=1000,
				text="Finished",
				message="Ready",
				download_url=public_url,
				download_urls=[public_url],
				r2_key=key,
			)
		except Exception as e:
			update_job(
				job,
				status="error",
				progress=clamp_progress(job.progress),
				text="Failed",
				message=str(e) or "Failed",
				error=str(e) or "Failed",
			)
		finally:
			try:
				shutil.rmtree(tmpdir, ignore_errors=True)
			except Exception:
				pass


@app.get("/healthz")
async def healthz() -> dict[str, str]:
	return {"status": "ok"}


@app.post("/v1/jobs")
async def start_job(request: Request, body: CreateJobRequest) -> dict[str, Any]:
	require_auth(request)

	url = body.url.strip()
	if not url:
		raise HTTPException(status_code=400, detail="Missing url.")
	if not is_youtube_url(url):
		raise HTTPException(status_code=400, detail="Only YouTube URLs are supported.")

	job = await create_job(url)
	asyncio.create_task(process_job(job))
	return asdict(job)


@app.get("/v1/jobs/{job_id}")
async def job_status(request: Request, job_id: str) -> dict[str, Any]:
	require_auth(request)
	job = await get_job(job_id)
	return asdict(job)

