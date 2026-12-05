import os
import re
import gc
import json
import uuid
import time
import random
import shutil
import difflib
import tempfile
import subprocess
import urllib.parse
import httpx
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydub import AudioSegment

app = FastAPI(title="Indic Book-to-AudioStory & Animated Reel Backend")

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

LANG_NAMES = {
    "hi": "Hindi",
    "bn": "Bengali",
    "ta": "Tamil",
    "te": "Telugu",
    "mr": "Marathi",
    "gu": "Gujarati",
    "kn": "Kannada",
    "ml": "Malayalam",
    "pa": "Punjabi",
    "or": "Odia",
    "as": "Assamese",
    "ur": "Urdu",
    "en": "English",
    "sa": "Sanskrit",
}

LANG_JSON_KEYS = {
    "hi": ["hindi", "hi"],
    "bn": ["bengali", "bangla", "bn"],
    "ta": ["tamil", "ta"],
    "te": ["telugu", "te"],
    "mr": ["marathi", "mr"],
    "gu": ["gujarati", "gu"],
    "kn": ["kannada", "kn"],
    "ml": ["malayalam", "ml"],
    "pa": ["punjabi", "pa"],
    "or": ["odia", "oriya", "or"],
    "as": ["assamese", "as"],
    "ur": ["urdu", "ur"],
    "en": ["english", "en"],
    "sa": ["sanskrit", "sa"],
}

# Locked 2D Indian Cartoon / Comic Reel visual style (matches reference video)
CARTOON_BASE_STYLE = (
    "2D flat vector cartoon animation illustration, bold clean black ink outlines, "
    "vibrant flat cel-shaded colors, expressive cute Indian cartoon characters with "
    "clean stylized faces and rosy cheeks, relatable everyday Indian background, "
    "modern Instagram animated comic reel style, vertical 9:16 composition, "
    "strictly no text, no speech bubbles, no letters, no watermark, not 3D, not photorealistic"
)

TONE_PRESETS = {
    "comedy": {
        "label": "Comedy / Skit",
        "pause_ms": 350,
        "voice_tone": "playful, witty, expressive conversational comedy delivery with punchy timing",
        "visual_direction": (
            "funny exaggerated cartoon facial expressions, playful Indian household or street comedy skit, "
            "lively character reactions, bright cheerful flat colors"
        ),
        "transitions": ["slideup", "smoothleft", "wiperight", "smoothright", "wipeleft"],
        "scene_cut_sec": 3.5,
    },
    "solo": {
        "label": "Solo Storytelling",
        "pause_ms": 600,
        "voice_tone": "warm, relatable, engaging solo storyteller speaking directly to the viewer",
        "visual_direction": (
            "relatable solo Indian cartoon narrator character with expressive gestures, "
            "cozy everyday backdrop, clean storytelling frames"
        ),
        "transitions": ["smoothleft", "dissolve", "smoothright", "fade", "slideup"],
        "scene_cut_sec": 4.5,
    },
    "motivational": {
        "label": "Motivational",
        "pause_ms": 650,
        "voice_tone": "confident, inspiring, energetic motivational speaker with clear emphasis",
        "visual_direction": (
            "inspiring determined Indian cartoon character, warm sunrise or spotlight backdrop, "
            "uplifting bold poses, vibrant energetic color palette"
        ),
        "transitions": ["slideup", "circleopen", "smoothleft", "dissolve", "wiperight"],
        "scene_cut_sec": 4.0,
    },
    "sales": {
        "label": "Sales / Promo",
        "pause_ms": 400,
        "voice_tone": "crisp, enthusiastic, persuasive, friendly high-energy commercial presenter",
        "visual_direction": (
            "energetic confident Indian cartoon presenter, clean vibrant commercial illustration, "
            "eye-catching props and happy customer reactions, crisp modern flat vector art"
        ),
        "transitions": ["wiperight", "slideup", "smoothleft", "circleopen", "wipeleft"],
        "scene_cut_sec": 3.5,
    },
    "devotional": {
        "label": "Devotional",
        "pause_ms": 1000,
        "voice_tone": "calm, serene, respectful, soothing devotional narration",
        "visual_direction": (
            "peaceful 2D illustrated Indian mythological and devotional cartoon art, "
            "soft golden glow, serene temple or nature scenery, clean gentle outlines"
        ),
        "transitions": ["dissolve", "fade", "smoothleft", "smoothright"],
        "scene_cut_sec": 5.0,
    },
}


@app.get("/")
def health_check():
    return {"status": "ok", "service": "Indic Book-to-AudioStory & Animated Reel Backend"}


@app.get("/api/presets")
def get_presets():
    return {
        "tones": [
            {"id": k, "label": v["label"]}
            for k, v in TONE_PRESETS.items()
        ]
    }


def extract_text(file_path: str, filename: str, target_lang: str = "hi"):
    """
    Extracts source text from .json, .txt, .pdf, or .epub.
    Returns (text, already_in_target_lang).
    For multi-language verse JSONs, extracts ONLY the target language if present,
    otherwise extracts a single source field (never mixing Sanskrit + Hindi together).
    """
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".json":
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        if isinstance(data, dict) and "verses" in data:
            verses = data["verses"]
            target_keys = LANG_JSON_KEYS.get(target_lang, [target_lang])

            # 1. If the JSON already contains the exact target language, extract ONLY that
            target_lines = []
            for v in verses:
                if not isinstance(v, dict):
                    continue
                for k in target_keys:
                    if v.get(k) and isinstance(v[k], str) and v[k].strip():
                        target_lines.append(v[k].strip())
                        break
            if target_lines:
                return "\n||BREAK||\n".join(target_lines), True

            # 2. Otherwise, pick ONE source field per verse to translate into target_lang
            source_lines = []
            preferred_sources = ["hindi", "english", "sanskrit", "text", "content", "verse"]
            for v in verses:
                if not isinstance(v, dict):
                    continue
                picked = None
                for k in preferred_sources:
                    if v.get(k) and isinstance(v[k], str) and v[k].strip():
                        picked = v[k].strip()
                        break
                if not picked:
                    for val in v.values():
                        if isinstance(val, str) and val.strip():
                            picked = val.strip()
                            break
                if picked:
                    source_lines.append(picked)
            return "\n||BREAK||\n".join(source_lines), False

        # Generic JSON string extractor
        def walk(obj):
            if isinstance(obj, str):
                return [obj]
            if isinstance(obj, list):
                return [s for x in obj for s in walk(x)]
            if isinstance(obj, dict):
                return [s for v in obj.values() for s in walk(v)]
            return []

        return "\n".join(walk(data)), False
    elif ext == ".txt":
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read(), False
    elif ext == ".pdf":
        import fitz
        doc = fitz.open(file_path)
        text = "\n".join(p.get_text("text") for p in doc)
        doc.close()
        return text, False
    elif ext == ".epub":
        import ebooklib
        from ebooklib import epub
        from bs4 import BeautifulSoup
        book = epub.read_epub(file_path)
        return (
            "\n".join(
                BeautifulSoup(i.get_content(), "html.parser").get_text("\n")
                for i in book.get_items()
                if i.get_type() == ebooklib.ITEM_DOCUMENT
            ),
            False,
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


def translate_with_gemini(client: httpx.Client, text_chunk: str, target_lang: str, tone_key: str) -> str:
    """Translates any source language into natural, spoken target language matching the chosen Reel tone."""
    if not GEMINI_API_KEY:
        return ""

    lang_name = LANG_NAMES.get(target_lang, target_lang)
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS["solo"])
    models = ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{
            "parts": [{
                "text": (
                    f"Translate the following text accurately into natural, spoken {lang_name} "
                    f"with a {preset['voice_tone']}. "
                    f"Output ONLY the translated {lang_name} text in {lang_name} script. "
                    f"Do NOT include the original source language, Sanskrit text, transliteration, quotes, or explanations.\n\n"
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
                translated = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if translated:
                    return translated
        except Exception:
            continue

    return ""


def translate_chunk(client: httpx.Client, chunk: str, target_lang: str, translate_headers: dict, tone_key: str) -> str:
    """
    Translates chunk into target_lang so ONLY the target language is narrated.
    Uses Bodhan Indic-Translate first, and automatically falls back to Gemini if
    Bodhan returns unchanged text (e.g., Devanagari Sanskrit -> Hindi) or errors out.
    """
    translated = ""
    try:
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
        translated = (
            t_data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
            .strip()
        )
    except Exception:
        translated = ""

    similarity = difflib.SequenceMatcher(None, chunk.strip(), translated.strip()).ratio() if translated else 1.0
    if not translated or similarity > 0.72:
        gemini_translated = translate_with_gemini(client, chunk, target_lang, tone_key)
        if gemini_translated:
            return gemini_translated

    return translated or chunk


def synthesize_bodhan_tts(client: httpx.Client, text_to_speak: str, voice: str, target_lang: str, headers: dict) -> bytes:
    """
    Calls Bodhan Indic-Speak with clean {"lang": target_lang} instructions and automatic retry
    on transient 5xx errors.
    """
    last_err = None
    payload = {
        "model": "indic-speak",
        "input": text_to_speak,
        "voice": voice,
        "instructions": json.dumps({"lang": target_lang}),
    }
    for attempt in range(3):
        try:
            tts_res = client.post(
                "https://api.bodhan.ai/v1/audio/speech",
                headers=headers,
                json=payload,
            )
            tts_res.raise_for_status()
            return tts_res.content
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def generate_scene_prompts(
    client: httpx.Client,
    text_chunk: str,
    visual_style: str,
    tone_key: str,
    num_scenes: int = 2,
) -> list:
    """
    Generates multiple distinct 2D flat-vector cartoon animation shot prompts
    matching the reference comic-reel aesthetic and the selected Reel tone.
    """
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS["solo"])
    style_tail = f"{preset['visual_direction']}, {CARTOON_BASE_STYLE}"

    fallback_angles = [
        f"Medium-wide 2D cartoon shot, expressive Indian character in a lively everyday scene, {style_tail}",
        f"Close-up 2D cartoon reaction shot, exaggerated facial expression and hand gesture, {style_tail}",
        f"Dynamic two-shot 2D cartoon frame, animated conversation and storytelling pose, {style_tail}",
    ]
    fallbacks = [fallback_angles[i % len(fallback_angles)] for i in range(num_scenes)]

    if not GEMINI_API_KEY:
        return fallbacks

    models = ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{
            "parts": [{
                "text": (
                    f"Create {num_scenes} distinct English 2D cartoon illustration prompts for an animated vertical Reel "
                    f"(tone: '{preset['label']}', extra theme: '{visual_style}') that visually act out this narration "
                    f"across {num_scenes} sequential comic shots (e.g., medium shot, then expressive close-up reaction). "
                    f"Describe cute 2D flat-vector Indian cartoon characters with bold black outlines, clear facial expressions, "
                    f"hand gestures, and a simple colorful background. Keep each prompt 20-35 words. "
                    f"Strictly NO photorealism, NO 3D, NO text, NO speech bubbles, NO letters. "
                    f"Return ONLY a valid JSON array of {num_scenes} strings.\n\n"
                    f"Narration: {text_chunk}"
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
                raw = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.MULTILINE).strip()
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    cleaned = [str(p).strip() for p in parsed if str(p).strip()]
                    if cleaned:
                        while len(cleaned) < num_scenes:
                            cleaned.append(fallbacks[len(cleaned)])
                        return [f"{p}, {CARTOON_BASE_STYLE}" for p in cleaned[:num_scenes]]
        except Exception:
            continue

    return fallbacks


def generate_pollinations_image(client: httpx.Client, prompt: str, output_path: str):
    """Generates a crisp HD 720x1280 2D cartoon frame via Pollinations.ai with retry."""
    encoded = urllib.parse.quote(prompt)
    headers = {"Authorization": f"Bearer {POLLINATIONS_API_KEY}"} if POLLINATIONS_API_KEY else {}

    last_err = None
    for attempt in range(2):
        seed = random.randint(1000, 999999)
        url = (
            f"https://gen.pollinations.ai/image/{encoded}"
            f"?model=flux&width=720&height=1280&nologo=true&enhance=true&seed={seed}"
        )
        try:
            res = client.get(url, headers=headers, timeout=90.0)
            res.raise_for_status()
            if len(res.content) > 2000:
                with open(output_path, "wb") as f:
                    f.write(res.content)
                return
        except Exception as e:
            last_err = e
            continue

    if last_err:
        raise last_err
    raise RuntimeError("Pollinations returned an empty image")


def render_ken_burns_clip(img_path: str, duration: float, clip_index: int, output_clip: str):
    """
    Renders a single HD 720x1280 animated 2D cartoon clip with lively zoom/pan motion.
    Runs on one image at a time to keep RAM strictly low on Render's 512 MB free tier.
    """
    fps = 24
    frames = max(int(round(duration * fps)), fps)
    motion_type = clip_index % 4

    if motion_type == 0:
        zp = (
            f"zoompan=z='min(zoom+0.0014,1.16)':"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={frames}:s=720x1280:fps={fps}"
        )
    elif motion_type == 1:
        zp = (
            f"zoompan=z='if(lte(on,1),1.16,max(1.001,zoom-0.0014))':"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={frames}:s=720x1280:fps={fps}"
        )
    elif motion_type == 2:
        zp = (
            f"zoompan=z='1.12':"
            f"x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)':"
            f"d={frames}:s=720x1280:fps={fps}"
        )
    else:
        zp = (
            f"zoompan=z='1.12':"
            f"x='(iw-iw/zoom)*(1-on/{frames})':y='ih/2-(ih/zoom/2)':"
            f"d={frames}:s=720x1280:fps={fps}"
        )

    vf = (
        f"scale=864:1536:force_original_aspect_ratio=increase,"
        f"crop=864:1536,{zp},format=yuv420p"
    )

    cmd = [
        "ffmpeg", "-y",
        "-i", img_path,
        "-vf", vf,
        "-t", f"{duration:.3f}",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-threads", "1",
        "-an",
        output_clip,
    ]
    subprocess.run(cmd, check=True)


def build_reel_video(
    image_paths: list,
    durations: list,
    audio_path: str,
    output_mp4: str,
    job_id: str,
    transitions: list,
):
    """
    High-quality, low-RAM Reel pipeline:
    1. Renders each HD 720x1280 cartoon scene sequentially with Ken Burns zoom/pan motion.
    2. Applies tone-matched xfade transitions in RAM-safe batches of 3 clips.
    3. Concatenates batches with stream copy (-c:v copy) and muxes the mastered audio.
    """
    fade = 0.55
    batch_size = 3
    temp_files = []
    batch_paths = []
    concat_file = os.path.join(OUTPUT_DIR, f"{job_id}_concat.txt")

    try:
        total_scenes = len(image_paths)
        transition_counter = 0

        for b_start in range(0, total_scenes, batch_size):
            b_imgs = image_paths[b_start:b_start + batch_size]
            b_durs = durations[b_start:b_start + batch_size]
            batch_clips = []

            for local_i, (img, dur) in enumerate(zip(b_imgs, b_durs)):
                global_i = b_start + local_i
                is_last_in_batch = local_i == len(b_imgs) - 1
                render_dur = max(dur, 1.6) + (fade if not is_last_in_batch else 0.0)
                clip_path = os.path.join(OUTPUT_DIR, f"{job_id}_kb_{global_i}.mp4")
                render_ken_burns_clip(img, render_dur, global_i, clip_path)
                batch_clips.append(clip_path)
                temp_files.append(clip_path)

            batch_out = os.path.join(OUTPUT_DIR, f"{job_id}_batch_{b_start}.mp4")
            is_first_batch = b_start == 0
            is_last_batch = (b_start + batch_size) >= total_scenes

            if len(batch_clips) == 1:
                if total_scenes > 1:
                    single_dur = max(b_durs[0], 1.6)
                    fades = []
                    if not is_first_batch:
                        fades.append("fade=t=in:st=0:d=0.3")
                    if not is_last_batch:
                        fades.append(f"fade=t=out:st={max(single_dur - 0.3, 0.5):.3f}:d=0.3")
                    vf_str = ",".join(fades) if fades else "null"
                    subprocess.run([
                        "ffmpeg", "-y", "-i", batch_clips[0],
                        "-vf", vf_str,
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                        "-threads", "1", "-an", batch_out,
                    ], check=True)
                else:
                    shutil.copyfile(batch_clips[0], batch_out)
            else:
                inputs = []
                for cp in batch_clips:
                    inputs.extend(["-i", cp])

                filters = []
                offset = max(b_durs[0], 1.6)
                prev = "0:v"
                for local_i in range(1, len(batch_clips)):
                    trans = transitions[transition_counter % len(transitions)]
                    transition_counter += 1
                    out_label = f"xf{local_i}"
                    filters.append(
                        f"[{prev}][{local_i}:v]xfade=transition={trans}:duration={fade}:offset={offset:.3f}[{out_label}]"
                    )
                    prev = out_label
                    if local_i < len(batch_clips) - 1:
                        offset += max(b_durs[local_i], 1.6)

                batch_total_dur = sum(max(d, 1.6) for d in b_durs)
                boundary_fades = []
                if not is_first_batch:
                    boundary_fades.append("fade=t=in:st=0:d=0.3")
                if not is_last_batch:
                    boundary_fades.append(f"fade=t=out:st={max(batch_total_dur - 0.3, 0.5):.3f}:d=0.3")

                if boundary_fades:
                    filters.append(f"[{prev}]{','.join(boundary_fades)},format=yuv420p[vout]")
                else:
                    filters.append(f"[{prev}]format=yuv420p[vout]")

                subprocess.run([
                    "ffmpeg", "-y",
                    *inputs,
                    "-filter_complex", ";".join(filters),
                    "-map", "[vout]",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                    "-threads", "1", "-an",
                    batch_out,
                ], check=True)

            for cp in batch_clips:
                if os.path.exists(cp):
                    os.remove(cp)

            batch_paths.append(batch_out)
            temp_files.append(batch_out)

        with open(concat_file, "w", encoding="utf-8") as f:
            for bp in batch_paths:
                f.write(f"file '{bp}'\n")
        temp_files.append(concat_file)

        subprocess.run([
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", concat_file,
            "-i", audio_path,
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-threads", "1",
            "-shortest",
            "-movflags", "+faststart",
            output_mp4,
        ], check=True)
    finally:
        for tf in temp_files:
            if os.path.exists(tf):
                os.remove(tf)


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
    visual_style: str = "2D Indian Cartoon",
    reel_tone: str = "comedy",
):
    try:
        tone_key = reel_tone.lower().strip()
        if tone_key not in TONE_PRESETS:
            tone_key = "solo"
        preset = TONE_PRESETS[tone_key]

        JOBS[job_id]["status"] = "extracting"
        raw_text, already_in_target = extract_text(book_path, book_name, target_lang)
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
        pause = AudioSegment.silent(duration=preset["pause_ms"])
        image_paths = []
        scene_durations = []

        with httpx.Client(timeout=60.0) as client:
            for idx, chunk in enumerate(chunks):
                JOBS[job_id]["current"] = idx + 1
                text_to_speak = chunk

                if mode == "translate" and not already_in_target:
                    text_to_speak = translate_chunk(client, chunk, target_lang, translate_headers, tone_key)

                # Narration via Bodhan Indic-Speak (clean lang-only instructions + retry)
                wav_bytes = synthesize_bodhan_tts(client, text_to_speak, voice, target_lang, headers)

                wav_path = os.path.join(OUTPUT_DIR, f"{job_id}_{idx}.wav")
                with open(wav_path, "wb") as f:
                    f.write(wav_bytes)

                seg = AudioSegment.from_wav(wav_path)
                full_narration += seg + pause
                chunk_sec = (len(seg) + len(pause)) / 1000.0
                os.remove(wav_path)

                # Auto-generate multiple synced 2D cartoon frames per chunk
                if output_format == "video":
                    num_scenes = max(1, min(3, int(round(chunk_sec / preset["scene_cut_sec"]))))
                    if chunk_sec >= 4.0 and num_scenes < 2:
                        num_scenes = 2

                    prompts = generate_scene_prompts(client, text_to_speak, visual_style, tone_key, num_scenes)
                    per_scene_sec = chunk_sec / len(prompts)
                    for s_idx, prompt in enumerate(prompts):
                        img_path = os.path.join(OUTPUT_DIR, f"{job_id}_scene_{idx}_{s_idx}.jpg")
                        generate_pollinations_image(client, prompt, img_path)
                        image_paths.append(img_path)
                        scene_durations.append(per_scene_sec)

        JOBS[job_id]["status"] = "mixing"
        bgm = AudioSegment.from_file(bgm_path) + bgm_db
        intro_ms = 800 if tone_key in ("comedy", "sales") else 2000
        outro_ms = 1500 if tone_key in ("comedy", "sales") else 3000
        total_ms = len(full_narration) + intro_ms + outro_ms
        bgm_looped = (
            (bgm * ((total_ms // len(bgm)) + 1))[:total_ms]
            .fade_in(min(intro_ms, 1500))
            .fade_out(min(outro_ms, 2500))
        )
        final_audio = bgm_looped.overlay(full_narration, position=intro_ms)

        out_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}.mp3")
        final_audio.export(out_mp3, format="mp3", bitrate="192k")

        # Free pydub RAM before FFmpeg starts (critical on Render 512 MB free tier)
        del full_narration, bgm, bgm_looped, final_audio
        gc.collect()

        if output_format == "video" and image_paths:
            JOBS[job_id]["status"] = "rendering_video"
            scene_durations[0] += intro_ms / 1000.0
            scene_durations[-1] += outro_ms / 1000.0
            out_mp4 = os.path.join(OUTPUT_DIR, f"{job_id}.mp4")
            build_reel_video(
                image_paths,
                scene_durations,
                out_mp3,
                out_mp4,
                job_id,
                preset["transitions"],
            )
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
    visual_style: str = Form("2D Indian Cartoon"),
    reel_tone: str = Form("comedy"),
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
        reel_tone,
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
