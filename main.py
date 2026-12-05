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
SFX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sfx")
SFX_CACHE_DIR = os.path.join(OUTPUT_DIR, "sfx_cache")
os.makedirs(SFX_CACHE_DIR, exist_ok=True)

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

# Locked 2D Indian Cartoon / Comic Reel visual style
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
        "pause_ms": 380,
        "voice_tone": "playful, witty, expressive conversational comedy delivery with punchy timing",
        "visual_direction": (
            "funny exaggerated cartoon facial expressions, playful Indian household or street comedy skit, "
            "lively character reactions, bright cheerful flat colors"
        ),
        "transitions": ["slideup", "smoothleft", "wiperight", "smoothright", "wipeleft"],
        "scene_cut_sec": 3.5,
        "default_sfx_allowed": True,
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
        "default_sfx_allowed": True,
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
        "default_sfx_allowed": True,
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
        "default_sfx_allowed": True,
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
        "default_sfx_allowed": False,
    },
}

VALID_SFX_CUES = [
    "none",
    "laugh",
    "vine_boom",
    "shock",
    "bruh",
    "cricket",
    "rimshot",
    "applause",
    "wow",
    "pop",
    # Real trending clips shipped in sfx/ (added in v2)
    "what_meme",
    "yeah_boy",
    "ki_kore",
]

# Real clips the director may place mid-video, with the story moment each one fits.
# Synthesised cues above stay available only as a fallback when a file is missing.
REAL_SFX_GUIDE = {
    "what_meme": "sudden absurd twist, shocking reveal, 'wait, what?' disbelief",
    "ki_kore": "confusion or blame after a blunder/chaos, 'how did this happen / what did you do?' reaction",
    "yeah_boy": "win, success, celebration, payoff, a big achievement or a call-to-action high",
}
SFX_EXTS = (".mp3", ".wav", ".ogg", ".m4a")
SFX_MIN_GAP_MS = 3000       # never fire two effects closer than this on the timeline
SFX_TARGET_DBFS = -19.0     # every effect is levelled to this mean loudness
OUTRO_LAUGH_DBFS = -17.0
_SFX_FILE_CACHE = {}


EMOTIONS = [
    "neutral", "happy", "excited", "angry", "sad", "surprised",
    "sarcastic", "scared", "whisper", "laughing", "confused", "proud",
]

# Delivery shaping per emotion: speed multiplier, pitch shift (semitones), gain (dB), pause multiplier.
# Scaled by line intensity (1 subtle, 2 normal, 3 strong). Applied locally with ffmpeg, so it works with
# any TTS voice and does not depend on the TTS API supporting styles.
EMOTION_PROSODY = {
    "neutral":   {"speed": 1.00, "pitch":  0.0, "gain":  0.0, "pause": 1.0},
    "happy":     {"speed": 1.06, "pitch":  1.0, "gain":  1.0, "pause": 0.9},
    "excited":   {"speed": 1.13, "pitch":  1.6, "gain":  2.5, "pause": 0.7},
    "angry":     {"speed": 1.08, "pitch": -0.6, "gain":  3.5, "pause": 0.8},
    "sad":       {"speed": 0.88, "pitch": -1.8, "gain": -3.0, "pause": 1.5},
    "surprised": {"speed": 1.05, "pitch":  2.6, "gain":  1.5, "pause": 1.1},
    "sarcastic": {"speed": 0.93, "pitch": -0.8, "gain":  0.0, "pause": 1.3},
    "scared":    {"speed": 1.12, "pitch":  1.6, "gain": -1.0, "pause": 0.8},
    "whisper":   {"speed": 0.94, "pitch":  0.0, "gain": -8.0, "pause": 1.2},
    "laughing":  {"speed": 1.06, "pitch":  1.2, "gain":  1.0, "pause": 0.9},
    "confused":  {"speed": 0.94, "pitch":  1.0, "gain": -1.0, "pause": 1.2},
    "proud":     {"speed": 0.97, "pitch": -0.4, "gain":  1.5, "pause": 1.1},
}
SPEAKER_B_PITCH_ST = 3.0   # applied to speaker B only when both speakers end up on the same voice
DIALOGUE_BASE_PAUSE_MS = 450
DIALOGUE_PREVIEW_LINES = 6


def find_sfx_file(name: str):
    if os.path.isdir(SFX_DIR):
        for ext in SFX_EXTS:
            p = os.path.join(SFX_DIR, f"{name}{ext}")
            if os.path.exists(p):
                return p
    return None


def available_real_sfx() -> dict:
    return {k: v for k, v in REAL_SFX_GUIDE.items() if find_sfx_file(k)}


def level_sfx(seg: AudioSegment, target_dbfs: float) -> AudioSegment:
    """Match mean loudness, then keep peaks from clipping."""
    if seg.dBFS == float("-inf"):
        return seg
    seg = seg.apply_gain(target_dbfs - seg.dBFS)
    if seg.max_dBFS > -1.0:
        seg = seg.apply_gain(-1.0 - seg.max_dBFS)
    return seg


@app.get("/")
def health_check():
    return {"status": "ok", "service": "Indic Book-to-AudioStory & Animated Reel Backend"}


@app.get("/api/presets")
def get_presets():
    custom_sfx = []
    if os.path.isdir(SFX_DIR):
        custom_sfx = sorted([
            os.path.splitext(f)[0]
            for f in os.listdir(SFX_DIR)
            if f.lower().endswith((".mp3", ".wav", ".ogg", ".m4a"))
        ])
    return {
        "tones": [{"id": k, "label": v["label"]} for k, v in TONE_PRESETS.items()],
        "sfx_cues": [c for c in VALID_SFX_CUES if c != "none"],
        "custom_sfx_loaded": custom_sfx,
        "sfx_library": [{"id": k, "use_when": v} for k, v in available_real_sfx().items()],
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


_LABEL_RE = re.compile(r"^\s*[\(\[]?([^\s:\uff1a\-\u2013\u2014()\[\]\d]{1,24}(?:\s[^\s:\uff1a\-\u2013\u2014()\[\]\d]{1,24})?)[\)\]]?\s*[:\uff1a]\s+(?=\S)")


def split_utterances(text: str, max_chars: int = 220) -> list:
    """One entry per spoken line. Unlike chunk_text this never merges across line breaks, so two
    people's lines are never glued into a single voice."""
    out = []
    for raw_line in text.replace("||BREAK||", "\n").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if len(line) <= max_chars:
            out.append(line)
            continue
        out.extend(chunk_text(line, max_chars=max_chars))
    return out


def detect_speaker_labels(lines: list):
    """Returns (stripped_lines, speakers) when the script is written as 'Name: line'.
    Needs a label on at least half the lines and at least two different names, else (lines, None)."""
    labels = []
    for ln in lines:
        m = _LABEL_RE.match(ln)
        labels.append(m.group(1).strip().lower() if m else None)
    found = [l for l in labels if l]
    if len(found) * 2 < len(lines) or len(set(found)) < 2:
        return lines, None
    order = {}
    stripped, speakers, last = [], [], "A"
    for ln, lab in zip(lines, labels):
        if lab:
            if lab not in order:
                order[lab] = "AB"[len(order) % 2]
            last = order[lab]
            ln = _LABEL_RE.sub("", ln, count=1)
        stripped.append(ln)
        speakers.append(last)
    return stripped, speakers


def heuristic_emotion(text: str):
    """Cheap fallback when no Gemini key is configured: read emotion from punctuation."""
    t = text.strip()
    if "?!" in t or "!?" in t:
        return "surprised", 2
    if t.endswith("!") or "!" in t:
        return "excited", 2
    if "?" in t:
        return "confused", 1
    if t.endswith("...") or t.endswith("\u2026"):
        return "sad", 1
    return "neutral", 2


def direct_script(client, lines: list, target_lang: str, tone_key: str, dialogue: bool,
                  enable_sfx: bool, fixed_speakers=None) -> list:
    """
    One 'director' pass over the WHOLE script (so every decision sees the full story):
    per line -> speaker (A/B), emotion, intensity (1-3) and an optional sound effect.
    Always returns len(lines) dicts, falling back to punctuation heuristics if Gemini is unavailable.
    """
    n = len(lines)
    plan = []
    for i, ln in enumerate(lines):
        emo, inten = heuristic_emotion(ln)
        spk = fixed_speakers[i] if fixed_speakers else ("AB"[i % 2] if dialogue else "A")
        plan.append({"speaker": spk, "emotion": emo, "intensity": inten, "sfx": "none"})
    if not GEMINI_API_KEY or n == 0:
        return plan

    lang_name = LANG_NAMES.get(target_lang, target_lang)
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS["solo"])
    real = available_real_sfx()
    allowed_sfx = set(real) if real else set(VALID_SFX_CUES)
    allowed_sfx.discard("laugh")
    allowed_sfx.discard("none")

    if not enable_sfx:
        sfx_rule = '"sfx" must always be "none".'
    elif real:
        guide = "; ".join(f'"{k}" = {v}' for k, v in real.items())
        sfx_rule = (
            f'"sfx" is a sound effect played right AFTER that line. Allowed: {guide}, or "none". '
            f'Use them where the moment genuinely fits; across the whole script aim to use EACH available effect at '
            f'least once if it fits anywhere, roughly one effect per 3-5 lines at most. Never the same effect twice in a row, '
            f'never on line 1 or on the last line. Never use "laugh" (added automatically at the end).'
        )
    else:
        sfx_rule = (
            f'"sfx" is a sound effect played right AFTER that line, from {sorted(allowed_sfx)} or "none". '
            f'Use sparingly (about one per 4 lines), never on line 1 or the last line, never the same one twice in a row.'
        )

    speaker_rule = (
        '"speaker" is "A" or "B": two people are talking. Keep each character on the same letter for the whole script. '
        'Use names, quotation marks, dashes and who-is-replying logic to decide. Narration or description lines go to "A". '
        'Normally the two people alternate when it is a back-and-forth.'
        if dialogue and not fixed_speakers
        else '"speaker" must be "A" for every line.' if not dialogue
        else '"speaker" is already decided; copy it from the input.'
    )

    window = 40
    context_n = 3
    for start in range(0, n, window):
        end = min(n, start + window)
        numbered = "\n".join(
            f'{i + 1}. [{fixed_speakers[i]}] {lines[i]}' if fixed_speakers else f'{i + 1}. {lines[i]}'
            for i in range(start, end)
        )
        ctx = ""
        if start > 0:
            prev = "\n".join(f'{i + 1}. {lines[i]}' for i in range(max(0, start - context_n), start))
            ctx = f'Earlier lines (context only, do not output them):\n{prev}\n\n'
        prompt = (
            f'You are the director of a {preset["label"]} Reel{" with two people really talking" if dialogue else ""}. '
            f'Below are numbered lines of a {lang_name} script. For EVERY numbered line, decide how it should be performed, '
            f'judging the emotion from the situation in the whole story and not just from the words.\n'
            f'Return ONLY a JSON array with exactly {end - start} objects, in order, each: '
            f'{{"i": <line number>, "speaker": "A"|"B", "emotion": one of {EMOTIONS}, "intensity": 1|2|3, "sfx": <effect or "none">}}.\n'
            f'- {speaker_rule}\n'
            f'- "intensity": 1 subtle, 2 normal, 3 very strong. Vary it; a real conversation is not all the same level.\n'
            f'- {sfx_rule}\n\n{ctx}Lines:\n{numbered}'
        )
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
        for model in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                res = client.post(url, headers=headers, json=payload, timeout=60.0)
                if res.status_code != 200:
                    continue
                raw = res.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
                arr = json.loads(raw)
                if not isinstance(arr, list):
                    continue
                for pos, item in enumerate(arr):
                    if not isinstance(item, dict):
                        continue
                    try:
                        idx = int(item.get("i")) - 1
                    except (TypeError, ValueError):
                        idx = start + pos
                    if not (start <= idx < end):
                        idx = start + pos
                    if not (start <= idx < end):
                        continue
                    emo = str(item.get("emotion", "")).strip().lower()
                    if emo in EMOTION_PROSODY:
                        plan[idx]["emotion"] = emo
                    try:
                        plan[idx]["intensity"] = max(1, min(3, int(item.get("intensity", 2))))
                    except (TypeError, ValueError):
                        pass
                    if dialogue and not fixed_speakers:
                        spk = str(item.get("speaker", "")).strip().upper()
                        if spk in ("A", "B"):
                            plan[idx]["speaker"] = spk
                    cue = str(item.get("sfx", "none")).strip().lower()
                    if enable_sfx and cue in allowed_sfx:
                        plan[idx]["sfx"] = cue
                break
            except Exception:
                continue
    return plan


def apply_prosody(seg: AudioSegment, emotion: str, intensity: int, extra_pitch_st: float = 0.0) -> AudioSegment:
    """Shapes one spoken line (speed / pitch / loudness) to its emotion. Falls back to the untouched line on any error."""
    prof = EMOTION_PROSODY.get(emotion, EMOTION_PROSODY["neutral"])
    k = {1: 0.6, 2: 1.0, 3: 1.4}.get(intensity, 1.0)
    speed = max(0.8, min(1.25, 1.0 + (prof["speed"] - 1.0) * k))
    st = max(-4.0, min(4.0, prof["pitch"] * k + extra_pitch_st))
    gain = prof["gain"] * k
    if abs(speed - 1.0) < 0.01 and abs(st) < 0.05:
        return seg.apply_gain(gain) if gain else seg
    in_path = os.path.join(OUTPUT_DIR, f"pros_{uuid.uuid4().hex[:8]}_in.wav")
    out_path = os.path.join(OUTPUT_DIR, f"pros_{uuid.uuid4().hex[:8]}_out.wav")
    try:
        sr = seg.frame_rate
        pitch_ratio = 2 ** (st / 12.0)
        tempo = max(0.5, min(2.0, speed / pitch_ratio))
        seg.export(in_path, format="wav")
        subprocess.run(
            ["ffmpeg", "-y", "-i", in_path, "-af",
             f"asetrate={int(sr * pitch_ratio)},aresample={sr},atempo={tempo:.4f}", "-ar", str(sr), "-ac", "1", out_path],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )
        shaped = AudioSegment.from_wav(out_path)
        return shaped.apply_gain(gain) if gain else shaped
    except Exception:
        return seg.apply_gain(gain) if gain else seg
    finally:
        for pth in (in_path, out_path):
            if os.path.exists(pth):
                try:
                    os.remove(pth)
                except OSError:
                    pass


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
    """Calls Bodhan Indic-Speak with clean {"lang": target_lang} instructions and automatic retry."""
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


def analyze_chunk_for_reel(
    client: httpx.Client,
    text_chunk: str,
    target_lang: str,
    visual_style: str,
    tone_key: str,
    num_scenes: int,
    want_video: bool,
    enable_sfx: bool,
    two_people: bool = False,
) -> dict:
    """
    Single Gemini call per chunk that returns:
    1. romanized_text: Spoken words written in English letters (e.g., "Pura packet tod do") for SRT/burned captions.
    2. sfx_cue: Script-aware sound effect ("laugh", "vine_boom", "shock", "bruh", "cricket", "rimshot", "applause", "wow", "pop", or "none").
    3. scene_prompts: List of 2D cartoon illustration prompts (if want_video is True).
    """
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS["solo"])
    lang_name = LANG_NAMES.get(target_lang, target_lang)
    style_tail = f"{preset['visual_direction']}, {CARTOON_BASE_STYLE}"

    fallback_angles = [
        f"Medium-wide 2D cartoon shot, expressive Indian character in a lively everyday scene, {style_tail}",
        f"Close-up 2D cartoon reaction shot, exaggerated facial expression and hand gesture, {style_tail}",
        f"Dynamic two-shot 2D cartoon frame, animated conversation and storytelling pose, {style_tail}",
    ]
    fallback_scenes = [fallback_angles[i % len(fallback_angles)] for i in range(max(num_scenes, 1))]
    default_sfx = "none"

    result = {
        "romanized_text": text_chunk,
        "sfx_cue": default_sfx,
        "scene_prompts": fallback_scenes if want_video else [],
    }

    if not GEMINI_API_KEY:
        return result

    models = ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }

    real = available_real_sfx()
    if real:
        guide = "; ".join(f'"{k}" = {v}' for k, v in real.items())
        sfx_instruction = (
            f'Pick a sound effect ONLY if this line clearly lands a moment that matches one of these: {guide}. '
            f'Most lines need NO effect, so use "none" unless the match is obvious. '
            f'Never choose "laugh" (a laugh is added automatically at the very end of the video).'
            if enable_sfx
            else 'Set "sfx_cue" to "none".'
        )
    else:
        sfx_instruction = (
            f'Choose the best trending Reel sound effect for this line from {VALID_SFX_CUES}. '
            f'Use "rimshot" for punchlines, "vine_boom" or "shock" for sudden twists, '
            f'"bruh" or "cricket" for awkward moments, "wow" or "applause" for impressive moments, '
            f'"pop" for quick tips, or "none" if no SFX fits.'
            if enable_sfx
            else 'Set "sfx_cue" to "none".'
        )

    scene_instruction = (
        f'Also create "scene_prompts": an array of {num_scenes} distinct English 2D cartoon illustration prompts '
        f'(tone: "{preset["label"]}", theme: "{visual_style}") acting out this narration across {num_scenes} sequential shots '
        f'(e.g., medium shot then expressive close-up reaction). Cute 2D flat-vector Indian cartoon characters, bold black outlines, '
        f'clear expressions, colorful simple background, 20-35 words each, strictly NO photorealism, NO 3D, NO text/letters.'
        + (' Two distinct cartoon characters are having a conversation in every shot; show the one speaking this line mid-speech and the other reacting.' if two_people else '')
        if want_video
        else 'Set "scene_prompts" to [].'
    )

    prompt_text = (
        f'Analyze this spoken {lang_name} Reel narration line and return ONLY a valid JSON object with keys '
        f'"romanized_text", "sfx_cue", and "scene_prompts".\n'
        f'1. "romanized_text": Transliterate the EXACT spoken {lang_name} words into casual English letters (Hinglish/Romanized script) '
        f'so viewers read the {lang_name} words in English letters (example: "पूरा पैकेट तोड़ दो" -> "Pura packet tod do"). '
        f'Do NOT translate into English meaning—keep the exact spoken {lang_name} words in English letters.\n'
        f'2. "sfx_cue": {sfx_instruction}\n'
        f'3. {scene_instruction}\n\n'
        f'Spoken narration: {text_chunk}'
    )

    payload = {"contents": [{"parts": [{"text": prompt_text}]}]}

    for model in models:
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            res = client.post(url, headers=headers, json=payload, timeout=30.0)
            if res.status_code == 200:
                data = res.json()
                raw = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.MULTILINE).strip()
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    rom = str(parsed.get("romanized_text", "")).strip()
                    if rom:
                        result["romanized_text"] = rom

                    cue = str(parsed.get("sfx_cue", "none")).strip().lower()
                    allowed = set(real) if real else set(VALID_SFX_CUES)
                    allowed.discard("laugh")
                    if enable_sfx and cue in allowed:
                        result["sfx_cue"] = cue
                    elif not enable_sfx:
                        result["sfx_cue"] = "none"

                    if want_video and isinstance(parsed.get("scene_prompts"), list):
                        cleaned = [str(p).strip() for p in parsed["scene_prompts"] if str(p).strip()]
                        if cleaned:
                            while len(cleaned) < num_scenes:
                                cleaned.append(fallback_scenes[len(cleaned)])
                            result["scene_prompts"] = [
                                f"{p}, {CARTOON_BASE_STYLE}" for p in cleaned[:num_scenes]
                            ]
                    return result
        except Exception:
            continue

    return result


def get_or_generate_sfx(cue: str, max_ms: int = 2200) -> AudioSegment | None:
    """
    Loads a sound effect for the given cue:
    1. First checks your repo's `sfx/` folder (e.g., `sfx/outro_laugh.mp3`, `sfx/laugh.mp3`, `sfx/vine_boom.mp3`).
       Drop any trending Indian meme MP3s/WAVs into `sfx/` and they will automatically be used!
    2. Otherwise synthesizes a crisp, punchy built-in sound effect with FFmpeg (cached per session).
    """
    cue = (cue or "none").lower().strip()
    if cue == "none":
        return None

    # 1. Check custom user-provided SFX in repo's sfx/ folder
    custom_path = find_sfx_file(cue)
    if custom_path:
        key = (custom_path, max_ms)
        if key not in _SFX_FILE_CACHE:
            seg = AudioSegment.from_file(custom_path).set_channels(1)[:max_ms].fade_out(150)
            _SFX_FILE_CACHE[key] = level_sfx(seg, SFX_TARGET_DBFS)
        return _SFX_FILE_CACHE[key]

    # 2. Check synthesized cache
    cached_wav = os.path.join(SFX_CACHE_DIR, f"{cue}.wav")
    if os.path.exists(cached_wav):
        return level_sfx(AudioSegment.from_wav(cached_wav), SFX_TARGET_DBFS)

    # 3. Synthesize recognizable built-in SFX via FFmpeg lavfi
    expr_map = {
        "vine_boom": (
            "aevalsrc='0.9*sin(2*PI*(95*exp(-3.2*t)+32)*t)*exp(-3.5*t)"
            "+0.25*sin(2*PI*45*t)*exp(-4*t)':s=24000:d=1.0"
        ),
        "shock": (
            "aevalsrc='0.45*(sin(2*PI*220*t)+sin(2*PI*311*t)+sin(2*PI*466*t)+sin(2*PI*622*t))"
            "*exp(-2.8*t)':s=24000:d=1.1"
        ),
        "laugh": (
            "aevalsrc='0.55*sin(2*PI*(420-80*t+65*sin(2*PI*7.5*t))*t)"
            "*abs(sin(2*PI*3.8*t))*exp(-1.1*t)':s=24000:d=1.25"
        ),
        "bruh": (
            "aevalsrc='0.75*sin(2*PI*(190-95*t)*t)*exp(-2.0*t)"
            "+0.2*sin(2*PI*(380-190*t)*t)*exp(-2.6*t)':s=24000:d=0.85"
        ),
        "cricket": (
            "aevalsrc='0.35*sin(2*PI*4200*t)*gt(sin(2*PI*18*t),0)"
            "*gt(sin(2*PI*2.2*t),0.2)*exp(-0.6*t)':s=24000:d=1.3"
        ),
        "rimshot": (
            "aevalsrc='0.7*sin(2*PI*160*exp(-12*t)*t)*exp(-14*t)*lt(t,0.18)"
            "+0.7*sin(2*PI*120*exp(-10*(t-0.22))*(t-0.22))*exp(-12*(t-0.22))*between(t,0.22,0.42)"
            "+0.35*(random(0)*2-1)*exp(-5*(t-0.46))*gt(t,0.46)':s=24000:d=1.0"
        ),
        "applause": (
            "aevalsrc='0.35*(random(0)*2-1)*(0.5+0.5*sin(2*PI*11*t))*exp(-1.2*t)':s=24000:d=1.3"
        ),
        "wow": (
            "aevalsrc='0.5*(sin(2*PI*(330+220*sin(2*PI*0.7*t))*t)"
            "+0.5*sin(2*PI*(660+440*sin(2*PI*0.7*t))*t))*exp(-1.8*t)':s=24000:d=0.95"
        ),
        "pop": (
            "aevalsrc='0.8*sin(2*PI*(320+900*t)*t)*exp(-18*t)':s=24000:d=0.22"
        ),
    }

    lavfi = expr_map.get(cue, expr_map["pop"])
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", lavfi, "-ar", "24000", "-ac", "1", cached_wav],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return level_sfx(AudioSegment.from_wav(cached_wav), SFX_TARGET_DBFS)
    except Exception:
        return None


def get_outro_laugh_sfx() -> AudioSegment | None:
    """
    Loads the signature outro laugh played at the end of every video reel.
    Checks `sfx/outro_laugh.(mp3|wav|ogg|m4a)` first, then `sfx/laugh.*`, then built-in laugh.
    """
    for base in ("outro_laugh_adult", "outro_laugh", "laugh"):
        p = find_sfx_file(base)
        if p:
            seg = AudioSegment.from_file(p).set_channels(1)[:5000].fade_out(250)
            return level_sfx(seg, OUTRO_LAUGH_DBFS)
    return get_or_generate_sfx("laugh", max_ms=5000)


def format_srt_time(ms: int) -> str:
    ms = max(0, int(ms))
    hours = ms // 3600000
    ms %= 3600000
    minutes = ms // 60000
    ms %= 60000
    seconds = ms // 1000
    millis = ms % 1000
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    hours = ms // 3600000
    ms %= 3600000
    minutes = ms // 60000
    ms %= 60000
    seconds = ms // 1000
    centis = (ms % 1000) // 10
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


def build_subtitle_entries(chunk_timings: list, max_words_per_caption: int = 4) -> list:
    """
    Splits each chunk's Romanized (Hinglish) text into punchy 3-4 word Reel captions
    and distributes each chunk's exact spoken millisecond duration proportionally.
    """
    entries = []
    for item in chunk_timings:
        text = re.sub(r'\s+', ' ', item["text"]).strip()
        start_ms = item["start_ms"]
        end_ms = item["end_ms"]
        dur_ms = max(end_ms - start_ms, 300)

        words = text.split(" ")
        if not words or not text:
            continue

        groups = []
        for i in range(0, len(words), max_words_per_caption):
            groups.append(" ".join(words[i:i + max_words_per_caption]))

        total_chars = sum(max(len(g), 1) for g in groups)
        cursor = start_ms
        for idx, grp in enumerate(groups):
            if idx == len(groups) - 1:
                seg_end = end_ms
            else:
                share = int(dur_ms * (max(len(grp), 1) / total_chars))
                seg_end = min(end_ms, cursor + max(share, 250))
            entries.append({
                "start_ms": cursor,
                "end_ms": max(seg_end, cursor + 200),
                "text": grp,
            })
            cursor = seg_end
    return entries


def write_srt_and_ass(entries: list, srt_path: str, ass_path: str):
    """Writes both a standard downloadable .srt file and a styled 720x1280 Reel .ass file."""
    with open(srt_path, "w", encoding="utf-8") as f:
        for i, e in enumerate(entries, start=1):
            f.write(f"{i}\n")
            f.write(f"{format_srt_time(e['start_ms'])} --> {format_srt_time(e['end_ms'])}\n")
            f.write(f"{e['text']}\n\n")

    ass_header = """[Script Info]
ScriptType: v4.00+
PlayResX: 720
PlayResY: 1280
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: ReelCap,DejaVu Sans,54,&H0000FFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,5,2,2,40,40,210,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(ass_header)
        # quick "pop" entrance: fade in while scaling 90% -> 106% -> 100%
        POP = r"{\fad(50,40)\fscx90\fscy90\t(0,110,\fscx106\fscy106)\t(110,200,\fscx100\fscy100)}"
        for e in entries:
            safe_txt = e["text"].replace("{", "(").replace("}", ")").replace("\n", "\\N")
            f.write(
                f"Dialogue: 0,{format_ass_time(e['start_ms'])},{format_ass_time(e['end_ms'])},ReelCap,,0,0,0,,{POP}{safe_txt}\n"
            )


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


# Camera moves per tone: energetic for comedy/sales, slow and gentle for devotional.
# "zoom" is the max extra zoom; "order" cycles through the 8 moves so no two neighbouring scenes feel alike.
TONE_MOTION = {
    "comedy":       {"zoom": 0.20, "order": [6, 0, 4, 2, 7, 3, 1, 5]},
    "sales":        {"zoom": 0.18, "order": [6, 2, 0, 4, 3, 7, 1, 5]},
    "motivational": {"zoom": 0.16, "order": [0, 7, 4, 6, 2, 1, 3, 5]},
    "solo":         {"zoom": 0.14, "order": [0, 2, 7, 1, 3, 4, 5, 6]},
    "devotional":   {"zoom": 0.09, "order": [0, 1, 5, 2, 3, 7]},
}


def render_ken_burns_clip(img_path: str, duration: float, clip_index: int, output_clip: str, tone_key: str = "solo"):
    """
    Renders one HD 720x1280 animated clip with an eased (smooth start/stop) camera move.
    The still is upscaled 3x first so zoompan has sub-pixel headroom; this removes the shaky,
    pixel-stepping look of a low-res zoompan. Moves are picked per tone (see TONE_MOTION).
    """
    fps = 24
    n = max(int(round(duration * fps)), fps)
    cfg = TONE_MOTION.get(tone_key, TONE_MOTION["solo"])
    move = cfg["order"][clip_index % len(cfg["order"])]
    zmax = cfg["zoom"]
    pan_z = 1 + max(0.12, zmax * 0.8)
    ease = f"(1-cos(PI*on/{n}))/2"
    cx = "iw/2-(iw/zoom/2)"
    cy = "ih/2-(ih/zoom/2)"

    if move == 0:    # slow push-in
        z, x, y = f"1+{zmax}*{ease}", cx, cy
    elif move == 1:  # pull-out reveal
        z, x, y = f"1+{zmax}*(1-{ease})", cx, cy
    elif move == 2:  # pan left to right
        z, x, y = f"{pan_z:.3f}", f"(iw-iw/zoom)*{ease}", cy
    elif move == 3:  # pan right to left
        z, x, y = f"{pan_z:.3f}", f"(iw-iw/zoom)*(1-{ease})", cy
    elif move == 4:  # diagonal drift while pushing in
        z, x, y = f"1+{zmax}*{ease}", f"(iw-iw/zoom)*(0.35+0.4*{ease})", f"(ih-ih/zoom)*(0.7-0.4*{ease})"
    elif move == 5:  # gentle tilt down
        z, x, y = f"{pan_z:.3f}", cx, f"(ih-ih/zoom)*{ease}"
    elif move == 6:  # punch-in: fast hit then slow settle (reaction beats)
        z, x, y = f"1+{zmax}*(1-exp(-7*on/{n}))", cx, cy
    else:            # push-in toward the upper third where cartoon faces usually are
        z, x, y = f"1+{zmax}*{ease}", cx, "(ih-ih/zoom)*0.3"

    vf = (
        "scale=2160:3840:force_original_aspect_ratio=increase:flags=lanczos,crop=2160:3840,"
        "unsharp=5:5:0.5:5:5:0.0,"
        f"zoompan=z='{z}':x='{x}':y='{y}':d={n}:s=720x1280:fps={fps},"
        "eq=saturation=1.12:contrast=1.04,format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-i", img_path, "-vf", vf,
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-threads", "1", "-an", output_clip,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _xfade_chain(inputs: list, durs: list, transitions: list, counter: int, fade: float, out_path: str) -> int:
    """
    Cross-fades `inputs` in order. durs[i] is the visible length of input i excluding the trailing
    `fade` overlap (every input except the last carries that extra tail). Returns the updated transition counter.
    """
    if len(inputs) == 1:
        shutil.copyfile(inputs[0], out_path)
        return counter
    in_args = []
    for p in inputs:
        in_args.extend(["-i", p])
    filters = []
    offset = durs[0]
    prev = "0:v"
    for i in range(1, len(inputs)):
        trans = transitions[counter % len(transitions)]
        counter += 1
        filters.append(
            f"[{prev}][{i}:v]xfade=transition={trans}:duration={fade}:offset={offset:.3f}[xf{i}]"
        )
        prev = f"xf{i}"
        if i < len(inputs) - 1:
            offset += durs[i]
    filters.append(f"[{prev}]format=yuv420p[vout]")
    subprocess.run([
        "ffmpeg", "-y", *in_args,
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-threads", "1", "-an", out_path,
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return counter


def build_reel_video(
    image_paths: list,
    durations: list,
    audio_path: str,
    output_mp4: str,
    job_id: str,
    transitions: list,
    ass_path: str | None = None,
    tone_key: str = "solo",
):
    """
    Low-RAM Reel pipeline:
    1. Renders each scene with an eased, tone-matched camera move (sequentially).
    2. Cross-fades scenes in small batches, then cross-fades the batches together, so every
       scene boundary uses the same tone-matched transition (no black dips between batches).
    3. Muxes the mastered audio and burns the animated Hinglish captions.
    """
    fade = 0.55
    batch_size = 3
    temp_files = []
    batch_paths, batch_durs = [], []
    stitched_video = os.path.join(OUTPUT_DIR, f"{job_id}_stitched.mp4")
    stitched_no_sub = os.path.join(OUTPUT_DIR, f"{job_id}_nosub.mp4")

    try:
        total = len(image_paths)
        durs = [max(d, 1.6) for d in durations]
        counter = 0

        for b_start in range(0, total, batch_size):
            idxs = list(range(b_start, min(b_start + batch_size, total)))
            clips = []
            for gi in idxs:
                # every clip except the very last one carries a tail for the cross-fade
                render_dur = durs[gi] + (fade if gi < total - 1 else 0.0)
                clip_path = os.path.join(OUTPUT_DIR, f"{job_id}_kb_{gi}.mp4")
                render_ken_burns_clip(image_paths[gi], render_dur, gi, clip_path, tone_key)
                clips.append(clip_path)
                temp_files.append(clip_path)

            batch_out = os.path.join(OUTPUT_DIR, f"{job_id}_batch_{b_start}.mp4")
            counter = _xfade_chain(clips, [durs[i] for i in idxs], transitions, counter, fade, batch_out)
            for cp in clips:
                if os.path.exists(cp):
                    os.remove(cp)
            batch_paths.append(batch_out)
            batch_durs.append(sum(durs[i] for i in idxs))
            temp_files.append(batch_out)

        temp_files.extend([stitched_video, stitched_no_sub])
        _xfade_chain(batch_paths, batch_durs, transitions, counter, fade, stitched_video)

        subprocess.run([
            "ffmpeg", "-y",
            "-i", stitched_video,
            "-i", audio_path,
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-threads", "1",
            "-shortest",
            "-movflags", "+faststart",
            stitched_no_sub,
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # Burn styled Hinglish captions into the Reel video (safe fallback if libass/fonts missing)
        if ass_path and os.path.exists(ass_path):
            escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")
            try:
                subprocess.run([
                    "ffmpeg", "-y",
                    "-i", stitched_no_sub,
                    "-vf", f"ass={escaped_ass}",
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "20",
                    "-c:a", "copy",
                    "-threads", "1",
                    "-movflags", "+faststart",
                    output_mp4,
                ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                shutil.copyfile(stitched_no_sub, output_mp4)
        else:
            shutil.copyfile(stitched_no_sub, output_mp4)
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
    enable_sfx: bool = True,
    burn_subtitles: bool = True,
    dialogue: bool = False,
    voice2: str = "",
):
    try:
        tone_key = reel_tone.lower().strip()
        if tone_key not in TONE_PRESETS:
            tone_key = "solo"
        preset = TONE_PRESETS[tone_key]
        use_sfx = enable_sfx and preset.get("default_sfx_allowed", True)

        JOBS[job_id]["status"] = "extracting"
        raw_text, already_in_target = extract_text(book_path, book_name, target_lang)
        chunks = split_utterances(raw_text) if dialogue else chunk_text(raw_text)
        if preview:
            chunks = chunks[:DIALOGUE_PREVIEW_LINES if dialogue else 3]
        fixed_speakers = None
        if dialogue:
            chunks, fixed_speakers = detect_speaker_labels(chunks)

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

        intro_ms = 800 if tone_key in ("comedy", "sales") else 2000
        outro_ms = 1500 if tone_key in ("comedy", "sales") else 3000

        full_narration = AudioSegment.empty()
        base_pause_ms = preset["pause_ms"]
        image_paths = []
        scene_durations = []
        chunk_timings = []
        sfx_events = []  # list of (position_ms, cue_name)
        sfx_counts = {}
        last_sfx_cue, last_sfx_pos = None, -10**9
        max_per_cue = 2 if len(chunks) <= 12 else 3  # per effect
        last_idx = len(chunks) - 1

        voice_b = voice2.strip() if (voice2 or "").strip() else voice
        two_voices = dialogue and voice_b != voice

        with httpx.Client(timeout=60.0) as client:
            # Director pass over the whole script: speaker, emotion and sound-effect plan per line
            plan = direct_script(client, chunks, target_lang, tone_key, dialogue, use_sfx, fixed_speakers)

            for idx, chunk in enumerate(chunks):
                JOBS[job_id]["current"] = idx + 1
                text_to_speak = chunk
                line_plan = plan[idx]
                speaker = line_plan["speaker"]
                line_voice = voice_b if (dialogue and speaker == "B") else voice
                prof = EMOTION_PROSODY.get(line_plan["emotion"], EMOTION_PROSODY["neutral"])
                pause_base = min(base_pause_ms, DIALOGUE_BASE_PAUSE_MS) if dialogue else base_pause_ms
                line_pause_ms = int(pause_base * prof["pause"])

                if mode == "translate" and not already_in_target:
                    text_to_speak = translate_chunk(client, chunk, target_lang, translate_headers, tone_key)

                # Narration via Bodhan Indic-Speak (clean lang-only instructions + retry)
                wav_bytes = synthesize_bodhan_tts(client, text_to_speak, line_voice, target_lang, headers)

                wav_path = os.path.join(OUTPUT_DIR, f"{job_id}_{idx}.wav")
                with open(wav_path, "wb") as f:
                    f.write(wav_bytes)

                seg = AudioSegment.from_wav(wav_path)
                os.remove(wav_path)

                # Shape the delivery to this line's emotion; give speaker B a distinct pitch if both share a voice
                extra_pitch = SPEAKER_B_PITCH_ST if (dialogue and speaker == "B" and not two_voices) else 0.0
                seg = apply_prosody(seg, line_plan["emotion"], line_plan["intensity"], extra_pitch)

                seg_ms = len(seg)
                num_scenes = 0
                if output_format == "video":
                    approx_sec = (seg_ms + line_pause_ms) / 1000.0
                    num_scenes = max(1, min(3, int(round(approx_sec / preset["scene_cut_sec"]))))
                    if approx_sec >= 4.0 and num_scenes < 2:
                        num_scenes = 2

                # Single Gemini call: Hinglish/Romanized SRT + script-aware SFX cue + 2D cartoon scene prompts
                analysis = analyze_chunk_for_reel(
                    client=client,
                    text_chunk=text_to_speak,
                    target_lang=target_lang,
                    visual_style=visual_style,
                    tone_key=tone_key,
                    num_scenes=num_scenes,
                    want_video=(output_format == "video"),
                    enable_sfx=False,  # sound effects are planned by the director pass
                    two_people=dialogue,
                )

                # Record exact spoken start/end timestamps (offset by intro_ms for final audio)
                chunk_start_ms = intro_ms + len(full_narration)
                chunk_end_ms = chunk_start_ms + seg_ms
                chunk_timings.append({
                    "start_ms": chunk_start_ms,
                    "end_ms": chunk_end_ms,
                    "text": analysis["romanized_text"],
                })

                # If an SFX cue triggers on this punchline, give it breathing room right after speech
                # Placement rules: skip the hook (first line) and the last line (the outro laugh owns the ending),
                # no back-to-back repeats, minimum spacing, and a cap per effect so it never feels spammy.
                cue = line_plan["sfx"] if use_sfx else "none"
                effective_pause_ms = line_pause_ms
                sfx_seg = None
                if (
                    use_sfx and cue != "none"
                    and 0 < idx < last_idx
                    and cue != last_sfx_cue
                    and sfx_counts.get(cue, 0) < max_per_cue
                    and (chunk_end_ms - last_sfx_pos) >= SFX_MIN_GAP_MS
                ):
                    sfx_seg = get_or_generate_sfx(cue)
                if sfx_seg is not None:
                    sfx_events.append((chunk_end_ms + 80, cue))
                    sfx_counts[cue] = sfx_counts.get(cue, 0) + 1
                    last_sfx_cue, last_sfx_pos = cue, chunk_end_ms
                    effective_pause_ms = max(line_pause_ms, min(1200, int(len(sfx_seg) * 0.7)))

                full_narration += seg + AudioSegment.silent(duration=effective_pause_ms)
                chunk_sec = (seg_ms + effective_pause_ms) / 1000.0

                # Auto-generate multiple synced 2D cartoon frames per chunk
                if output_format == "video" and analysis["scene_prompts"]:
                    per_scene_sec = chunk_sec / len(analysis["scene_prompts"])
                    for s_idx, prompt in enumerate(analysis["scene_prompts"]):
                        img_path = os.path.join(OUTPUT_DIR, f"{job_id}_scene_{idx}_{s_idx}.jpg")
                        generate_pollinations_image(client, prompt, img_path)
                        image_paths.append(img_path)
                        scene_durations.append(per_scene_sec)

        # Build synced Hinglish SRT + ASS captions
        srt_entries = build_subtitle_entries(chunk_timings)
        out_srt = os.path.join(OUTPUT_DIR, f"{job_id}.srt")
        out_ass = os.path.join(OUTPUT_DIR, f"{job_id}.ass")
        write_srt_and_ass(srt_entries, out_srt, out_ass)
        JOBS[job_id]["srt_file"] = out_srt
        JOBS[job_id]["has_srt"] = True
        JOBS[job_id]["sfx_used"] = [cue for _, cue in sfx_events]

        JOBS[job_id]["status"] = "mixing"

        # Load signature outro laugh for every video reel and ensure outro_ms fits it cleanly
        outro_laugh = get_outro_laugh_sfx() if output_format == "video" else None
        if outro_laugh is not None:
            outro_ms = max(outro_ms, len(outro_laugh) + 400)

        bgm = AudioSegment.from_file(bgm_path) + bgm_db
        total_ms = len(full_narration) + intro_ms + outro_ms
        bgm_looped = (
            (bgm * ((total_ms // len(bgm)) + 1))[:total_ms]
            .fade_in(min(intro_ms, 1500))
            .fade_out(min(outro_ms, 2500))
        )
        final_audio = bgm_looped.overlay(full_narration, position=intro_ms)

        # Overlay script-aware laugh & meme sound effects at exact punchline timestamps
        for pos_ms, cue in sfx_events:
            sfx_seg = get_or_generate_sfx(cue)
            if sfx_seg is not None:
                sfx_seg = sfx_seg - 2  # levelled already; small trim keeps narration clear
                final_audio = final_audio.overlay(sfx_seg, position=min(pos_ms, max(0, len(final_audio) - 200)))

        # Always overlay the signature laugh sound at the end of every video reel
        if outro_laugh is not None:
            outro_pos = intro_ms + len(full_narration)
            final_audio = final_audio.overlay(outro_laugh, position=outro_pos)

        out_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}.mp3")
        final_audio.export(out_mp3, format="mp3", bitrate="192k")

        # Free pydub RAM before FFmpeg starts (critical on Render 512 MB free tier)
        del full_narration, bgm, bgm_looped, final_audio, outro_laugh
        gc.collect()

        if output_format == "video" and image_paths:
            JOBS[job_id]["status"] = "rendering_video"
            scene_durations[0] += intro_ms / 1000.0
            scene_durations[-1] += outro_ms / 1000.0
            out_mp4 = os.path.join(OUTPUT_DIR, f"{job_id}.mp4")
            build_reel_video(
                image_paths=image_paths,
                durations=scene_durations,
                audio_path=out_mp3,
                output_mp4=out_mp4,
                job_id=job_id,
                transitions=preset["transitions"],
                ass_path=out_ass if burn_subtitles else None,
                tone_key=tone_key,
            )
            for p in image_paths:
                if os.path.exists(p):
                    os.remove(p)
            if os.path.exists(out_ass):
                os.remove(out_ass)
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
    enable_sfx: bool = Form(True),
    burn_subtitles: bool = Form(True),
    dialogue: bool = Form(False),
    voice2: str = Form(""),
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

    JOBS[job_id] = {"status": "queued", "current": 0, "total": 0, "has_srt": False}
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
        enable_sfx,
        burn_subtitles,
        dialogue,
        voice2,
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


@app.get("/api/download-srt/{job_id}")
def download_srt(job_id: str):
    job = JOBS.get(job_id)
    if not job or not job.get("srt_file") or not os.path.exists(job["srt_file"]):
        raise HTTPException(status_code=404, detail="SRT file not ready")
    return FileResponse(
        job["srt_file"],
        media_type="application/x-subrip",
        filename=f"Reel_{job_id}_Hinglish.srt",
    )
