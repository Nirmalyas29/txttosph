import os
import re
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
    """Uses Gemini 3.5 Flash-Lite to turn any language text into a clean English image prompt."""
    if not GEMINI_API_KEY:
        return f"{visual_style}, cinematic vertical 9:16 scene, warm lighting, no text"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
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
    res = client.post(url, json=payload, timeout=30.0)
    res.raise_for_status()
    data = res.json()
    return data["candidates"][0]["content"]["parts"][0]["text"].strip()


def generate_pollinations_image(client: httpx.Client, prompt: str, output_path: str):
    """Generates a 720x1280 vertical image via Pollinations.ai."""
    encoded = urllib.parse.quote(prompt)
    url = f"https://gen.pollinations.ai/image/{encoded}?model=flux&width=720&height=1280&nologo=true"
    headers = {"Authorization": f"Bearer {POLLINATIONS_API_KEY}"} if POLLINATIONS_API_KEY else {}
    res = client.get(url, headers=headers, timeout=90.0)
    res.raise_for_status()
    with open(output_path, "wb") as f:
        f.write(res.content)


def build_reel_video(image_paths: list, durations: list, audio_path: str, output_mp4: str):
    """Syncs images to audio durations with smooth 0.5s crossfade transitions using FFmpeg."""
    fade = 0.5
    inputs = []
    filters = []

    for i, (img, dur) in enumerate(zip(image_paths, durations)):
        clip_dur = max(dur + (fade if i < len(image_paths) - 1 else 0), 1.5)
        inputs.extend(["-loop", "1", "-t", f"{clip_dur:.2f}", "-i", img])
        filters.append(
            f"[{i}:v]scale=720:1280:force_original_aspect_ratio=increase,"
            f"crop=720:1280,fps=24,format=yuv420p[v{i}]"
        )

    if len(image_paths) == 1:
        video_map = "[v0]"
    else:
        offset = max(durations[0] - fade, 0.5)
        prev = "v0"
        for i in range(1, len(image_paths)):
            out_label = f"xf{i}"
            filters.append(
                f"[{prev}][v{i}]xfade=transition=fade:duration={fade}:offset={offset:.2f}[{out_label}]"
            )
            prev = out_label
            if i < len(image_paths) - 1:
                offset += max(durations[i] - fade, 0.5)
        video_map = f"[{prev}]"

    inputs.extend(["-i", audio_path])
    audio_idx = len(image_paths)

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", ";".join(filters),
        "-map", video_map,
        "-map", f"{audio_idx}:a",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-c:a", "aac", "-b:a", "128k",
        "-shortest", "-movflags", "+faststart",
        output_mp4,
    ]
    subprocess.run(cmd, check=True)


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

        with
