import os
import re
import gc
import json
import uuid
import shutil
import tempfile
import subprocess
import urllib.parse
import httpx
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydub import AudioSegment

app = FastAPI(title="Indic Book-to-AudioStory & Reel Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BODHAN_API_KEY = os.getenv("BODHAN_API_KEY", "")
BODHAN_TRANSLATE_KEY = os.getenv("BODHAN_TRANSLATE_KEY", "")
TEAM_PASSCODE = os.getenv("TEAM_PASSCODE", "myteam123")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "")

JOBS = {}  # In-memory job tracker (swap with Upstash Redis when scaling)
OUTPUT_DIR = tempfile.mkdtemp(prefix="audiostory_")


@app.get("/")
def health_check():
    return {"status": "ok", "service": "Indic Book-to-AudioStory & Reel Backend"}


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


def generate_scene_prompt(client: httpx.Client, text_chunk: str, visual_style: str) -> str:
    """Uses Gemini with automatic model fallback and safe error handling to write an English image prompt."""
    fallback_prompt = f"{visual_style}, cinematic vertical 9:16 atmospheric scene, warm lighting, highly detailed, no text"
    if not GEMINI_API_KEY:
        return fallback_prompt

    models = ["gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{
            "parts": [{
                "text": (
                    f"Convert this narration text into a single, vivid English image generation prompt "
                    f"in the style of '{visual_style}'. Vertical 9:16 composition, cinematic lighting, "
                    f"no text, no watermarks, no letters. Return ONLY the prompt (max 25 words).\n\n"
                    f"Text: {text_chunk}"
                )
            }]
        }]
    }

    for model in models:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            res = client.post(url, headers=headers, json=payload, timeout=30.0)
            if res.status_code == 200:
                data = res.json()
                return data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception:
            continue

    return fallback_prompt


def generate_pollinations_image(client: httpx.Client, prompt: str, output_path: str):
    """Generates a 540x960 vertical image via Pollinations.ai (low RAM for Render free tier)."""
    encoded = urllib.parse.quote(prompt)
    url = f"https://gen.pollinations.ai/image/{encoded}?model=flux&width=540&height=960&nologo=true"
    headers = {"Authorization": f"Bearer {POLLINATIONS_API_KEY}"} if POLLINATIONS_API_KEY else {}
    res = client.get(url, headers=headers, timeout=90.0)
    res.raise_for_status()
    with open(output_path, "wb") as f:
        f.write(res.content)


def build_reel_video(image_paths: list, durations: list, audio_path: str, output_mp4: str, job_id: str):
    """Low-RAM FFmpeg pipeline: encodes each scene sequentially with smooth fades, then stitches with stream copy."""
    clip_paths = []
    concat_file = os.path.join(OUTPUT_DIR, f"{job_id}_concat.txt")
    fade_dur = 0.4

    try:
        for i, (img, dur) in enumerate(zip(image_paths, durations)):
            clip_dur = max(dur, 1.5)
            fade_out_start = max(clip_dur - fade_dur, 0.5)
            clip_path = os.path.join(OUTPUT_DIR, f"{job_id}_clip_{i}.mp4")

            vf = (
                f"scale=540:960:force_original_aspect_ratio=increase,"
                f"crop=540:960,fps=15,"
                f"fade=t=in:st=0:d={fade_dur},"
                f"fade=t=out:st={fade_out_start:.2f}:d={fade_dur},"
                f"format=yuv420p"
            )

            cmd = [
                "ffmpeg", "-y",
                "-loop", "1",
                "-t", f"{clip_dur:.2f}",
                "-i", img,
                "-vf", vf,
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "28",
                "-threads", "1",
                "-an",
                clip_path,
            ]
            subprocess.run(cmd, check=True)
            clip_paths.append(clip_path)

        with open(concat_file, "w", encoding="utf-8") as f:
            for cp in clip_paths:
                f.write(f"file '{cp}'\n")

        stitch_cmd = [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", concat_file,
            "-i", audio_path,
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "128k",
            "-threads", "1",
            "-shortest",
            "-movflags", "+faststart",
            output_mp4,
        ]
        subprocess.run(stitch_cmd, check=True)
    finally:
        for cp in clip_paths:
            if os.path.exists(cp):
                os.remove(cp)
        if os.path.exists(concat_file):
            os.remove(concat_file)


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
    output_format: str = "audio",
    visual_style: str = "Cinematic Devotional",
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
        image_paths = []
        chunk_durations = []

        with httpx.Client(timeout=60.0) as client:
            for idx, chunk in enumerate(chunks):
                JOBS[job_id]["current"] = idx + 1
                text_to_speak = chunk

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

                seg = AudioSegment.from_wav(wav_path)
                full_narration += seg + pause
                chunk_durations.append((len(seg) + len(pause)) / 1000.0)
                os.remove(wav_path)

                # Auto-generate synced 9:16 scene image for Reel Video mode
                if output_format == "video":
                    scene_prompt = generate_scene_prompt(client, text_to_speak, visual_style)
                    img_path = os.path.join(OUTPUT_DIR, f"{job_id}_scene_{idx}.jpg")
                    generate_pollinations_image(client, scene_prompt, img_path)
                    image_paths.append(img_path)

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

        # Free pydub RAM before FFmpeg starts (critical on Render 512 MB free tier)
        del full_narration, bgm, bgm_looped, final_audio
        gc.collect()

        if output_format == "video" and image_paths:
            JOBS[job_id]["status"] = "rendering_video"
            # Account for 2s BGM intro and 3s BGM outro
            chunk_durations[0] += 2.0
            chunk_durations[-1] += 3.0
            out_mp4 = os.path.join(OUTPUT_DIR, f"{job_id}.mp4")
            build_reel_video(image_paths, chunk_durations, out_mp3, out_mp4, job_id)
            for p in image_paths:
                if os.path.exists(p):
                    os.remove(p)
            JOBS[job_id]["file"] = out_mp4
        else:
            JOBS[job_id]["file"] = out_mp3

        JOBS[job_id]["status"] = "completed"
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
    output_format: str = Form("audio"),
    visual_style: str = Form("Cinematic Devotional"),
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
        output_format,
        visual_style,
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
        raise HTTPException(status_code=404, detail="File not ready")
    file_path = job["file"]
    is_video = file_path.endswith(".mp4")
    return FileResponse(
        file_path,
        media_type="video/mp4" if is_video else "audio/mpeg",
        filename=f"Reel_{job_id}.mp4" if is_video else f"AudioStory_{job_id}.mp3",
    )
