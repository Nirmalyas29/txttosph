"""Indic Book-to-AudioStory & Animated Reel backend (FastAPI).

Entry point is unchanged (`uvicorn main:app`). The heavy lifting lives in:
  config.py    settings and presets        store.py     job store (swap for Redis later)
  textproc.py  extract / chunk / dialogue  providers.py Bodhan, Gemini, Pollinations connectors
  sound.py     SFX, music, narration, mix  video.py     captions + animation
  pipeline.py  the job itself
"""
import hmac
import os
import threading
import time
import uuid
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

import sound
from config import (
    ALLOWED_ORIGINS,
    BGM_EXTENSIONS,
    BOOK_EXTENSIONS,
    EMOTION_PROFILES,
    JOB_TTL_MINUTES,
    MAX_UPLOAD_MB,
    MUSIC_PRESETS,
    OUTPUT_DIR,
    RATE_LIMIT_PER_HOUR,
    TEAM_PASSCODE,
    TONE_PRESETS,
    VALID_SFX_CUES,
    VISUAL_STYLE_PRESETS,
)
from pipeline import process_job
from store import InMemoryJobStore, public_view, remove_job_files

SERVICE_NAME = "Indic Book-to-AudioStory & Animated Reel Backend"
VERSION = "2.0.0"

app = FastAPI(title=SERVICE_NAME, version=VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Swap this one line for a Redis-backed store when you scale out.
store = InMemoryJobStore(ttl_seconds=JOB_TTL_MINUTES * 60)

_rate_lock = threading.Lock()
_rate_hits: dict = {}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate_limit(ip: str) -> None:
    if RATE_LIMIT_PER_HOUR <= 0:
        return
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(ip, []) if now - t < 3600]
        if len(hits) >= RATE_LIMIT_PER_HOUR:
            raise HTTPException(status_code=429, detail="Too many jobs submitted. Please try again later.")
        hits.append(now)
        _rate_hits[ip] = hits


def _require_passcode(x_passcode: str) -> None:
    if not TEAM_PASSCODE:
        raise HTTPException(
            status_code=503,
            detail="Server is not configured: set the TEAM_PASSCODE environment variable.",
        )
    if not hmac.compare_digest(x_passcode.encode("utf-8"), TEAM_PASSCODE.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid team passcode")


def _save_upload(upload: UploadFile, dest: str, allowed_exts: tuple, label: str) -> str:
    """Validate extension and size, stream to disk under a server-chosen name."""
    ext = os.path.splitext(os.path.basename(upload.filename or ""))[1].lower()
    if ext not in allowed_exts:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported {label} file type '{ext or 'none'}'. Allowed: {', '.join(allowed_exts)}.",
        )
    limit = MAX_UPLOAD_MB * 1024 * 1024
    written = 0
    path = f"{dest}{ext}"
    try:
        with open(path, "wb") as out:
            while True:
                block = upload.file.read(1024 * 1024)
                if not block:
                    break
                written += len(block)
                if written > limit:
                    raise HTTPException(
                        status_code=413, detail=f"The {label} file is larger than {MAX_UPLOAD_MB} MB."
                    )
                out.write(block)
    except Exception:
        if os.path.exists(path):
            os.remove(path)
        raise
    if written == 0:
        os.remove(path)
        raise HTTPException(status_code=400, detail=f"The {label} file is empty.")
    return path


def _janitor():
    """Deletes finished jobs (and their files) once they pass the TTL."""
    while True:
        time.sleep(300)
        try:
            for jid in store.expired_ids():
                remove_job_files(store.delete(jid))
        except Exception:
            pass


@app.on_event("startup")
def _start_janitor():
    threading.Thread(target=_janitor, daemon=True, name="job-janitor").start()


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/")
def health_check():
    return {"status": "ok", "service": SERVICE_NAME, "version": VERSION, "configured": bool(TEAM_PASSCODE)}


@app.get("/api/presets")
def get_presets():
    return {
        "tones": [{"id": "auto", "label": "Auto-detect from script"}]
        + [{"id": k, "label": v["label"]} for k, v in TONE_PRESETS.items()],
        "sfx_cues": [c for c in VALID_SFX_CUES if c != "none"],
        "custom_sfx_loaded": sound.list_custom_sfx(),
        "music_presets": MUSIC_PRESETS,
        "emotions": list(EMOTION_PROFILES.keys()),
        "visual_styles": list(VISUAL_STYLE_PRESETS.keys()),
        "limits": {"max_upload_mb": MAX_UPLOAD_MB, "job_ttl_minutes": JOB_TTL_MINUTES},
    }


@app.post("/api/create-job")
async def create_job(
    request: Request,
    background_tasks: BackgroundTasks,
    book: UploadFile = File(...),
    bgm: Optional[UploadFile] = File(None),
    source_lang: str = Form(""),  # accepted for compatibility; the script language is auto-handled
    target_lang: str = Form("hi"),
    voice: str = Form("Amit"),
    mode: str = Form("already_translated"),
    bgm_db: int = Form(-24),
    preview: bool = Form(True),
    output_format: str = Form("audio"),
    visual_style: str = Form("2D Indian Cartoon"),
    reel_tone: str = Form("comedy"),
    enable_sfx: bool = Form(True),
    burn_subtitles: bool = Form(True),
    bgm_preset: str = Form("auto"),
    enable_whoosh: bool = Form(True),
    duck_bgm: bool = Form(True),
    emotion_mode: bool = Form(True),
    x_passcode: str = Header(default=""),
):
    _require_passcode(x_passcode)
    _check_rate_limit(_client_ip(request))

    if output_format not in ("audio", "video"):
        raise HTTPException(status_code=400, detail="output_format must be 'audio' or 'video'.")
    if mode not in ("already_translated", "translate"):
        raise HTTPException(status_code=400, detail="mode must be 'already_translated' or 'translate'.")
    bgm_db = max(-60, min(0, bgm_db))

    job_id = uuid.uuid4().hex[:12]
    base = os.path.join(OUTPUT_DIR, job_id)
    book_path = _save_upload(book, f"{base}_book", BOOK_EXTENSIONS, "script")
    bgm_path = None
    if bgm is not None and bgm.filename:
        try:
            bgm_path = _save_upload(bgm, f"{base}_bgm", BGM_EXTENSIONS, "music")
        except Exception:
            if os.path.exists(book_path):
                os.remove(book_path)
            raise

    store.create(job_id, input_paths=[p for p in (book_path, bgm_path) if p], output_format=output_format)

    opts = {
        "book_name": os.path.basename(book_path),  # server-chosen name; only the extension matters
        "target_lang": target_lang,
        "voice": voice,
        "mode": mode,
        "bgm_db": bgm_db,
        "preview": preview,
        "output_format": output_format,
        "visual_style": visual_style,
        "reel_tone": reel_tone,
        "enable_sfx": enable_sfx,
        "burn_subtitles": burn_subtitles,
        "bgm_preset": bgm_preset,
        "enable_whoosh": enable_whoosh,
        "duck_bgm": duck_bgm,
        "emotion_mode": emotion_mode,
    }
    background_tasks.add_task(process_job, store, job_id, book_path, bgm_path, opts)
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    job = store.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found. It may have expired or the server restarted.")
    return public_view(job_id, job)


@app.get("/api/jobs")
def list_jobs(x_passcode: str = Header(default="")):
    _require_passcode(x_passcode)
    return {"jobs": store.list_recent(30)}


@app.delete("/api/jobs/{job_id}")
def cancel_or_delete(job_id: str, x_passcode: str = Header(default="")):
    _require_passcode(x_passcode)
    job = store.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] in ("completed", "failed"):
        remove_job_files(store.delete(job_id))
        return {"deleted": True}
    store.request_cancel(job_id)
    return {"cancelling": True}


@app.get("/api/download/{job_id}")
def download_audio(job_id: str):
    job = store.get(job_id)
    if not job or job.get("status") != "completed" or not job.get("file") or not os.path.exists(job["file"]):
        raise HTTPException(status_code=404, detail="File not ready")
    file_path = job["file"]
    is_video = file_path.endswith(".mp4")
    return FileResponse(
        file_path,
        media_type="video/mp4" if is_video else "audio/mpeg",
        filename=f"Reel_{job_id}.mp4" if is_video else f"AudioStory_{job_id}.mp3",
    )


@app.get("/api/download-srt/{job_id}")
def download_srt(job_id: str):
    job = store.get(job_id)
    if not job or not job.get("srt_file") or not os.path.exists(job["srt_file"]):
        raise HTTPException(status_code=404, detail="SRT file not ready")
    return FileResponse(
        job["srt_file"],
        media_type="application/x-subrip",
        filename=f"Reel_{job_id}_Hinglish.srt",
    )
