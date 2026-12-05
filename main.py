import os
import re
import json
import uuid
import shutil
import tempfile
import httpx
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydub import AudioSegment

app = FastAPI(title="Indic Book-to-AudioStory Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BODHAN_API_KEY = os.getenv("BODHAN_API_KEY", "")
TEAM_PASSCODE = os.getenv("TEAM_PASSCODE", "myteam123")
BODHAN_TRANSLATE_KEY = os.getenv("BODHAN_TRANSLATE_KEY", "")
JOBS = {}  # In-memory job tracker (swap with Upstash Redis when scaling)
OUTPUT_DIR = tempfile.mkdtemp(prefix="audiostory_")


@app.get("/")
def health_check():
    return {"status": "ok", "service": "Indic Book-to-AudioStory Backend"}


def extract_text(file_path: str, filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".json":
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # If Gita-style corpus with "verses", extract sanskrit + hindi with a break marker
        if isinstance(data, dict) and "verses" in data:
            lines = []
            for v in data["verses"]:
                if v.get("sanskrit"):
                    lines.append(v["sanskrit"])
                if v.get("hindi"):
                    lines.append(v["hindi"])
            return "\n||BREAK||\n".join(lines)

        # Generic JSON string extractor
        def walk(obj):
            if isinstance(obj, str):
                return [obj]
            if isinstance(obj, list):
                return [s for x in obj for s in walk(x)]
            if isinstance(obj, dict):
                return [s for v in obj.values() for s in walk(v)]
            return []

        return "\n".join(walk(data))
    elif ext == ".txt":
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    elif ext == ".pdf":
        import fitz
        doc = fitz.open(file_path)
        text = "\n".join(p.get_text("text") for p in doc)
        doc.close()
        return text
    elif ext == ".epub":
        import ebooklib
        from ebooklib import epub
        from bs4 import BeautifulSoup
        book = epub.read_epub(file_path)
        return "\n".join(
            BeautifulSoup(i.get_content(), "html.parser").get_text("\n")
            for i in book.get_items()
            if i.get_type() == ebooklib.ITEM_DOCUMENT
        )
    raise ValueError("Unsupported format. Use .json, .txt, .pdf, or .epub")


def chunk_text(text: str, max_chars: int = 220):
    blocks = text.split("||BREAK||")
    chunks = []
    for block in blocks:
        segments = re.split(r'(?<=[।॥.?!])\s+|\n+', block)
        cur = ""
        for seg in segments:
            seg = seg.strip()
            if not seg:
                continue
            if len(cur) + len(seg) + 1 <= max_chars:
                cur = f"{cur} {seg}".strip()
            else:
                if cur:
                    chunks.append(cur)
                cur = seg[:max_chars]
        if cur:
            chunks.append(cur)
    return chunks

def process_job(
    job_id: str,
    book_path: str,
    book_name: str,
    bgm_path: str,
    target_lang: str,
    voice: str,
    mode: str,
    bgm_db: int,
    preview: bool,
):
    try:
        JOBS[job_id]["status"] = "extracting"
        raw_text = extract_text(book_path, book_name)
        chunks = chunk_text(raw_text)
        if preview:
            chunks = chunks[:3]

        JOBS[job_id]["total"] = len(chunks)
        JOBS[job_id]["status"] = "processing"
        headers = {
            "Authorization": f"Bearer {BODHAN_API_KEY}",
            "Content-Type": "application/json",
        }
        translate_headers = {
            "Authorization": f"Bearer {BODHAN_TRANSLATE_KEY or BODHAN_API_KEY}",
            "Content-Type": "application/json",
        }

        full_narration = AudioSegment.empty()
        pause = AudioSegment.silent(duration=1200)

        with httpx.Client(timeout=60.0) as client:
            for idx, chunk in enumerate(chunks):
                JOBS[job_id]["current"] = idx + 1
                text_to_speak = chunk

                # Optional Translation via Bodhan Indic-Translate
                # Optional Translation via Bodhan Indic-Translate
                if mode == "translate":
                    t_res = client.post(
                        "https://api.bodhan.ai/v1/chat/completions",
                        headers=translate_headers,
                        json={
                            "model": "indic-translate",
                            "messages": [{"role": "user", "content": chunk}],
                            "target_language_code": target_lang,
                        },
                    )
                    t_res.raise_for_status()
                    t_data = t_res.json()
                    text_to_speak = (
                        t_data.get("choices", [{}])[0]
                        .get("message", {})
                        .get("content", chunk)
                        .strip()
                    )

                # Narration via Bodhan Indic-Speak (returns 24kHz WAV)
                tts_res = client.post(
                    "https://api.bodhan.ai/v1/audio/speech",
                    headers=headers,
                    json={
                        "model": "indic-speak",
                        "input": text_to_speak,
                        "voice": voice,
                        "instructions": json.dumps({"lang": target_lang}),
                    },
                )
                tts_res.raise_for_status()

                wav_path = os.path.join(OUTPUT_DIR, f"{job_id}_{idx}.wav")
                with open(wav_path, "wb") as f:
                    f.write(tts_res.content)

                full_narration += AudioSegment.from_wav(wav_path) + pause
                os.remove(wav_path)

        JOBS[job_id]["status"] = "mixing"
        bgm = AudioSegment.from_file(bgm_path) + bgm_db
        total_ms = len(full_narration) + 5000
        bgm_looped = (
            (bgm * ((total_ms // len(bgm)) + 1))[:total_ms]
            .fade_in(2000)
            .fade_out(3000)
        )
        final_audio = bgm_looped.overlay(full_narration, position=2000)

        out_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}.mp3")
        final_audio.export(out_mp3, format="mp3", bitrate="192k")

        JOBS[job_id]["status"] = "completed"
        JOBS[job_id]["file"] = out_mp3
    except Exception as e:
        JOBS[job_id]["status"] = "failed"
        JOBS[job_id]["error"] = str(e)


@app.post("/api/create-job")
async def create_job(
    background_tasks: BackgroundTasks,
    book: UploadFile = File(...),
    bgm: UploadFile = File(...),
    target_lang: str = Form("hi"),
    voice: str = Form("Amit"),
    mode: str = Form("already_translated"),
    bgm_db: int = Form(-24),
    preview: bool = Form(True),
    x_passcode: str = Header(default=""),
):
    if x_passcode != TEAM_PASSCODE:
        raise HTTPException(status_code=401, detail="Invalid team passcode")

    job_id = str(uuid.uuid4())[:8]
    book_path = os.path.join(OUTPUT_DIR, f"{job_id}_{book.filename}")
    bgm_path = os.path.join(OUTPUT_DIR, f"{job_id}_{bgm.filename}")

    with open(book_path, "wb") as f:
        shutil.copyfileobj(book.file, f)
    with open(bgm_path, "wb") as f:
        shutil.copyfileobj(bgm.file, f)

    JOBS[job_id] = {"status": "queued", "current": 0, "total": 0}
    background_tasks.add_task(
        process_job,
        job_id,
        book_path,
        book.filename,
        bgm_path,
        target_lang,
        voice,
        mode,
        bgm_db,
        preview,
    )
    return {"job_id": job_id}


@app.get("/api/status/{job_id}")
def get_status(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(status_code=404, detail="Job not found")
    return JOBS[job_id]


@app.get("/api/download/{job_id}")
def download_audio(job_id: str):
    job = JOBS.get(job_id)
    if not job or job.get("status") != "completed":
        raise HTTPException(status_code=404, detail="Audio not ready")
    return FileResponse(
        job["file"],
        media_type="audio/mpeg",
        filename=f"AudioStory_{job_id}.mp3",
    )
