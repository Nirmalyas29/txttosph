import os
import re
import base64
import hmac
import gc
import json
import math
import uuid
import time
import random
import shutil
import difflib
import tempfile
import subprocess
import urllib.parse
import httpx
from typing import Optional
from pydantic import BaseModel
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydub import AudioSegment

app = FastAPI(title="Indic Book-to-AudioStory & Animated Reel Backend")

ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()
] or ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _clean_env(*names: str, default: str = "") -> str:
    for n in names:
        val = (os.getenv(n) or "").strip().strip('"').strip("'")
        if val:
            return val
    return default


def _env_key_list(*names: str, numbered_prefixes: tuple[str, ...] = ()) -> list[str]:
    """Read one or more secrets from comma/semicolon/newline lists and numbered env vars."""
    values = []
    seen = set()
    for name in names:
        raw = os.getenv(name, "")
        for value in re.split(r"[,;\r\n]+", raw):
            cleaned = value.strip().strip('"').strip("'")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                values.append(cleaned)
    for prefix in numbered_prefixes:
        for index in range(1, 21):
            # Render accepts environment-variable names containing hyphens; support
            # both common numbered forms, e.g. GEMINI_API_KEY_2 and GEMINI_API_KEY-2.
            for separator in ("_", "-"):
                cleaned = (os.getenv(f"{prefix}{separator}{index}") or "").strip().strip('"').strip("'")
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    values.append(cleaned)
    return values


def _get_gemini_image_keys() -> list[str]:
    return _env_key_list("GEMINI_API_KEYS", "GEMINI_API_KEY", numbered_prefixes=("GEMINI_API_KEY",))


def _get_gemini_video_keys() -> list[str]:
    return _env_key_list(
        "GEMINI_VIDEO_API_KEYS", "GEMINI_VIDEO_API_KEY", "GEMINI_API_KEYS", "GEMINI_API_KEY",
        numbered_prefixes=("GEMINI_VIDEO_API_KEY", "GEMINI_API_KEY"),
    )


def _get_cf_tokens() -> list[str]:
    return _env_key_list(
        "CF_API_TOKENS", "CLOUDFLARE_API_TOKENS", "CF_API_TOKEN", "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_WORKERS_AI_TOKEN", "CF_WORKERS_AI_TOKEN", "CLOUDFLARE_AI_TOKEN",
        "CF_AI_TOKEN", "CLOUDFLARE_TOKEN", "CF_TOKEN",
        numbered_prefixes=("CF_API_TOKEN",),
    )


def _get_hf_tokens() -> list[str]:
    return _env_key_list(
        "HF_TOKENS", "HF_TOKEN", "HUGGINGFACE_TOKEN", "HUGGINGFACE_API_KEY",
        "HUGGINGFACE_API_TOKEN", "HUGGINGFACEHUB_API_TOKEN",
        numbered_prefixes=("HF_TOKEN",),
    )


def _image_provider_order() -> list[str]:
    """Return the failover order, honoring an optional Render preference."""
    providers = ["cloudflare", "gemini", "huggingface"]
    preferred = _clean_env("IMAGE_PROVIDER", default="auto").lower()
    if preferred in providers:
        return [preferred] + [name for name in providers if name != preferred]
    return providers


def _load_dotenv_files():
    """Loads any .env / .env.local file if present so Render Secret Files or local .env work automatically."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base_dir, ".env"),
        os.path.join(base_dir, ".env.local"),
        "/etc/secrets/.env",
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as ef:
                for raw_line in ef:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if line.startswith("export "):
                        line = line[7:].strip()
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and v and not os.getenv(k):
                        os.environ[k] = v
        except Exception:
            pass


_load_dotenv_files()


def _get_cf_credentials() -> tuple[str, str]:
    """Dynamically resolves Cloudflare Account ID & API Token from all common env var names."""
    acc = _clean_env(
        "CF_ACCOUNT_ID",
        "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_ACC_ID",
        "CF_ACC_ID",
        "ACCOUNT_ID",
    )
    # A plural list is supported for image generation; return its first item for
    # older code paths that still expect one Cloudflare token.
    tokens = _get_cf_tokens()
    tok = tokens[0] if tokens else ""
    return acc, tok


def _get_hf_token() -> str:
    return _clean_env(
        "HF_TOKEN",
        "HUGGINGFACE_TOKEN",
        "HUGGINGFACE_API_KEY",
        "HUGGINGFACE_API_TOKEN",
        "HUGGINGFACEHUB_API_TOKEN",
    )


BODHAN_API_KEY = _clean_env("BODHAN_API_KEY")
BODHAN_TRANSLATE_KEY = _clean_env("BODHAN_TRANSLATE_KEY")
TEAM_PASSCODE = _clean_env("TEAM_PASSCODE")
GEMINI_API_KEY = _clean_env("GEMINI_API_KEY")
HF_TOKEN = _get_hf_token()
CF_ACCOUNT_ID, CF_API_TOKEN = _get_cf_credentials()




MYTHOLOGY_KEYWORDS = (
    "mythology", "mythological", "mahabharat", "ramayan", "krishna", "shiva", "mahadev",
    "vishnu", "brahma", "hanuman", "durga", "kali", "ganesh", "arjun", "karna", "bhishma",
    "bhagavad", "gita", "puran", "ved", "devotional", "bhakti", "dharma",
    "महाभारत", "रामायण", "कृष्ण", "शिव", "महादेव", "विष्णु", "हनुमान", "दुर्गा", "पौराणिक", "धर्म", "अर्जुन", "कर्ण",
)


def is_mythology_context(idea: str, tone_key: str, visual_style: str) -> bool:
    if tone_key == "devotional" or "mytholog" in (visual_style or "").lower():
        return True
    low = (idea or "").lower()
    return any(kw in low for kw in MYTHOLOGY_KEYWORDS)

def _authorized(x_passcode: str) -> bool:
    # Fail closed when the operator has not configured a shared secret.
    return bool(TEAM_PASSCODE) and hmac.compare_digest(x_passcode or "", TEAM_PASSCODE)

JOBS = {}  # In-memory job tracker (swap with Upstash Redis when scaling)
MAX_RETAINED_JOBS = 10


def _prune_old_jobs():
    """Keep disk and RAM bounded on Render by removing the oldest finished jobs."""
    finished = [
        jid for jid, j in JOBS.items()
        if j.get("status") in ("completed", "failed")
    ]
    while len(finished) > MAX_RETAINED_JOBS:
        oldest = finished.pop(0)
        job = JOBS.pop(oldest, None)
        if not job:
            continue
        for key in ("file", "srt_file", "audio_file", "voice_file"):
            p = job.get(key)
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
OUTPUT_DIR = os.path.join(tempfile.gettempdir(), "txttosph_audiostory")
os.makedirs(OUTPUT_DIR, exist_ok=True)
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
    "brx": "Bodo",
    "doi": "Dogri",
    "ks": "Kashmiri",
    "kok": "Konkani",
    "mai": "Maithili",
    "mni": "Manipuri",
    "ne": "Nepali",
    "sat": "Santali",
    "sd": "Sindhi",
}

GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
)


def extract_quoted_dialogues(text: str) -> str:
    """Extracts ONLY spoken dialogue enclosed in double quotes ("..." or “...”)."""
    if not text:
        return ""
    matches = re.findall(r'["“]([^"”]+)["”]', text)
    cleaned = [re.sub(r"\s+", " ", m).strip() for m in matches if m.strip()]
    return " ".join(cleaned)


def clean_for_tts(text: str) -> str:
    """Strips stage directions in [brackets] and quote characters so TTS speaks naturally."""
    if not text:
        return ""
    # Remove [stage directions]
    t = re.sub(r"\[[^\]]*\]", " ", text)
    # Remove quote symbols so TTS doesn't pause awkwardly or pronounce them
    t = t.replace('"', "").replace("“", "").replace("”", "")
    return re.sub(r"\s+", " ", t).strip()


def parse_timestamp_ms(ts) -> int:
    """Parses 'MM:SS', 'HH:MM:SS', 'SS.s', or numeric seconds into milliseconds."""
    if ts is None or ts == "":
        return 0
    if isinstance(ts, (int, float)):
        return max(0, int(round(float(ts) * 1000)))
    s = str(ts).strip()
    if not s:
        return 0
    try:
        if ":" in s:
            parts = [float(p) for p in s.split(":")]
            if len(parts) == 2:
                return max(0, int(round((parts[0] * 60 + parts[1]) * 1000)))
            if len(parts) == 3:
                return max(0, int(round((parts[0] * 3600 + parts[1] * 60 + parts[2]) * 1000)))
        return max(0, int(round(float(s) * 1000)))
    except Exception:
        return 0

# ============================================================================
# EMOTION PROSODY, VOICE LEVELING & AUTOMATIC MULTI-SPEAKER DETECTION (from v3)
# ============================================================================

EMOTIONS = [
    "neutral", "happy", "excited", "angry", "sad", "surprised",
    "sarcastic", "scared", "whisper", "laughing", "confused", "proud",
]

EMOTION_PROSODY = {
    "neutral":   {"speed": 1.00, "pitch":  0.0, "gain":  0.0, "pause": 1.0},
    "happy":     {"speed": 1.04, "pitch":  0.3, "gain":  0.8, "pause": 0.9},
    "excited":   {"speed": 1.09, "pitch":  0.4, "gain":  2.0, "pause": 0.75},
    "angry":     {"speed": 1.05, "pitch": -0.8, "gain":  3.0, "pause": 0.8},
    "sad":       {"speed": 0.90, "pitch": -1.2, "gain": -2.5, "pause": 1.4},
    "surprised": {"speed": 1.04, "pitch":  0.5, "gain":  1.2, "pause": 1.05},
    "sarcastic": {"speed": 0.94, "pitch": -0.6, "gain":  0.0, "pause": 1.25},
    "scared":    {"speed": 1.08, "pitch":  0.3, "gain": -1.0, "pause": 0.85},
    "whisper":   {"speed": 0.94, "pitch": -0.2, "gain": -7.5, "pause": 1.2},
    "laughing":  {"speed": 1.04, "pitch":  0.3, "gain":  0.8, "pause": 0.9},
    "confused":  {"speed": 0.95, "pitch":  0.2, "gain": -0.8, "pause": 1.15},
    "proud":     {"speed": 0.96, "pitch": -0.7, "gain":  1.5, "pause": 1.1},
}

SPEAKER_B_PITCH_ST = -1.6
DIALOGUE_BASE_PAUSE_MS = 450
DIALOGUE_PREVIEW_LINES = 6

LANG_VOICES = {
    "hi": ["Amit", "Kavya", "Suhani"], "sa": ["Aryaman", "Bharati"], "bn": ["Sourav", "Ishita"],
    "as": ["Ankur", "Prastuti"], "brx": ["Sansuma", "Gwrbw"], "doi": ["Sham", "Preeti"],
    "gu": ["Parth", "Dhara"], "kn": ["Adarsh", "Deepika"], "ks": ["Ishfaq", "Zoon"],
    "kok": ["Sandeep", "Anjali"], "mai": ["Madhukar", "Vaidehi"], "ml": ["Kiran", "Lakshmi"],
    "mni": ["Chaoba", "Thoibi"], "mr": ["Chinmay", "Anagha"], "ne": ["Sagar", "Srijana"],
    "or": ["Akash", "Itishree"], "pa": ["Manpreet", "Kaur"], "sat": ["Sibu", "Phulmani"],
    "sd": ["Rano", "Moomal"], "ta": ["Arun", "Anitha"], "te": ["Vamsi", "Sravani"],
    "ur": ["Zaid", "Saba"], "en": ["Amit", "Kavya"],
}

# Bodhan's published Indic-Speak voice table. Keep this separate from the
# presentation order in LANG_VOICES so a model's choice can be checked.
LANG_VOICE_GENDERS = {
    "as": {"female": "Prastuti", "male": "Ankur"},
    "bn": {"female": "Ishita", "male": "Sourav"},
    "brx": {"female": "Gwrbw", "male": "Sansuma"},
    "doi": {"female": "Preeti", "male": "Sham"},
    "gu": {"female": "Dhara", "male": "Parth"},
    "hi": {"female": "Kavya", "male": "Amit"},
    "kn": {"female": "Deepika", "male": "Adarsh"},
    "kok": {"female": "Anjali", "male": "Sandeep"},
    "ks": {"female": "Zoon", "male": "Ishfaq"},
    "mai": {"female": "Vaidehi", "male": "Madhukar"},
    "ml": {"female": "Lakshmi", "male": "Kiran"},
    "mni": {"female": "Thoibi", "male": "Chaoba"},
    "mr": {"female": "Anagha", "male": "Chinmay"},
    "ne": {"female": "Srijana", "male": "Sagar"},
    "or": {"female": "Itishree", "male": "Akash"},
    "pa": {"female": "Kaur", "male": "Manpreet"},
    "sa": {"female": "Bharati", "male": "Aryaman"},
    "sat": {"female": "Phulmani", "male": "Sibu"},
    "sd": {"female": "Moomal", "male": "Rano"},
    "ta": {"female": "Anitha", "male": "Arun"},
    "te": {"female": "Sravani", "male": "Vamsi"},
    "ur": {"female": "Saba", "male": "Zaid"},
    "en": {"female": "Kavya", "male": "Amit"},
}


def voice_for_gender(target_lang: str, gender: str, fallback: str = "") -> str:
    """Select a listed Bodhan voice that matches an explicit character gender."""
    voices = LANG_VOICES.get(target_lang, [])
    normalized_gender = (gender or "").strip().lower()
    mapped = LANG_VOICE_GENDERS.get(target_lang, {}).get(normalized_gender)
    if mapped and (not voices or mapped in voices):
        return mapped
    if fallback and (not voices or fallback in voices):
        return fallback
    return voices[0] if voices else (fallback or "Amit")


def bodhan_style_for(emotion: str = "", tone_key: str = "") -> str:
    """Map scene intent to Bodhan Indic-Speak's documented style names."""
    return {
        "happy": "happy", "excited": "happy", "laughing": "happy",
        "angry": "anger", "sad": "sad", "surprised": "surprise",
        "scared": "fear",
    }.get((emotion or "").strip().lower(), "")

_LABEL_RE = re.compile(
    r"^\s*[\(\[]?([^\s:\uff1a\-\u2013\u2014()\[\]\d]{1,24}(?:\s[^\s:\uff1a\-\u2013\u2014()\[\]\d]{1,24})?)[\)\]]?\s*[:\uff1a]\s+(?=\S)"
)


def detect_speaker_labels(lines: list):
    """Returns stripped lines, stable A/B speaker IDs, and the aligned speaker names."""
    labels = []
    for ln in lines:
        m = _LABEL_RE.match(ln)
        labels.append(m.group(1).strip().lower() if m else None)
    found = [l for l in labels if l]
    if not found:
        return lines, None, None
    order = {}
    stripped, speakers, speaker_names, last = [], [], [], "A"
    for ln, lab in zip(lines, labels):
        if lab:
            if lab not in order:
                order[lab] = "AB"[len(order) % 2]
            last = order[lab]
            ln = _LABEL_RE.sub("", ln, count=1)
        stripped.append(ln)
        speakers.append(last)
        speaker_names.append(lab or next((name for name, speaker_id in order.items() if speaker_id == last), ""))
    return stripped, speakers, speaker_names


def heuristic_emotion(text: str):
    """Cheap fallback emotion detector from punctuation."""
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


def pick_second_voice(target_lang: str, first_voice: str, requested: str = "") -> str:
    if requested.strip():
        return requested.strip()
    for v in LANG_VOICES.get(target_lang, []):
        if v != first_voice:
            return v
    return first_voice


def apply_prosody(
    seg: AudioSegment,
    emotion: str,
    intensity: int = 2,
    extra_pitch_st: float = 0.0,
    eq_filter: str = "",
    preserve_pitch: bool = False,
) -> AudioSegment:
    """Shapes one spoken line (speed / natural pitch / timbre EQ / loudness) without baby/chipmunk artifacts."""
    prof = EMOTION_PROSODY.get(emotion, EMOTION_PROSODY["neutral"])
    k = {1: 0.6, 2: 1.0, 3: 1.3}.get(intensity, 1.0)
    speed = max(0.85, min(1.20, 1.0 + (prof["speed"] - 1.0) * k))
    # Never pitch above +0.8 semitones so adult voices never turn into baby/chipmunk voices
    st = 0.0 if preserve_pitch else max(-3.2, min(0.8, prof["pitch"] * k + extra_pitch_st))
    gain = prof["gain"] * k
    if preserve_pitch:
        eq_filter = ""
    if abs(speed - 1.0) < 0.01 and abs(st) < 0.05 and not eq_filter:
        return seg.apply_gain(gain) if gain else seg
    in_path = os.path.join(OUTPUT_DIR, f"pros_{uuid.uuid4().hex[:8]}_in.wav")
    out_path = os.path.join(OUTPUT_DIR, f"pros_{uuid.uuid4().hex[:8]}_out.wav")
    try:
        sr = seg.frame_rate
        pitch_ratio = 2 ** (st / 12.0)
        tempo = max(0.5, min(2.0, speed / pitch_ratio))
        af = f"asetrate={int(sr * pitch_ratio)},aresample={sr},atempo={tempo:.4f}{eq_filter}"
        seg.export(in_path, format="wav")
        subprocess.run(
            ["ffmpeg", "-y", "-i", in_path, "-af", af, "-ar", str(sr), "-ac", "1", out_path],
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


def level_voice(seg: AudioSegment, target_dbfs: float = -20.0) -> AudioSegment:
    """Brings every spoken line to a similar loudness so two different voices sit evenly."""
    if seg.dBFS == float("-inf"):
        return seg
    gain = max(-12.0, min(12.0, target_dbfs - seg.dBFS))
    return seg.apply_gain(gain)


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
    "modern Instagram animated comic reel style, "
    "strictly no text, no speech bubbles, no letters, no watermark, not 3D, not photorealistic"
)

ASPECT_RATIOS = {
    "9:16": {"w": 720, "h": 1280, "up_w": 900, "up_h": 1600, "prompt": "vertical 9:16 composition"},
    "16:9": {"w": 1280, "h": 720, "up_w": 1600, "up_h": 900, "prompt": "widescreen 16:9 horizontal composition"},
    "1:1":  {"w": 1080, "h": 1080, "up_w": 1350, "up_h": 1350, "prompt": "square 1:1 composition"},
}

CAPTION_STYLES = {
    "yellow_pop": {
        "label": "Yellow Pop",
        "primary": "&H0000FFFF",
        "outline": "&H00000000",
        "back": "&H96000000",
        "border_style": 1,
        "outline_w": 5,
        "shadow": 2,
        "pop": r"{\fad(50,40)\fscx90\fscy90\t(0,110,\fscx106\fscy106)\t(110,200,\fscx100\fscy100)}",
    },
    "white_box": {
        "label": "White Box",
        "primary": "&H00FFFFFF",
        "outline": "&H00121218",
        "back": "&H00121218",
        "border_style": 3,
        "outline_w": 10,
        "shadow": 0,
        "pop": r"{\fad(60,40)}",
    },
    "neon_cyan": {
        "label": "Neon Cyan",
        "primary": "&H00FFFF00",
        "outline": "&H00200A00",
        "back": "&H80000000",
        "border_style": 1,
        "outline_w": 5,
        "shadow": 3,
        "pop": r"{\fad(45,40)\fscx92\fscy92\t(0,100,\fscx108\fscy108)\t(100,190,\fscx100\fscy100)}",
    },
    "minimal_clean": {
        "label": "Minimal Clean",
        "primary": "&H00FFFFFF",
        "outline": "&H00000000",
        "back": "&H64000000",
        "border_style": 1,
        "outline_w": 3,
        "shadow": 1,
        "pop": r"{\fad(80,60)}",
    },
}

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
SFX_MIN_GAP_MS = 6000       # never fire two effects closer than this on the timeline
SFX_TARGET_DBFS = -19.0     # every effect is levelled to this mean loudness
OUTRO_LAUGH_DBFS = -17.0
_SFX_FILE_CACHE = {}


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
    cf_acc, cf_tok = _get_cf_credentials()
    cf_tokens = _get_cf_tokens()
    gemini_keys = _get_gemini_image_keys()
    hf_tokens = _get_hf_tokens()
    cf_ready = bool(cf_acc and cf_tokens)
    gemini_ready = bool(gemini_keys)
    hf_ready = bool(hf_tokens)
    ready = {"cloudflare": cf_ready, "gemini": gemini_ready, "huggingface": hf_ready}
    provider_order = _image_provider_order()
    primary = next((provider for provider in provider_order if ready[provider]), "unconfigured")
    return {
        "status": "ok",
        "service": "Indic Book-to-AudioStory & Animated Reel Backend",
        "passcode_configured": bool(TEAM_PASSCODE),
        "image_provider": primary,
        "image_provider_order": provider_order,
        "cf_account_set": bool(cf_acc),
        "cf_token_set": bool(cf_tok),
        "gemini_key_set": gemini_ready,
        "hf_key_set": hf_ready,
        "gemini_video_key_count": len(_get_gemini_video_keys()),
        "gemini_video_model": _clean_env("GEMINI_VIDEO_MODEL", default="gemini-omni-1.2-flash"),
        "image_key_counts": {
            "cloudflare": len(cf_tokens),
            "gemini": len(gemini_keys),
            "huggingface": len(hf_tokens),
        },
    }


@app.get("/api/test-image")
def test_image_provider():
    """Diagnostic endpoint verifying the configured Cloudflare, Gemini, and Hugging Face providers."""
    cf_acc, cf_tok = _get_cf_credentials()
    cf_tokens = _get_cf_tokens()
    gemini_keys = _get_gemini_image_keys()
    hf_tokens = _get_hf_tokens()
    if not (cf_acc and cf_tokens) and not gemini_keys and not hf_tokens:
        return {
            "ok": False,
            "error": "No image provider keys configured (need Cloudflare, Gemini, or Hugging Face credentials)",
            "cf_account_set": bool(cf_acc),
            "cf_token_set": bool(cf_tok),
            "gemini_key_set": bool(gemini_keys),
            "hf_key_set": bool(hf_tokens),
        }
    test_path = os.path.join(OUTPUT_DIR, f"test_img_{uuid.uuid4().hex[:6]}.jpg")
    try:
        with httpx.Client(timeout=60.0) as client:
            used_provider = generate_scene_image(client, "Cute 2D Indian cartoon sunrise over temple", test_path, "1:1")
        size = os.path.getsize(test_path) if os.path.exists(test_path) else 0
        if os.path.exists(test_path):
            os.remove(test_path)
        return {
            "ok": size > 2000,
            "provider": used_provider,
            "bytes": size,
            "cf_ready": bool(cf_acc and cf_tok),
            "gemini_ready": bool(gemini_keys),
            "hf_ready": bool(hf_tokens),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "cf_ready": bool(cf_acc and cf_tok),
            "gemini_ready": bool(gemini_keys),
            "hf_ready": bool(hf_tokens),
        }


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
        "aspect_ratios": list(ASPECT_RATIOS.keys()),
        "caption_styles": [{"id": k, "label": v["label"]} for k, v in CAPTION_STYLES.items()],
    }


class ScriptGenerateRequest(BaseModel):
    idea: str
    target_lang: str = "hi"
    reel_tone: str = "comedy"
    duration_sec: int = 35


@app.post("/api/generate-script")
def generate_script(req: ScriptGenerateRequest, x_passcode: str = Header(default="")):
    if not _authorized(x_passcode):
        raise HTTPException(status_code=401, detail="Invalid team passcode")
    if not GEMINI_API_KEY:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY is not configured on the Render server")
    idea = req.idea.strip()
    if not idea:
        raise HTTPException(status_code=400, detail="Please enter an idea or topic first")

    lang_name = LANG_NAMES.get(req.target_lang, req.target_lang)
    tone_key = req.reel_tone.lower().strip()
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS["solo"])
    dur = max(15, min(600, int(req.duration_sec)))
    target_words = max(35, int(dur * 2.2))

    prompt = (
        f"You are a professional {lang_name} screenwriter and microdrama director.\n"
        f"Follow the user's instructions below STRICTLY and literally.\n\n"
        f"USER INSTRUCTIONS / BRIEF:\n{idea}\n\n"
        f"DEFAULTS (use ONLY if the user's instructions do not specify otherwise):\n"
        f"- Target length: ~{dur} seconds (~{target_words} words), 4 to 6 scenes.\n"
        f"- Tone: {preset['voice_tone']}.\n\n"
        f"CRITICAL RULES:\n"
        f"1. NEVER write a joke, roast, or meta-commentary about the user's instructions. Execute the actual story/script they asked for.\n"
        f"2. If the user's instructions specify a genre (e.g. suspense, thriller, drama), number of scenes, parts, or pacing, OBEY the user's instructions over the defaults above.\n"
        f"3. Write the script in natural spoken {lang_name} ({lang_name} script), one scene per line.\n"
        f"4. Put brief visual/action cues in [square brackets] and wrap EVERY spoken dialogue in double quotes \"...\" so the subtitle generator captures only the spoken dialogues.\n"
        f"5. Output ONLY the script lines. No intro, no outro, no markdown fences, no commentary."
    )

    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    last_error = "No Gemini models responded"
    with httpx.Client(timeout=35.0) as client:
        for model in GEMINI_MODELS:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(GEMINI_API_KEY)}"
                res = client.post(url, headers=headers, json=payload)
                if res.status_code == 200:
                    data = res.json()
                    candidates = data.get("candidates") or []
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts") or []
                        text = "".join(str(p.get("text", "")) for p in parts).strip()
                        if text:
                            return {"script": text, "model": model}
                    last_error = f"{model}: empty response"
                else:
                    last_error = f"{model}: HTTP {res.status_code} {res.text[:160]}"
            except Exception as e:
                last_error = f"{model}: {str(e)[:160]}"
                continue

    raise HTTPException(status_code=502, detail=f"Auto-draft failed ({last_error})")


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


def translate_with_gemini(client: httpx.Client, text_chunk: str, target_lang: str, tone_key: str) -> str:
    """Translates any source language into natural, spoken target language matching the chosen Reel tone."""
    if not GEMINI_API_KEY:
        return ""

    lang_name = LANG_NAMES.get(target_lang, target_lang)
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS["solo"])
    models = GEMINI_MODELS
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
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(GEMINI_API_KEY)}"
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


_BODHAN_LAST_CALL = 0.0
_BODHAN_MIN_INTERVAL = 2.0  # polite pacing to avoid bursting Bodhan RPM limits
TTS_CACHE_DIR = os.path.join(OUTPUT_DIR, "tts_cache")
os.makedirs(TTS_CACHE_DIR, exist_ok=True)


def synthesize_bodhan_tts(
    client: httpx.Client,
    text_to_speak: str,
    voice: str,
    target_lang: str,
    headers: dict,
    emotion: str = "",
    tone_key: str = "",
) -> bytes:
    """
    Calls Bodhan Indic-Speak with:
    - Disk cache (avoids re-calling Bodhan for identical lines on re-renders)
    - Polite pacing between requests
    - Smart HTTP 429 rate-limit backoff (respects Retry-After header, waits up to 60s)
    """
    import hashlib
    global _BODHAN_LAST_CALL

    style = bodhan_style_for(emotion, tone_key)
    cache_key = hashlib.sha256(f"{target_lang}|{voice}|{style}|{text_to_speak}".encode("utf-8")).hexdigest()[:24]
    cache_path = os.path.join(TTS_CACHE_DIR, f"{cache_key}.wav")
    if os.path.exists(cache_path) and os.path.getsize(cache_path) > 1000:
        with open(cache_path, "rb") as f:
            return f.read()

    last_err = None
    instructions = {"lang": target_lang}
    if style:
        instructions["style"] = style
    payload = {
        "model": "indic-speak",
        "input": text_to_speak,
        "voice": voice,
        "instructions": json.dumps(instructions),
    }
    backoff_429 = [12.0, 25.0, 45.0, 62.0]

    for attempt in range(5):
        # Pace consecutive calls so we don't burst past Bodhan's per-minute limit
        elapsed = time.time() - _BODHAN_LAST_CALL
        if elapsed < _BODHAN_MIN_INTERVAL:
            time.sleep(_BODHAN_MIN_INTERVAL - elapsed)

        try:
            _BODHAN_LAST_CALL = time.time()
            tts_res = client.post(
                "https://api.bodhan.ai/v1/audio/speech",
                headers=headers,
                json=payload,
            )
            if tts_res.status_code == 429:
                retry_after = tts_res.headers.get("retry-after") or tts_res.headers.get("Retry-After")
                try:
                    wait_s = float(retry_after) if retry_after else backoff_429[min(attempt, len(backoff_429) - 1)]
                except Exception:
                    wait_s = backoff_429[min(attempt, len(backoff_429) - 1)]
                wait_s = max(5.0, min(65.0, wait_s + 1.0))
                if attempt < 4:
                    time.sleep(wait_s)
                    continue
            tts_res.raise_for_status()
            wav_bytes = tts_res.content
            try:
                with open(cache_path, "wb") as f:
                    f.write(wav_bytes)
            except OSError:
                pass
            return wav_bytes
        except Exception as e:
            last_err = e
            if attempt < 4:
                time.sleep(3.0 * (attempt + 1))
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
    speaker_name: str = "",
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
        "emotion": heuristic_emotion(text_chunk)[0],
        "intensity": heuristic_emotion(text_chunk)[1],
        "speaker_gender": "unknown",
    }

    analysis_keys = _get_gemini_image_keys()
    if not analysis_keys and GEMINI_API_KEY:
        analysis_keys = [GEMINI_API_KEY]
    if not analysis_keys:
        return result

    models = GEMINI_MODELS
    headers = {"Content-Type": "application/json"}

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
        if want_video
        else 'Set "scene_prompts" to [].'
    )

    speaker_instruction = (
        f'The current speaker is labeled "{speaker_name}". Infer their gender only when the label, pronouns, or story context make it clear; otherwise return "unknown".'
        if speaker_name else 'Infer the speaker gender only from explicit pronouns, relationships, or roles in this line; otherwise return "unknown".'
    )
    prompt_text = (
        f'Analyze this spoken {lang_name} Reel narration line and return ONLY a valid JSON object with keys '
        f'"romanized_text", "sfx_cue", "scene_prompts", "emotion", "intensity", and "speaker_gender".\n'
        f'Overall delivery direction: {preset["voice_tone"]}. Use it as the narration baseline while preserving the line-specific emotion.\n'
        f'1. "romanized_text": Transliterate the EXACT spoken {lang_name} words into casual English letters (Hinglish/Romanized script) '
        f'so viewers read the {lang_name} words in English letters (example: "पूरा पैकेट तोड़ दो" -> "Pura packet tod do"). '
        f'Do NOT translate into English meaning—keep the exact spoken {lang_name} words in English letters.\n'
        f'2. "sfx_cue": {sfx_instruction}\n'
        f'3. {scene_instruction}\n\n'
        f'4. "emotion": Choose the best matching value from {json.dumps(EMOTIONS)} based on the meaning and delivery of the line, not punctuation alone.\n'
        f'5. "intensity": Integer 1, 2, or 3 for how strongly the emotion should be performed.\n'
        f'6. "speaker_gender": "male", "female", or "unknown". {speaker_instruction}\n\n'
        f'Spoken narration: {text_chunk}'
    )

    payload = {"contents": [{"parts": [{"text": prompt_text}]}]}

    # Rotate all configured Gemini keys for emotion/script analysis as well,
    # so an exhausted primary key does not silently disable expressive TTS.
    exhausted_analysis_keys = set()
    for api_key, model in ((key, model) for key in analysis_keys for model in models):
        if api_key in exhausted_analysis_keys:
            continue
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
            request_headers = {**headers, "x-goog-api-key": api_key}
            res = client.post(url, headers=request_headers, json=payload, timeout=30.0)
            if res.status_code in (401, 403, 429):
                exhausted_analysis_keys.add(api_key)
                continue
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

                    emotion = str(parsed.get("emotion", "")).strip().lower()
                    if emotion in EMOTIONS:
                        result["emotion"] = emotion
                    try:
                        result["intensity"] = max(1, min(3, int(parsed.get("intensity", 2))))
                    except (TypeError, ValueError):
                        result["intensity"] = 2
                    gender = str(parsed.get("speaker_gender", "unknown")).strip().lower()
                    result["speaker_gender"] = gender if gender in ("male", "female") else "unknown"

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


def write_srt_and_ass(
    entries: list,
    srt_path: str,
    ass_path: str,
    aspect_ratio: str = "9:16",
    caption_style: str = "yellow_pop",
):
    """Writes both a standard downloadable .srt file and a styled .ass file scaled to aspect_ratio."""
    with open(srt_path, "w", encoding="utf-8") as f:
        for i, e in enumerate(entries, start=1):
            f.write(f"{i}\n")
            f.write(f"{format_srt_time(e['start_ms'])} --> {format_srt_time(e['end_ms'])}\n")
            f.write(f"{e['text']}\n\n")

    ar = ASPECT_RATIOS.get(aspect_ratio, ASPECT_RATIOS["9:16"])
    cs = CAPTION_STYLES.get(caption_style, CAPTION_STYLES["yellow_pop"])
    font_size = 54 if aspect_ratio == "9:16" else (48 if aspect_ratio == "1:1" else 44)
    margin_v = 210 if aspect_ratio == "9:16" else (110 if aspect_ratio == "1:1" else 64)

    ass_header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {ar['w']}
PlayResY: {ar['h']}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: ReelCap,DejaVu Sans,{font_size},{cs['primary']},&H00FFFFFF,{cs['outline']},{cs['back']},-1,0,0,0,100,100,0,0,{cs['border_style']},{cs['outline_w']},{cs['shadow']},2,40,40,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(ass_header)
        pop_tag = cs["pop"]
        for e in entries:
            safe_txt = e["text"].replace("{", "(").replace("}", ")").replace("\n", "\\N")
            f.write(
                f"Dialogue: 0,{format_ass_time(e['start_ms'])},{format_ass_time(e['end_ms'])},ReelCap,,0,0,0,,{pop_tag}{safe_txt}\n"
            )


_GEMINI_IMG_LAST_CALL = 0.0
_GEMINI_IMG_MIN_INTERVAL = 1.0

GEMINI_IMAGE_MODELS = (
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-lite-image",
)

_CF_LAST_CALL = 0.0
_CF_MIN_INTERVAL = 1.0

CF_IMAGE_MODELS = (
    "@cf/black-forest-labs/flux-1-schnell",
)


def _sanitize_image_prompt(prompt: str, aspect_ratio: str = "9:16") -> str:
    """Keeps prompts clean ASCII, deduplicates base style, and fits image model token limits."""
    ar = ASPECT_RATIOS.get(aspect_ratio, ASPECT_RATIOS["9:16"])
    ascii_only = re.sub(r"[^\x20-\x7E]", " ", str(prompt or ""))
    if CARTOON_BASE_STYLE in ascii_only:
        base = ascii_only.replace(CARTOON_BASE_STYLE, " ").strip(" ,.")
        combined = f"{base}, {CARTOON_BASE_STYLE}, {ar['prompt']}"
    else:
        combined = f"{ascii_only}, {CARTOON_BASE_STYLE}, {ar['prompt']}"
    return re.sub(r"\s+", " ", combined).strip()[:850]


def _write_verified_image(img_bytes: bytes, output_path: str, aspect_ratio: str = "9:16") -> bool:
    """Validates decoded image bytes with Pillow and writes a clean raster JPEG for full-frame animation."""
    if not img_bytes or len(img_bytes) < 500:
        return False
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(img_bytes))
        im.load()
        w, h = im.size
        if w < 128 or h < 128:
            return False
        rgb = im.convert("RGB")
        rgb.save(output_path, format="JPEG", quality=92)
        return os.path.exists(output_path) and os.path.getsize(output_path) > 2000
    except Exception:
        if img_bytes[:2] in (b"\xff\xd8", b"\x89P") and len(img_bytes) > 2000:
            with open(output_path, "wb") as f:
                f.write(img_bytes)
            return os.path.exists(output_path) and os.path.getsize(output_path) > 2000
        return False


def _extract_cf_image_bytes(res: httpx.Response, model_slug: str) -> bytes:
    """Extracts raw image bytes whether Cloudflare returns binary image/* or JSON base64."""
    ctype = (res.headers.get("content-type") or "").lower()
    if "image/" in ctype or res.content[:2] in (b"\xff\xd8", b"\x89P", b"RI"):
        return res.content
    data = res.json()
    res_obj = data.get("result")
    b64_img = ""
    if isinstance(res_obj, dict):
        b64_img = res_obj.get("image") or res_obj.get("b64_json") or ""
    elif isinstance(res_obj, str):
        b64_img = res_obj
    if b64_img:
        if "," in b64_img and b64_img.startswith("data:"):
            b64_img = b64_img.split(",", 1)[1]
        return base64.b64decode(b64_img)
    raise RuntimeError(
        f"Cloudflare ({model_slug}) returned no image (keys={list(data.keys())}, errors={str(data.get('errors', ''))[:160]})"
    )


def generate_cloudflare_image(client: httpx.Client, prompt: str, output_path: str, aspect_ratio: str = "9:16", api_token: Optional[str] = None) -> bool:
    """Tier 1 (Primary): Generates a 2D cartoon frame via Cloudflare Workers AI."""
    global _CF_LAST_CALL
    cf_acc, cf_tok = _get_cf_credentials()
    cf_tok = api_token or cf_tok
    if not (cf_acc and cf_tok):
        raise RuntimeError("Missing CF_ACCOUNT_ID or CF_API_TOKEN")

    ar = ASPECT_RATIOS.get(aspect_ratio, ASPECT_RATIOS["9:16"])
    clean_prompt = _sanitize_image_prompt(prompt, aspect_ratio)
    safe_fallback_prompt = _sanitize_image_prompt(
        "Expressive 2D Indian cartoon characters in a vivid dramatic story scene, clean colorful background",
        aspect_ratio,
    )
    headers = {
        "Authorization": f"Bearer {cf_tok}",
        "Content-Type": "application/json",
    }
    last_err = None
    backoff = [2.0, 5.0, 10.0]

    for model_slug in CF_IMAGE_MODELS:
        url = f"https://api.cloudflare.com/client/v4/accounts/{cf_acc}/ai/run/{model_slug}"
        active_prompt = clean_prompt
        for attempt in range(3):
            elapsed = time.time() - _CF_LAST_CALL
            if elapsed < _CF_MIN_INTERVAL:
                time.sleep(_CF_MIN_INTERVAL - elapsed)

            payload = (
                {"prompt": active_prompt, "steps": 4}
                if "flux-1-schnell" in model_slug
                else {"prompt": active_prompt, "steps": 8 if "lightning" in model_slug else 20, "width": ar["w"], "height": ar["h"]}
            )
            try:
                _CF_LAST_CALL = time.time()
                res = client.post(url, headers=headers, json=payload, timeout=90.0)
                if res.status_code in (429, 500, 502, 503, 504):
                    last_err = RuntimeError(f"Cloudflare ({model_slug}) HTTP {res.status_code}: {res.text[:200]}")
                    if attempt < 2:
                        time.sleep(backoff[min(attempt, len(backoff) - 1)])
                        continue
                    break

                if res.status_code >= 400:
                    try:
                        err_json = res.json()
                        err_detail = str(err_json.get("errors") or err_json)
                    except Exception:
                        err_detail = res.text[:240]
                    last_err = RuntimeError(f"Cloudflare ({model_slug}) HTTP {res.status_code}: {err_detail}")
                    if res.status_code == 400 and active_prompt != safe_fallback_prompt:
                        active_prompt = safe_fallback_prompt
                        continue
                    break

                img_bytes = _extract_cf_image_bytes(res, model_slug)
                if _write_verified_image(img_bytes, output_path, aspect_ratio):
                    print(f"[CF_IMAGE] Saved verified image {output_path} via {model_slug} ({os.path.getsize(output_path)} bytes)")
                    return True
                last_err = RuntimeError(f"Cloudflare ({model_slug}) returned invalid/small image ({len(img_bytes)} bytes)")
            except Exception as e:
                last_err = e
                print(f"[CF_IMAGE] {model_slug} attempt {attempt + 1} failed: {e}")
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                continue

    raise last_err or RuntimeError("Cloudflare image generation failed")


def generate_gemini_image(client: httpx.Client, prompt: str, output_path: str, aspect_ratio: str = "9:16", api_key: Optional[str] = None) -> bool:
    """Tier 2 (Secondary): Generates a 2D cartoon frame via Google Gemini API (GEMINI_API_KEY)."""
    global _GEMINI_IMG_LAST_CALL
    api_key = api_key or GEMINI_API_KEY
    if not api_key:
        raise RuntimeError("Missing GEMINI_API_KEY")

    valid_ar = aspect_ratio if aspect_ratio in ("1:1", "9:16", "16:9", "3:4", "4:3") else "9:16"
    clean_prompt = _sanitize_image_prompt(prompt, valid_ar)
    safe_fallback_prompt = _sanitize_image_prompt(
        "Expressive 2D Indian cartoon characters in a vivid dramatic story scene, clean colorful background",
        valid_ar,
    )
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload_variants = [
        {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": valid_ar}},
        {"responseModalities": ["IMAGE"]},
        {"responseModalities": ["TEXT", "IMAGE"]},
    ]
    last_err = None
    backoff = [2.0, 5.0, 10.0]

    for model_slug in GEMINI_IMAGE_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_slug}:generateContent?key={urllib.parse.quote(api_key)}"
        active_prompt = clean_prompt
        for attempt in range(3):
            elapsed = time.time() - _GEMINI_IMG_LAST_CALL
            if elapsed < _GEMINI_IMG_MIN_INTERVAL:
                time.sleep(_GEMINI_IMG_MIN_INTERVAL - elapsed)

            gen_cfg = payload_variants[min(attempt, len(payload_variants) - 1)]
            payload = {
                "contents": [{
                    "parts": [{
                        "text": f"Generate a single clean 2D cartoon illustration frame with no text or speech bubbles: {active_prompt}"
                    }]
                }],
                "generationConfig": gen_cfg,
            }
            try:
                _GEMINI_IMG_LAST_CALL = time.time()
                res = client.post(url, headers=headers, json=payload, timeout=90.0)
                if res.status_code == 429:
                    raise RuntimeError(f"Gemini ({model_slug}) HTTP 429 quota/rate limit exhausted for this key")
                if res.status_code in (401, 403):
                    raise RuntimeError(f"Gemini ({model_slug}) HTTP {res.status_code}: key rejected or not authorized")
                if res.status_code in (500, 502, 503, 504):
                    last_err = RuntimeError(f"Gemini ({model_slug}) HTTP {res.status_code}: {res.text[:200]}")
                    if attempt < 2:
                        time.sleep(backoff[min(attempt, len(backoff) - 1)])
                        continue
                    break

                if res.status_code == 404:
                    last_err = RuntimeError(f"Gemini ({model_slug}) not available (HTTP 404)")
                    break

                if res.status_code >= 400:
                    last_err = RuntimeError(f"Gemini ({model_slug}) HTTP {res.status_code}: {res.text[:240]}")
                    if res.status_code == 400 and active_prompt != safe_fallback_prompt:
                        active_prompt = safe_fallback_prompt
                    if attempt < 2:
                        continue
                    break

                data = res.json()
                candidates = data.get("candidates") or []
                img_bytes = b""
                for cand in candidates:
                    parts = (cand.get("content") or {}).get("parts") or []
                    for part in parts:
                        inline = part.get("inlineData") or part.get("inline_data") or {}
                        b64_data = inline.get("data") or ""
                        if b64_data:
                            img_bytes = base64.b64decode(b64_data)
                            break
                    if img_bytes:
                        break

                if _write_verified_image(img_bytes, output_path, valid_ar):
                    print(f"[GEMINI_IMAGE] Saved verified image {output_path} via {model_slug} ({os.path.getsize(output_path)} bytes)")
                    return True

                finish_reason = (candidates[0].get("finishReason") if candidates else "NO_CANDIDATES")
                last_err = RuntimeError(f"Gemini ({model_slug}) returned invalid/empty image bytes (finishReason={finish_reason})")
                if str(finish_reason).upper() in ("SAFETY", "IMAGE_SAFETY", "PROHIBITED_CONTENT") and active_prompt != safe_fallback_prompt:
                    active_prompt = safe_fallback_prompt
                if attempt < 2:
                    continue
            except Exception as e:
                last_err = e
                print(f"[GEMINI_IMAGE] {model_slug} attempt {attempt + 1} failed: {e}")
                if any(marker in str(e) for marker in ("HTTP 429", "HTTP 401", "HTTP 403")):
                    # The caller owns the key rotation; don't waste attempts/models on a rejected or exhausted key.
                    raise
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                continue

    raise last_err or RuntimeError("Gemini image generation failed")


HF_IMAGE_MODELS = (
    "black-forest-labs/FLUX.1-schnell",
    "black-forest-labs/FLUX.1-dev",
)


def generate_huggingface_image(client: httpx.Client, prompt: str, output_path: str, aspect_ratio: str = "9:16", token: Optional[str] = None) -> bool:
    """Generates an image through Hugging Face Inference Providers using HF_TOKEN."""
    hf_tok = token or _get_hf_token()
    if not hf_tok:
        raise RuntimeError("Missing HF_TOKEN on Render Environment")

    try:
        from huggingface_hub import InferenceClient
    except ImportError as e:
        raise RuntimeError("Hugging Face client is missing; redeploy after installing requirements.txt") from e

    ar = ASPECT_RATIOS.get(aspect_ratio, ASPECT_RATIOS["9:16"])
    clean_prompt = _sanitize_image_prompt(prompt, aspect_ratio)
    last_err = None
    hf_client = InferenceClient(provider="fal-ai", api_key=hf_tok, timeout=90)

    for model_id in HF_IMAGE_MODELS:
        try:
            image = hf_client.text_to_image(
                prompt=clean_prompt,
                model=model_id,
                width=ar["w"],
                height=ar["h"],
            )
            import io
            image_buffer = io.BytesIO()
            image.save(image_buffer, format="PNG")
            image_bytes = image_buffer.getvalue()
            if _write_verified_image(image_bytes, output_path, aspect_ratio):
                print(f"[HF_IMAGE] Saved verified image {output_path} via {model_id} ({os.path.getsize(output_path)} bytes)")
                return True
            last_err = RuntimeError(f"HF ({model_id}) returned invalid/small image ({len(image_bytes)} bytes)")
        except Exception as e:
            last_err = e

    raise last_err or RuntimeError("Hugging Face image generation failed")


def generate_scene_image(client: httpx.Client, prompt: str, output_path: str, aspect_ratio: str = "9:16") -> str:
    """
    Try configured image providers in order, rotating through every key before moving on:
    1. Preferred by IMAGE_PROVIDER, or Cloudflare by default
    2. Remaining configured providers as automatic fallbacks
    """
    errors = []
    cf_acc, _ = _get_cf_credentials()
    cf_tokens = _get_cf_tokens()
    gemini_keys = _get_gemini_image_keys()
    hf_tokens = _get_hf_tokens()
    for provider in _image_provider_order():
        if provider == "cloudflare" and cf_acc and cf_tokens:
            for index, token in enumerate(cf_tokens, start=1):
                try:
                    if generate_cloudflare_image(client, prompt, output_path, aspect_ratio, token):
                        if os.path.exists(output_path) and os.path.getsize(output_path) > 2000:
                            return f"cloudflare-key-{index}"
                except Exception as e:
                    errors.append(f"Cloudflare key {index}: {str(e)[:160]}")
                    print(f"[IMAGE_WATERFALL] Cloudflare key {index} failed for {os.path.basename(output_path)}: {str(e)[:160]}")
        elif provider == "gemini" and gemini_keys:
            for index, api_key in enumerate(gemini_keys, start=1):
                try:
                    if generate_gemini_image(client, prompt, output_path, aspect_ratio, api_key):
                        if os.path.exists(output_path) and os.path.getsize(output_path) > 2000:
                            return f"gemini-key-{index}"
                except Exception as e:
                    err_str = str(e)
                    errors.append(f"Gemini key {index}: {err_str[:160]}")
                    print(f"[IMAGE_WATERFALL] Gemini key {index} failed for {os.path.basename(output_path)}: {err_str[:160]}")
        elif provider == "huggingface" and hf_tokens:
            for index, token in enumerate(hf_tokens, start=1):
                try:
                    if generate_huggingface_image(client, prompt, output_path, aspect_ratio, token):
                        if os.path.exists(output_path) and os.path.getsize(output_path) > 2000:
                            return f"huggingface-key-{index}"
                except Exception as e:
                    errors.append(f"HuggingFace key {index}: {str(e)[:140]}")
                    print(f"[IMAGE_WATERFALL] Hugging Face key {index} failed for {os.path.basename(output_path)}: {str(e)[:140]}")

    if errors:
        raise RuntimeError("Image providers failed -> " + " | ".join(errors))
    raise RuntimeError("No image provider keys configured (set Cloudflare, Gemini, or Hugging Face image keys)")


# Camera moves per tone: energetic for comedy/sales, slow and gentle for devotional.
# "zoom" is the max extra zoom; "order" cycles through the 8 moves so no two neighbouring scenes feel alike.
TONE_MOTION = {
    "comedy":       {"zoom": 0.20, "order": [6, 0, 4, 2, 7, 3, 1, 5]},
    "sales":        {"zoom": 0.18, "order": [6, 2, 0, 4, 3, 7, 1, 5]},
    "motivational": {"zoom": 0.16, "order": [0, 7, 4, 6, 2, 1, 3, 5]},
    "solo":         {"zoom": 0.14, "order": [0, 2, 7, 1, 3, 4, 5, 6]},
    "devotional":   {"zoom": 0.09, "order": [0, 1, 5, 2, 3, 7]},
}


def render_ken_burns_clip(img_path: str, duration: float, clip_index: int, output_clip: str, tone_key: str = "solo", aspect_ratio: str = "9:16"):
    """
    Renders one HD 720x1280 animated clip with an eased (smooth start/stop) camera move.
    The still is upscaled 3x first so zoompan has sub-pixel headroom; this removes the shaky,
    pixel-stepping look of a low-res zoompan. Moves are picked per tone (see TONE_MOTION).
    """
    fps = 18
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

    ar = ASPECT_RATIOS.get(aspect_ratio, ASPECT_RATIOS["9:16"])
    vf = (
        f"scale={ar['up_w']}:{ar['up_h']}:force_original_aspect_ratio=increase:flags=lanczos,crop={ar['up_w']}:{ar['up_h']},"
        "unsharp=5:5:0.5:5:5:0.0,"
        f"zoompan=z='{z}':x='{x}':y='{y}':d={n}:s={ar['w']}x{ar['h']}:fps={fps},"
        "eq=saturation=1.12:contrast=1.05,vignette=PI/6,setpts=PTS-STARTPTS,format=yuv420p"
    )
    if not img_path or not os.path.exists(img_path) or os.path.getsize(img_path) <= 2000:
        raise RuntimeError(f"Missing or empty scene image before render (scene {clip_index + 1}): {img_path}")
    cmd = [
        "ffmpeg", "-y", "-i", img_path, "-vf", vf,
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-threads", "1", "-an", output_clip,
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as e:
        err_tail = (e.stderr or b"").decode("utf-8", errors="replace")[-400:]
        raise RuntimeError(f"FFmpeg Ken Burns failed on scene {clip_index + 1}: {err_tail}")


def _probe_clip_duration(video_path: str, fallback: float) -> float:
    """Returns exact media duration in seconds via ffprobe, with safe fallback."""
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                video_path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=20,
        ).decode("utf-8", errors="ignore").strip()
        val = float(out)
        if val > 0.2:
            return val
    except Exception:
        pass
    return max(0.2, float(fallback))


def _concat_fallback(inputs: list, out_path: str):
    """Safe stream/re-encode concatenation fallback if xfade rejects an argument."""
    if len(inputs) == 1:
        shutil.copyfile(inputs[0], out_path)
        return
    in_args = []
    v_labels = []
    for i, p in enumerate(inputs):
        in_args.extend(["-i", p])
        v_labels.append(f"[{i}:v]fps=18,settb=AVTB,setsar=1,setpts=PTS-STARTPTS[v{i}]")
    concat_filter = "".join(f"[v{i}]" for i in range(len(inputs))) + f"concat=n={len(inputs)}:v=1:a=0,format=yuv420p[vout]"
    cmd = [
        "ffmpeg", "-y", *in_args,
        "-filter_complex", ";".join(v_labels + [concat_filter]),
        "-map", "[vout]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-threads", "1", "-an", out_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _xfade_chain(inputs: list, durs: list, transitions: list, counter: int, fade: float, out_path: str) -> int:
    """
    Cross-fades `inputs` in order using actual probed durations and safe offset clamping so
    FFmpeg's xfade filter never receives an out-of-range offset or invalid transition name.
    """
    if len(inputs) == 1:
        shutil.copyfile(inputs[0], out_path)
        return counter

    safe_transitions = transitions or ["fade", "dissolve"]
    actual_durs = [
        _probe_clip_duration(p, durs[i] if i < len(durs) else 2.0)
        for i, p in enumerate(inputs)
    ]
    min_clip_dur = min(actual_durs)
    eff_fade = min(float(fade), max(0.15, min_clip_dur * 0.25))

    in_args = []
    for p in inputs:
        in_args.extend(["-i", p])

    filters = []
    for i in range(len(inputs)):
        filters.append(f"[{i}:v]fps=18,settb=AVTB,setsar=1,setpts=PTS-STARTPTS[v{i}]")

    # Running duration of the accumulated output stream so far
    running_dur = actual_durs[0]
    prev = "v0"
    used_transitions = 0
    for i in range(1, len(inputs)):
        raw_trans = safe_transitions[(counter + i - 1) % len(safe_transitions)]
        trans = re.sub(r"[^a-zA-Z0-9_]", "", str(raw_trans or "fade")) or "fade"
        max_offset = max(0.1, running_dur - eff_fade - 0.05)
        desired_offset = max(0.1, running_dur - eff_fade)
        offset = min(desired_offset, max_offset)
        filters.append(
            f"[{prev}][v{i}]xfade=transition={trans}:duration={eff_fade:.3f}:offset={offset:.3f}[xf{i}]"
        )
        prev = f"xf{i}"
        running_dur = max(0.5, offset + actual_durs[i])
        used_transitions += 1

    filters.append(f"[{prev}]format=yuv420p[vout]")
    try:
        subprocess.run([
            "ffmpeg", "-y", *in_args,
            "-filter_complex", ";".join(filters),
            "-map", "[vout]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
            "-threads", "1", "-an", out_path,
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        return counter + used_transitions
    except subprocess.CalledProcessError as e:
        err_tail = (e.stderr or b"").decode("utf-8", errors="replace")[-400:]
        print(f"[XFADE_WARN] xfade failed ({err_tail}), falling back to clean concat")
        try:
            _concat_fallback(inputs, out_path)
            return counter + used_transitions
        except subprocess.CalledProcessError as e2:
            err_tail2 = (e2.stderr or b"").decode("utf-8", errors="replace")[-400:]
            raise RuntimeError(f"FFmpeg xfade transition failed: {err_tail2}")


def _extract_gemini_omni_video(response_data: dict) -> bytes:
    """Find inline MP4 bytes in the Interactions API response."""
    def decode(encoded: str) -> bytes:
        if encoded.startswith("data:") and "," in encoded:
            encoded = encoded.split(",", 1)[1]
        return base64.b64decode(encoded)

    def find_video(node):
        if isinstance(node, dict):
            direct = node.get("output_video")
            if isinstance(direct, dict) and isinstance(direct.get("data"), str):
                return decode(direct["data"])
            if node.get("type") == "video" and isinstance(node.get("data"), str):
                return decode(node["data"])
            for value in node.values():
                found = find_video(value)
                if found:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = find_video(value)
                if found:
                    return found
        return None

    video_bytes = find_video(response_data)
    if video_bytes:
        return video_bytes
    detail = response_data.get("error") or response_data.get("status") or "No inline video was returned"
    raise RuntimeError(f"Gemini Omni response contained no video data ({str(detail)[:180]})")


def _generate_gemini_omni_clip(
    client: httpx.Client,
    image_path: str,
    motion_prompt: str,
    output_path: str,
    duration_sec: float,
    aspect_ratio: str,
) -> None:
    """Generate a short image-to-video clip, mute it, and fit it to the narration scene length."""
    api_keys = _get_gemini_video_keys()
    if not api_keys:
        raise RuntimeError("No Gemini video key configured. Set GEMINI_VIDEO_API_KEYS or GEMINI_API_KEY.")
    if not os.path.isfile(image_path):
        raise RuntimeError("Scene image is missing for Gemini video generation")

    with open(image_path, "rb") as image_file:
        image_b64 = base64.b64encode(image_file.read()).decode("ascii")
    prompt = (motion_prompt or "Animate the scene naturally.").strip()
    prompt = (
        "Create a short animated shot based on the supplied reference image. Preserve the same characters, "
        "clothing, colors, art style, and scene layout. Do not add text, logos, or new characters. "
        f"Use subtle, coherent character and environmental motion. Scene direction: {prompt}"
    )[:2200]
    ratio = aspect_ratio if aspect_ratio in ("9:16", "16:9", "1:1") else "9:16"
    model = _clean_env("GEMINI_VIDEO_MODEL", default="gemini-omni-1.2-flash")
    raw_path = f"{output_path}.raw.mp4"
    errors = []

    try:
        video_bytes = None
        for index, api_key in enumerate(api_keys, start=1):
            try:
                response = client.post(
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "input": [
                            {"type": "image", "data": image_b64, "mime_type": "image/jpeg"},
                            {"type": "text", "text": prompt},
                        ],
                        "response_format": {
                            "type": "video",
                            "duration": "6s",
                            "resolution": "720p",
                            "aspect_ratio": ratio,
                        },
                    },
                    timeout=600.0,
                )
                if response.status_code >= 400:
                    message = response.text[:240]
                    errors.append(f"key {index} HTTP {response.status_code}: {message}")
                    continue

                candidate_bytes = _extract_gemini_omni_video(response.json())
                if len(candidate_bytes) < 2000:
                    raise RuntimeError("Gemini Omni returned an empty or very small video")
                video_bytes = candidate_bytes
                break
            except Exception as e:
                errors.append(f"key {index}: {str(e)[:220]}")
        if video_bytes is None:
            raise RuntimeError("Gemini Omni video generation failed: " + " | ".join(errors[-4:]))

        with open(raw_path, "wb") as raw_file:
            raw_file.write(video_bytes)
        dims = ASPECT_RATIOS.get(ratio, ASPECT_RATIOS["9:16"])
        width, height = dims["w"], dims["h"]
        subprocess.run(
            [
                "ffmpeg", "-y", "-stream_loop", "-1", "-i", raw_path,
                "-t", f"{max(0.2, float(duration_sec)):.3f}",
                "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps=24,format=yuv420p,setpts=PTS-STARTPTS",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                "-threads", "1", "-movflags", "+faststart", output_path,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    finally:
        if os.path.exists(raw_path):
            os.remove(raw_path)


def build_reel_video(
    image_paths: list,
    durations: list,
    audio_path: str,
    output_mp4: str,
    job_id: str,
    transitions: list,
    ass_path: str | None = None,
    tone_key: str = "solo",
    aspect_ratio: str = "9:16",
    lipsync_meta: list | None = None,
    video_engine: str = "ffmpeg",
    motion_prompts: list | None = None,
):
    """
    Low-RAM Reel pipeline:
    1. Renders each scene with an eased, tone-matched camera move (sequentially).
    2. Concatenates scene clips at hard cuts so adjacent scene footage never overlaps.
    3. Muxes the mastered audio and burns the animated Hinglish captions.
    """
    batch_size = 3
    temp_files = []
    batch_paths = []
    stitched_video = os.path.join(OUTPUT_DIR, f"{job_id}_stitched.mp4")
    stitched_no_sub = os.path.join(OUTPUT_DIR, f"{job_id}_nosub.mp4")

    try:
        total = len(image_paths)
        # Do not stretch every short shot to 1.6 seconds: that accumulated
        # per-scene expansion makes the video drift away from the narration.
        durs = [max(float(d), 0.2) for d in durations]
        render_t0 = time.time()
        if job_id in JOBS:
            JOBS[job_id]["current"] = 0
            JOBS[job_id]["total"] = total
            JOBS[job_id]["eta_seconds"] = int(total * (75 if video_engine == "gemini_omni" else 8))

        omni_client = httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0)) if video_engine == "gemini_omni" else None

        try:
            for b_start in range(0, total, batch_size):
                idxs = list(range(b_start, min(b_start + batch_size, total)))
                clips = []
                for gi in idxs:
                    # Proper whole-frame animated scene (full-frame smooth camera motion across entire canvas)
                    render_dur = durs[gi]
                    clip_path = os.path.join(OUTPUT_DIR, f"{job_id}_kb_{gi}.mp4")
                    use_omni = video_engine == "gemini_omni" and omni_client is not None
                    if use_omni:
                        prompt = motion_prompts[gi] if motion_prompts and gi < len(motion_prompts) else "Add natural, subtle motion to the characters and environment. Preserve the image composition and character appearance."
                        try:
                            _generate_gemini_omni_clip(
                                omni_client,
                                image_paths[gi],
                                prompt,
                                clip_path,
                                render_dur,
                                aspect_ratio,
                            )
                        except Exception as e:
                            warning = f"Scene {gi + 1}: Gemini video generation failed; used FFmpeg motion instead ({str(e)[:180]})"
                            print(f"[GEMINI_VIDEO_FALLBACK] {warning}")
                            if job_id in JOBS:
                                JOBS[job_id].setdefault("video_warnings", []).append(warning)
                            render_ken_burns_clip(image_paths[gi], render_dur, gi, clip_path, tone_key, aspect_ratio)
                    else:
                        render_ken_burns_clip(image_paths[gi], render_dur, gi, clip_path, tone_key, aspect_ratio)
                    temp_files.append(clip_path)
                    clips.append(clip_path)
                    if job_id in JOBS:
                        done_count = gi + 1
                        elapsed_r = time.time() - render_t0
                        avg_per_scene = elapsed_r / max(done_count, 1)
                        remaining = max(0, total - done_count)
                        JOBS[job_id]["current"] = done_count
                        JOBS[job_id]["eta_seconds"] = int(round(remaining * max(avg_per_scene, 8 if video_engine == "ffmpeg" else 60) + 6))

                batch_out = os.path.join(OUTPUT_DIR, f"{job_id}_batch_{b_start}.mp4")
                _concat_fallback(clips, batch_out)
                for cp in clips:
                    if os.path.exists(cp):
                        os.remove(cp)
                batch_paths.append(batch_out)
                temp_files.append(batch_out)
        finally:
            if omni_client is not None:
                omni_client.close()

        temp_files.extend([stitched_video, stitched_no_sub])
        _concat_fallback(batch_paths, stitched_video)

        subprocess.run([
            "ffmpeg", "-y",
            "-i", stitched_video,
            "-i", audio_path,
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-threads", "1",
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
    bgm_path: str | None,
    bgm_is_temp: bool,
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
    aspect_ratio: str = "9:16",
    caption_style: str = "yellow_pop",
    soundtrack_cues: list | None = None,
    quotes_only_srt: bool = True,
    enable_lipsync: bool = True,
    video_engine: str = "ffmpeg",
):
    try:
        tone_key = reel_tone.lower().strip()
        if tone_key not in TONE_PRESETS:
            tone_key = "solo"
        preset = TONE_PRESETS[tone_key]
        use_sfx = enable_sfx and preset.get("default_sfx_allowed", True)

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

        intro_ms = 800 if tone_key in ("comedy", "sales") else 2000
        outro_ms = 1500 if tone_key in ("comedy", "sales") else 3000

        full_narration = AudioSegment.empty()
        base_pause_ms = preset["pause_ms"]
        image_paths = []
        scene_durations = []
        motion_prompts = []
        chunk_timings = []
        sfx_events = []  # list of (position_ms, cue_name)
        sfx_counts = {}
        last_sfx_cue, last_sfx_pos = None, -10**9
        max_per_cue = 2 if len(chunks) <= 12 else 3
        last_idx = len(chunks) - 1

        with httpx.Client(timeout=60.0) as client:
            for idx, chunk in enumerate(chunks):
                JOBS[job_id]["current"] = idx + 1
                text_to_speak = chunk

                if mode == "translate" and not already_in_target:
                    text_to_speak = translate_chunk(client, chunk, target_lang, translate_headers, tone_key)

                # Narration via Bodhan Indic-Speak with the analyzed delivery style.
                spoken_clean = clean_for_tts(text_to_speak) or text_to_speak

                # Analyze before synthesis so Bodhan gets the line's emotion/style
                # as part of the request, instead of applying emotion only afterward.
                estimated_sec = max(1.0, len(re.findall(r"\S+", spoken_clean)) / 2.6)
                num_scenes = 0
                if output_format == "video":
                    approx_sec = estimated_sec + base_pause_ms / 1000.0
                    num_scenes = max(1, min(3, int(round(approx_sec / preset["scene_cut_sec"]))))
                    if approx_sec >= 4.0 and num_scenes < 2:
                        num_scenes = 2
                analysis = analyze_chunk_for_reel(
                    client=client,
                    text_chunk=spoken_clean,
                    target_lang=target_lang,
                    visual_style=visual_style,
                    tone_key=tone_key,
                    num_scenes=num_scenes,
                    want_video=(output_format == "video"),
                    enable_sfx=use_sfx,
                )
                sc_emo = analysis.get("emotion") or heuristic_emotion(spoken_clean)[0]
                sc_int = int(analysis.get("intensity") or heuristic_emotion(spoken_clean)[1])
                wav_bytes = synthesize_bodhan_tts(
                    client, spoken_clean, voice, target_lang, headers,
                    emotion=sc_emo, tone_key=tone_key,
                )

                wav_path = os.path.join(OUTPUT_DIR, f"{job_id}_{idx}.wav")
                with open(wav_path, "wb") as f:
                    f.write(wav_bytes)

                seg = AudioSegment.from_wav(wav_path)
                os.remove(wav_path)
                seg = level_voice(apply_prosody(seg, sc_emo, sc_int))

                seg_ms = len(seg)

                # Record exact spoken start/end timestamps (offset by intro_ms for final audio)
                chunk_start_ms = intro_ms + len(full_narration)
                chunk_end_ms = chunk_start_ms + seg_ms
                caption_for_srt = analysis["romanized_text"]
                if quotes_only_srt:
                    quoted_src = extract_quoted_dialogues(text_to_speak)
                    if quoted_src:
                        quoted_rom = extract_quoted_dialogues(analysis["romanized_text"])
                        caption_for_srt = quoted_rom or quoted_src
                    else:
                        caption_for_srt = ""
                if caption_for_srt.strip():
                    chunk_timings.append({
                        "start_ms": chunk_start_ms,
                        "end_ms": chunk_end_ms,
                        "text": caption_for_srt.strip(),
                    })

                # If an SFX cue triggers on this punchline, give it breathing room right after speech
                # Placement rules: skip the hook (first line) and the last line (the outro laugh owns the ending),
                # no back-to-back repeats, minimum spacing, and a cap per effect so it never feels spammy.
                cue = analysis["sfx_cue"]
                effective_pause_ms = base_pause_ms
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
                    # The effect starts 80 ms after speech. Leave enough silence
                    # for it to finish before the next spoken line begins.
                    effective_pause_ms = max(base_pause_ms, min(2600, len(sfx_seg) + 180))

                scene_audio = seg + AudioSegment.silent(duration=effective_pause_ms)
                full_narration += scene_audio
                chunk_sec = len(scene_audio) / 1000.0

                # Auto-generate multiple synced 2D cartoon frames per chunk via Cloudflare Workers AI
                if output_format == "video" and analysis["scene_prompts"]:
                    per_scene_sec = chunk_sec / len(analysis["scene_prompts"])
                    for s_idx, prompt in enumerate(analysis["scene_prompts"]):
                        img_path = os.path.join(OUTPUT_DIR, f"{job_id}_scene_{idx}_{s_idx}.jpg")
                        generate_scene_image(client, prompt, img_path, aspect_ratio)
                        image_paths.append(img_path)
                        scene_durations.append(per_scene_sec)
                        motion_prompts.append(f"Animate the visual action: {prompt}. Story context: {text_to_speak}")

        # Build synced Hinglish SRT + ASS captions
        srt_entries = build_subtitle_entries(chunk_timings)
        out_srt = os.path.join(OUTPUT_DIR, f"{job_id}.srt")
        out_ass = os.path.join(OUTPUT_DIR, f"{job_id}.ass")
        write_srt_and_ass(srt_entries, out_srt, out_ass, aspect_ratio=aspect_ratio, caption_style=caption_style)
        JOBS[job_id]["srt_file"] = out_srt
        JOBS[job_id]["has_srt"] = True
        JOBS[job_id]["sfx_used"] = [cue for _, cue in sfx_events]

        JOBS[job_id]["status"] = "mixing"

        # Load signature outro laugh for every video reel and ensure outro_ms fits it cleanly
        outro_laugh = get_outro_laugh_sfx() if output_format == "video" else None
        if outro_laugh is not None:
            outro_ms = max(outro_ms, len(outro_laugh) + 400)

        total_ms = len(full_narration) + intro_ms + outro_ms
        # Export pure generated voiceover track so it is always available alongside video
        out_voice_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}_voice.mp3")
        AudioSegment.silent(duration=intro_ms).append(full_narration, crossfade=0).export(
            out_voice_mp3, format="mp3", bitrate="160k"
        )
        JOBS[job_id]["voice_file"] = out_voice_mp3
        JOBS[job_id]["has_voice"] = True

        if bgm_path and os.path.exists(bgm_path):
            bgm = AudioSegment.from_file(bgm_path) + bgm_db
            bgm_looped = (
                (bgm * ((total_ms // len(bgm)) + 1))[:total_ms]
                .fade_in(min(intro_ms, 1500))
                .fade_out(min(outro_ms, 2500))
            )
            bgm_looped = duck_music_under_narration(bgm_looped, full_narration, intro_ms)
            final_audio = bgm_looped.overlay(full_narration, position=intro_ms)
            del bgm, bgm_looped
        else:
            final_audio = AudioSegment.silent(duration=total_ms).overlay(full_narration, position=intro_ms)

        # Apply user-specified timestamped inbuilt soundtracks & SFX
        if soundtrack_cues:
            final_audio = apply_timestamped_soundtracks(
                final_audio, soundtrack_cues, total_ms,
                narration=full_narration, voice_start_ms=intro_ms,
            )

        # Overlay script-aware laugh & meme sound effects at exact punchline timestamps
        for pos_ms, cue in sfx_events:
            sfx_seg = get_or_generate_sfx(cue)
            if sfx_seg is not None:
                sfx_seg = sfx_seg - 2
                final_audio = final_audio.overlay(sfx_seg, position=min(pos_ms, max(0, len(final_audio) - 200)))

        # Always overlay the signature laugh sound at the end of every video reel
        if outro_laugh is not None:
            outro_pos = intro_ms + len(full_narration)
            final_audio = final_audio.overlay(outro_laugh, position=outro_pos)

        out_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}.mp3")
        final_audio.export(out_mp3, format="mp3", bitrate="192k")
        JOBS[job_id]["audio_file"] = out_mp3
        JOBS[job_id]["has_audio"] = True

        # Free pydub RAM before FFmpeg starts (critical on Render 512 MB free tier)
        del full_narration, final_audio, outro_laugh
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
                aspect_ratio=aspect_ratio,
                video_engine=video_engine,
                motion_prompts=motion_prompts,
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
    finally:
        if book_path and os.path.exists(book_path):
            try:
                os.remove(book_path)
            except OSError:
                pass
        if bgm_is_temp and bgm_path and os.path.exists(bgm_path):
            try:
                os.remove(bgm_path)
            except OSError:
                pass


@app.post("/api/create-job")
async def create_job(
    background_tasks: BackgroundTasks,
    bgm: Optional[UploadFile] = File(default=None),
    bgm_preset: str = Form("none"),
    book: Optional[UploadFile] = File(default=None),
    script_text: str = Form(""),
    source_lang: str = Form("sa"),
    target_lang: str = Form("hi"),
    voice: str = Form("Amit"),
    mode: str = Form("already_translated"),
    bgm_db: int = Form(-24),
    preview: bool = Form(True),
    output_format: str = Form("audio"),
    visual_style: str = Form("2D Indian Cartoon"),
    reel_tone: str = Form("comedy"),
    enable_sfx: bool = Form(False),
    burn_subtitles: bool = Form(True),
    aspect_ratio: str = Form("9:16"),
    caption_style: str = Form("yellow_pop"),
    soundtrack_cues_json: str = Form("[]"),
    quotes_only_srt: bool = Form(True),
    video_engine: str = Form("ffmpeg"),
    x_passcode: str = Header(default=""),
):
    if not _authorized(x_passcode):
        raise HTTPException(status_code=401, detail="Invalid team passcode")

    if book is None and not script_text.strip():
        raise HTTPException(status_code=400, detail="Upload a script file or paste script text")
    if video_engine not in ("ffmpeg", "gemini_omni"):
        raise HTTPException(status_code=400, detail="Unsupported video engine")
    if output_format == "video" and video_engine == "gemini_omni" and not _get_gemini_video_keys():
        raise HTTPException(status_code=400, detail="Gemini Omni video is selected but no Gemini video API key is configured")

    try:
        soundtrack_cues = json.loads(soundtrack_cues_json) if soundtrack_cues_json else []
        if not isinstance(soundtrack_cues, list):
            soundtrack_cues = []
    except Exception:
        soundtrack_cues = []

    _prune_old_jobs()
    job_id = str(uuid.uuid4())[:8]
    if book is not None and book.filename:
        book_name = os.path.basename(book.filename.replace("\\", "/"))
        if not book_name:
            raise HTTPException(status_code=400, detail="Uploaded book must have a filename")
        book_path = os.path.join(OUTPUT_DIR, f"{job_id}_{book_name}")
        with open(book_path, "wb") as f:
            shutil.copyfileobj(book.file, f)
    else:
        book_name = f"script_{job_id}.txt"
        book_path = os.path.join(OUTPUT_DIR, book_name)
        with open(book_path, "w", encoding="utf-8") as f:
            f.write(script_text.strip())

    bgm_path = None
    bgm_is_temp = False
    if bgm is not None and bgm.filename:
        bgm_name = os.path.basename(bgm.filename.replace("\\", "/"))
        bgm_path = os.path.join(OUTPUT_DIR, f"{job_id}_{bgm_name}")
        with open(bgm_path, "wb") as f:
            shutil.copyfileobj(bgm.file, f)
        bgm_is_temp = True
    elif bgm_preset and bgm_preset != "none":
        bgm_path = get_or_generate_builtin_bgm(bgm_preset)

    JOBS[job_id] = {"status": "queued", "current": 0, "total": 0, "has_srt": False, "has_audio": False, "has_voice": False}
    background_tasks.add_task(
        process_job,
        job_id,
        book_path,
        book_name,
        bgm_path,
        bgm_is_temp,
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
        aspect_ratio,
        caption_style,
        soundtrack_cues,
        quotes_only_srt,
        True,
        video_engine,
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


# ============================================================================
# MICRODRAMA STUDIO & TIMESTAMPED SOUNDTRACK EXTENSIONS
# ============================================================================

BGM_CACHE_DIR = os.path.join(OUTPUT_DIR, "bgm_cache")
VOICE_PREVIEW_DIR = os.path.join(OUTPUT_DIR, "voice_previews")
os.makedirs(BGM_CACHE_DIR, exist_ok=True)
os.makedirs(VOICE_PREVIEW_DIR, exist_ok=True)

DRAFTS = {}

BUILTIN_BGMS = {
    "upbeat_comedy": {
        "label": "Upbeat Comedy",
        "mood": "Playful, bouncy rhythm",
        "lavfi": "aevalsrc='0.14*sin(2*PI*261.63*t)*abs(sin(2*PI*2*t))+0.10*sin(2*PI*329.63*t)*abs(sin(2*PI*4*t))+0.08*sin(2*PI*392.00*t)*abs(sin(2*PI*1*t))':s=24000:d=16",
    },
    "suspense_drama": {
        "label": "Suspense Microdrama",
        "mood": "Tense cinematic pulse for twists",
        "lavfi": "aevalsrc='0.18*sin(2*PI*73.42*t)*(0.5+0.5*sin(2*PI*1.5*t))+0.10*sin(2*PI*110*t)*abs(sin(2*PI*0.5*t))+0.06*sin(2*PI*155.56*t)*(0.4+0.6*sin(2*PI*0.25*t))':s=24000:d=16",
    },
    "warm_story": {
        "label": "Warm Storytelling",
        "mood": "Gentle, cozy acoustic pad",
        "lavfi": "aevalsrc='0.15*sin(2*PI*220*t)*(0.6+0.4*sin(2*PI*0.25*t))+0.10*sin(2*PI*277.18*t)*(0.5+0.5*sin(2*PI*0.5*t))+0.07*sin(2*PI*329.63*t)':s=24000:d=16",
    },
    "inspiring_rise": {
        "label": "Inspiring Rise",
        "mood": "Uplifting motivational swell",
        "lavfi": "aevalsrc='0.14*sin(2*PI*196*t)*(0.7+0.3*sin(2*PI*0.5*t))+0.11*sin(2*PI*246.94*t)+0.09*sin(2*PI*293.66*t)*(0.5+0.5*sin(2*PI*1*t))':s=24000:d=16",
    },
    "lofi_chill": {
        "label": "Lo-Fi Chill",
        "mood": "Smooth, relaxed lo-fi hum",
        "lavfi": "aevalsrc='0.14*sin(2*PI*174.61*t)+0.10*sin(2*PI*220*t)*(0.6+0.4*sin(2*PI*0.5*t))+0.06*sin(2*PI*261.63*t)*abs(sin(2*PI*1*t))':s=24000:d=16",
    },
    "serene_devotional": {
        "label": "Serene Devotional",
        "mood": "Calm tanpura-style drone",
        "lavfi": "aevalsrc='0.18*sin(2*PI*130.81*t)+0.12*sin(2*PI*196.00*t)*(0.7+0.3*sin(2*PI*0.2*t))+0.08*sin(2*PI*261.63*t)*(0.6+0.4*sin(2*PI*0.35*t))':s=24000:d=16",
    },
}

VOICE_PREVIEW_SAMPLES = {
    "hi": "नमस्ते! आज हम एक शानदार कहानी और माइक्रोड्रामा बनाने जा रहे हैं।",
    "bn": "নমস্কার! আজ আমরা দারুণ একটা মাইক্রোড্রামা আর গল্প বানাতে চলেছি।",
    "ta": "வணக்கம்! இன்று நாம் ஒரு சுவாரஸ்யமான கதையை உருவாக்கப் போகிறோம்.",
    "te": "నమస్కారం! ఈరోజు మనం ఒక అద్భుతమైన కథను రూపొందించబోతున్నాం.",
    "mr": "नमस्कार! आज आपण एक छान गोष्ट आणि रील तयार करणार आहोत.",
    "gu": "નમસ્તે! આજે આપણે એક સરસ વાર્તા અને રીલ બનાવવા જઈ રહ્યા છીએ.",
    "kn": "ನಮಸ್ಕಾರ! ಇಂದು ನಾವು ಒಂದು ಅದ್ಭುತ ಕಥೆಯನ್ನು ರಚಿಸಲಿದ್ದೇವೆ.",
    "ml": "നമസ്കാരം! ഇന്ന് നമ്മൾ ഒരു മനോഹരമായ കഥ നിർമ്മിക്കാൻ പോകുകയാണ്.",
    "pa": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ! ਅੱਜ ਅਸੀਂ ਇੱਕ ਸ਼ਾਨਦਾਰ ਕਹਾਣੀ ਬਣਾਉਣ ਜਾ ਰਹੇ ਹਾਂ।",
    "sa": "नमस्ते! अद्य वयं एकां सुन्दरीं कथां रचयामः।",
    "en": "Hello! Let us turn your script into an engaging microdrama and animatic video.",
}


def get_or_generate_builtin_bgm(preset_id: str) -> str | None:
    if not preset_id or preset_id == "none":
        return None
    cfg = BUILTIN_BGMS.get(preset_id)
    if not cfg:
        return None
    out_wav = os.path.join(BGM_CACHE_DIR, f"{preset_id}.wav")
    if os.path.exists(out_wav):
        return out_wav
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", cfg["lavfi"], "-ar", "24000", "-ac", "1", out_wav],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_wav


def duck_music_under_narration(
    music: AudioSegment,
    narration: AudioSegment,
    voice_start_ms: int,
    music_start_ms: int = 0,
    duck_db: float = 9.0,
    block_ms: int = 100,
) -> AudioSegment:
    """Lower music smoothly under speech so it does not mask or sound like a second voice."""
    if len(music) == 0 or len(narration) == 0:
        return music
    active = []
    for offset in range(0, len(music), block_ms):
        voice_offset = music_start_ms + offset - voice_start_ms
        voice_chunk = narration[max(0, voice_offset):max(0, voice_offset) + block_ms] if 0 <= voice_offset < len(narration) else AudioSegment.empty()
        active.append(len(voice_chunk) > 0 and voice_chunk.dBFS > -48.0)

    smoothed = []
    for idx in range(len(active)):
        nearby = active[max(0, idx - 2):min(len(active), idx + 3)]
        smoothed.append(-abs(float(duck_db)) * (sum(nearby) / max(1, len(nearby))))

    blocks = []
    for idx, offset in enumerate(range(0, len(music), block_ms)):
        block = music[offset:offset + block_ms]
        block = block.apply_gain(smoothed[idx]) if smoothed[idx] else block
        blocks.append(block.raw_data)
    return music[:0]._spawn(b"".join(blocks))


def apply_timestamped_soundtracks(
    final_audio: AudioSegment,
    cues: list,
    total_ms: int,
    narration: AudioSegment | None = None,
    voice_start_ms: int = 0,
) -> AudioSegment:
    """
    Overlays user-scheduled built-in soundtracks (BGM) and SFX at exact timestamps.
    Cue format: {"start": "00:05", "end": "00:18" (optional), "track": "suspense_drama"|"what_meme", "kind": "bgm"|"sfx", "volume_db": -18}
    """
    for item in cues:
        if not isinstance(item, dict):
            continue
        track = str(item.get("track", "")).strip()
        if not track or track == "none":
            continue
        start_ms = parse_timestamp_ms(item.get("start", 0))
        if start_ms >= total_ms:
            continue
        kind = str(item.get("kind", "")).strip().lower()
        if not kind:
            kind = "bgm" if track in BUILTIN_BGMS else "sfx"
        vol_db = item.get("volume_db")

        if kind == "bgm" and track in BUILTIN_BGMS:
            bgm_file = get_or_generate_builtin_bgm(track)
            if not bgm_file or not os.path.exists(bgm_file):
                continue
            end_raw = item.get("end", "")
            end_ms = parse_timestamp_ms(end_raw) if str(end_raw).strip() else total_ms
            if end_ms <= start_ms:
                end_ms = total_ms
            seg_len = min(end_ms, total_ms) - start_ms
            if seg_len < 200:
                continue
            seg = AudioSegment.from_file(bgm_file)
            gain = float(vol_db) if vol_db is not None else -20.0
            seg = seg + gain
            looped = (seg * ((seg_len // max(len(seg), 1)) + 1))[:seg_len]
            fade_ms = min(400, seg_len // 4)
            looped = looped.fade_in(fade_ms).fade_out(fade_ms)
            if narration is not None:
                looped = duck_music_under_narration(
                    looped, narration, voice_start_ms, music_start_ms=start_ms,
                )
            final_audio = final_audio.overlay(looped, position=start_ms)
        else:
            sfx_seg = get_or_generate_sfx(track, max_ms=5000)
            if sfx_seg is None:
                continue
            if vol_db is not None:
                # sfx_seg is already levelled to SFX_TARGET_DBFS; treat volume_db as relative trim (-20..+6)
                sfx_seg = sfx_seg + max(-24.0, min(8.0, float(vol_db)))
            final_audio = final_audio.overlay(sfx_seg, position=min(start_ms, max(0, total_ms - 150)))
    return final_audio


@app.get("/api/bgm-library")
def get_bgm_library():
    return {
        "presets": [
            {"id": k, "label": v["label"], "mood": v["mood"]}
            for k, v in BUILTIN_BGMS.items()
        ]
    }


@app.get("/api/bgm-preview/{preset_id}")
def preview_builtin_bgm(preset_id: str):
    path = get_or_generate_builtin_bgm(preset_id)
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="BGM preset not found")
    return FileResponse(path, media_type="audio/wav", filename=f"{preset_id}.wav")


@app.get("/api/sfx-preview/{cue}")
def preview_sfx_cue(cue: str):
    safe_cue = re.sub(r"[^a-zA-Z0-9_-]", "", cue)
    if not safe_cue or safe_cue == "none":
        raise HTTPException(status_code=404, detail="SFX not found")
    custom_path = find_sfx_file(safe_cue)
    if custom_path and os.path.exists(custom_path):
        media = "audio/wav" if custom_path.lower().endswith(".wav") else "audio/mpeg"
        return FileResponse(custom_path, media_type=media, filename=os.path.basename(custom_path))
    seg = get_or_generate_sfx(safe_cue)
    if seg is None:
        raise HTTPException(status_code=404, detail="SFX not available")
    cached_wav = os.path.join(SFX_CACHE_DIR, f"{safe_cue}.wav")
    if os.path.exists(cached_wav):
        return FileResponse(cached_wav, media_type="audio/wav", filename=f"{safe_cue}.wav")
    raise HTTPException(status_code=404, detail="SFX preview unavailable")


@app.get("/api/download-audio/{job_id}")
def download_mixed_audio(job_id: str):
    job = JOBS.get(job_id)
    if not job or not job.get("audio_file") or not os.path.exists(job["audio_file"]):
        raise HTTPException(status_code=404, detail="Mixed audio file not ready")
    return FileResponse(
        job["audio_file"],
        media_type="audio/mpeg",
        filename=f"MixedAudio_{job_id}.mp3",
    )


@app.get("/api/download-voice/{job_id}")
def download_voice_only(job_id: str):
    job = JOBS.get(job_id)
    if not job or not job.get("voice_file") or not os.path.exists(job["voice_file"]):
        raise HTTPException(status_code=404, detail="Voiceover file not ready")
    return FileResponse(
        job["voice_file"],
        media_type="audio/mpeg",
        filename=f"Voiceover_{job_id}.mp3",
    )


class VoicePreviewRequest(BaseModel):
    voice: str = "Amit"
    target_lang: str = "hi"


@app.post("/api/preview-voice")
def preview_voice(req: VoicePreviewRequest, x_passcode: str = Header(default="")):
    if not _authorized(x_passcode):
        raise HTTPException(status_code=401, detail="Invalid team passcode")
    safe_voice = re.sub(r"[^a-zA-Z0-9_-]", "", req.voice) or "Amit"
    safe_lang = re.sub(r"[^a-zA-Z0-9_-]", "", req.target_lang) or "hi"
    cache_path = os.path.join(VOICE_PREVIEW_DIR, f"{safe_lang}_{safe_voice}.wav")
    if not os.path.exists(cache_path):
        sample_text = VOICE_PREVIEW_SAMPLES.get(safe_lang, VOICE_PREVIEW_SAMPLES["en"])
        headers = {"Authorization": f"Bearer {BODHAN_API_KEY}", "Content-Type": "application/json"}
        with httpx.Client(timeout=45.0) as client:
            wav_bytes = synthesize_bodhan_tts(client, sample_text, req.voice, req.target_lang, headers)
        with open(cache_path, "wb") as f:
            f.write(wav_bytes)
    return FileResponse(cache_path, media_type="audio/wav", filename=f"preview_{safe_lang}_{safe_voice}.wav")


class DraftStoryboardRequest(BaseModel):
    script_text: str
    target_lang: str = "hi"
    voice: str = "Amit"
    mode: str = "already_translated"
    reel_tone: str = "comedy"
    visual_style: str = "2D Indian Cartoon"
    aspect_ratio: str = "9:16"
    enable_sfx: bool = True
    preview: bool = False


def _run_draft_storyboard_job(job_id: str, draft_id: str, req: DraftStoryboardRequest):
    try:
        tone_key = req.reel_tone.lower().strip()
        if tone_key not in TONE_PRESETS:
            tone_key = "solo"
        mytho = is_mythology_context(req.script_text, tone_key, req.visual_style)
        if mytho:
            tone_key = "devotional"
        preset = TONE_PRESETS[tone_key]
        use_sfx = bool(req.enable_sfx) and (not mytho) and preset.get("default_sfx_allowed", True)

        raw_lines = [ln.strip() for ln in req.script_text.strip().splitlines() if ln.strip()]
        stripped_lines, detected_speakers, detected_names = detect_speaker_labels(raw_lines)
        if detected_speakers:
            # In the storyboard editor, each non-empty line is an explicit
            # scene. Combining several short lines into 220-character chunks
            # silently turned (for example) ten scenes into about five.
            chunks = stripped_lines
            speakers = detected_speakers
            speaker_names = detected_names or [""] * len(chunks)
        elif len(raw_lines) > 1:
            chunks = raw_lines
            speakers = ["A"] * len(chunks)
            speaker_names = [""] * len(chunks)
        else:
            chunks = chunk_text(req.script_text.strip(), max_chars=220)
            speakers = ["A"] * len(chunks)
            speaker_names = [""] * len(chunks)
        if req.preview:
            chunks = chunks[:4]
            speakers = speakers[:4]
            speaker_names = speaker_names[:4]

        JOBS[job_id]["total"] = len(chunks)
        JOBS[job_id]["status"] = "processing"

        translate_headers = {
            "Authorization": f"Bearer {BODHAN_TRANSLATE_KEY or BODHAN_API_KEY}",
            "Content-Type": "application/json",
        }

        scenes = []
        with httpx.Client(timeout=60.0) as client:
            for idx, chunk in enumerate(chunks):
                JOBS[job_id]["current"] = idx + 1
                spoken_text = chunk
                if req.mode == "translate":
                    spoken_text = translate_chunk(client, chunk, req.target_lang, translate_headers, tone_key)
                speaker_name = speaker_names[idx] if idx < len(speaker_names) else ""

                analysis = analyze_chunk_for_reel(
                    client=client,
                    text_chunk=spoken_text,
                    target_lang=req.target_lang,
                    visual_style=req.visual_style,
                    tone_key=tone_key,
                    num_scenes=1,
                    want_video=True,
                    enable_sfx=use_sfx,
                    speaker_name=speaker_name,
                )

                prompt = (
                    analysis["scene_prompts"][0]
                    if analysis["scene_prompts"]
                    else f"Expressive 2D Indian cartoon animatic frame, {CARTOON_BASE_STYLE}"
                )
                img_filename = f"{draft_id}_scene_{idx}.jpg"
                img_path = os.path.join(OUTPUT_DIR, img_filename)
                image_ok = False
                try:
                    generate_scene_image(client, prompt, img_path, req.aspect_ratio)
                    image_ok = os.path.exists(img_path) and os.path.getsize(img_path) > 2000
                except Exception as img_err:
                    JOBS[job_id]["image_error"] = f"Scene {idx + 1}: {str(img_err)[:200]}"
                    prev_img = next((os.path.join(OUTPUT_DIR, s["image_file"]) for s in reversed(scenes) if s.get("image_file") and os.path.exists(os.path.join(OUTPUT_DIR, s["image_file"])) and os.path.getsize(os.path.join(OUTPUT_DIR, s["image_file"])) > 2000), "")
                    if prev_img:
                        shutil.copyfile(prev_img, img_path)
                        image_ok = os.path.exists(img_path) and os.path.getsize(img_path) > 2000
                        print(f"[DRAFT_IMG] Reused verified prior scene image for scene {idx + 1} after error: {img_err}")

                quoted_src = extract_quoted_dialogues(spoken_text)
                quoted_rom = extract_quoted_dialogues(analysis["romanized_text"])
                caption_text = quoted_rom or quoted_src

                spk = speakers[idx] if idx < len(speakers) else "A"
                speaker_gender = analysis.get("speaker_gender", "unknown")
                sc_voice = voice_for_gender(req.target_lang, speaker_gender, req.voice)
                emo = analysis.get("emotion") or heuristic_emotion(spoken_text)[0]
                inten = int(analysis.get("intensity") or heuristic_emotion(spoken_text)[1])
                scenes.append({
                    "id": f"sc_{idx + 1}",
                    "text": spoken_text,
                    "caption": caption_text,
                    "voice": sc_voice,
                    "speaker": spk,
                    "character": speaker_name,
                    "character_gender": speaker_gender,
                    "emotion": emo,
                    "intensity": inten,
                    "pitch_st": 0.0,
                    "sfx_cue": analysis["sfx_cue"] if (0 < idx < len(chunks) - 1) else "none",
                    "visual_prompt": prompt,
                    "image_file": img_filename if image_ok else "",
                    "image_url": f"/api/scene-image/{draft_id}/{img_filename}" if image_ok else "",
                })

        DRAFTS[draft_id] = {
            "draft_id": draft_id,
            "aspect_ratio": req.aspect_ratio,
            "scenes": scenes,
        }
        JOBS[job_id]["draft_id"] = draft_id
        JOBS[job_id]["scenes"] = scenes
        if scenes and not all(s.get("image_url") for s in scenes) and JOBS[job_id].get("image_error"):
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = f"Image generation failed: {JOBS[job_id]['image_error']}"
        else:
            JOBS[job_id]["status"] = "completed"
    except Exception as e:
        JOBS[job_id]["status"] = "failed"
        JOBS[job_id]["error"] = str(e)


@app.post("/api/draft-storyboard")
def draft_storyboard(
    req: DraftStoryboardRequest,
    background_tasks: BackgroundTasks,
    x_passcode: str = Header(default=""),
):
    if not _authorized(x_passcode):
        raise HTTPException(status_code=401, detail="Invalid team passcode")
    if not req.script_text.strip():
        raise HTTPException(status_code=400, detail="Script text cannot be empty")

    _prune_old_jobs()
    job_id = f"dr_{uuid.uuid4().hex[:8]}"
    draft_id = str(uuid.uuid4())[:8]
    JOBS[job_id] = {
        "status": "queued",
        "current": 0,
        "total": 0,
        "draft_id": draft_id,
        "scenes": [],
    }
    background_tasks.add_task(_run_draft_storyboard_job, job_id, draft_id, req)
    return {"job_id": job_id, "draft_id": draft_id}


@app.get("/api/scene-image/{draft_id}/{filename}")
def get_scene_image(draft_id: str, filename: str):
    safe_name = os.path.basename(filename)
    img_path = os.path.join(OUTPUT_DIR, safe_name)
    if not os.path.exists(img_path):
        raise HTTPException(status_code=404, detail="Scene image not found")
    return FileResponse(img_path, media_type="image/jpeg")


class RegenerateImageRequest(BaseModel):
    draft_id: str
    prompt: str
    aspect_ratio: str = "9:16"


@app.post("/api/regenerate-scene-image")
def regenerate_scene_image(req: RegenerateImageRequest, x_passcode: str = Header(default="")):
    if not _authorized(x_passcode):
        raise HTTPException(status_code=401, detail="Invalid team passcode")
    img_filename = f"{req.draft_id}_regen_{uuid.uuid4().hex[:6]}.jpg"
    img_path = os.path.join(OUTPUT_DIR, img_filename)
    full_prompt = req.prompt.strip()
    if "2D" not in full_prompt and "cartoon" not in full_prompt.lower():
        full_prompt = f"{full_prompt}, {CARTOON_BASE_STYLE}"
    with httpx.Client(timeout=90.0) as client:
        generate_scene_image(client, full_prompt, img_path, req.aspect_ratio)
    return {
        "image_file": img_filename,
        "image_url": f"/api/scene-image/{req.draft_id}/{img_filename}",
    }


def process_storyboard_job(
    job_id: str,
    scenes: list,
    bgm_path: str | None,
    bgm_is_temp: bool,
    target_lang: str,
    bgm_db: int,
    output_format: str,
    reel_tone: str,
    enable_sfx: bool,
    burn_subtitles: bool,
    aspect_ratio: str,
    caption_style: str,
    soundtrack_cues: list | None = None,
    quotes_only_srt: bool = True,
    enable_lipsync: bool = True,
    video_engine: str = "ffmpeg",
):
    try:
        tone_key = reel_tone.lower().strip()
        if tone_key not in TONE_PRESETS:
            tone_key = "solo"
        preset = TONE_PRESETS[tone_key]
        use_sfx = enable_sfx and preset.get("default_sfx_allowed", True)

        JOBS[job_id]["total"] = len(scenes)
        JOBS[job_id]["status"] = "processing"
        headers = {
            "Authorization": f"Bearer {BODHAN_API_KEY}",
            "Content-Type": "application/json",
        }

        intro_ms = 800 if tone_key in ("comedy", "sales") else 1600
        outro_ms = 1500 if tone_key in ("comedy", "sales") else 2500
        video_fps = 18
        # Align the opening and ending as well as the individual scenes to the
        # renderer's frame grid, so the first line and final audio end precisely.
        intro_ms = int(round(math.ceil(intro_ms * video_fps / 1000.0) * 1000.0 / video_fps))
        outro_ms = int(round(math.ceil(outro_ms * video_fps / 1000.0) * 1000.0 / video_fps))

        full_narration = AudioSegment.empty()
        base_pause_ms = preset["pause_ms"]
        image_paths = []
        scene_durations = []
        motion_prompts = []
        lipsync_meta = []
        chunk_timings = []
        sfx_events = []

        with httpx.Client(timeout=60.0) as client:
            for idx, sc in enumerate(scenes):
                JOBS[job_id]["current"] = idx + 1
                raw_text = str(sc.get("text", "")).strip()
                if not raw_text:
                    continue
                spoken_clean = clean_for_tts(raw_text) or raw_text
                voice_name = str(sc.get("voice", "Amit")).strip() or "Amit"
                is_auto_timed = bool(sc.get("auto_timing"))
                scene_pause_ms = min(base_pause_ms, 220) if is_auto_timed else base_pause_ms
                sc_emo = str(sc.get("emotion") or "").strip().lower()
                try:
                    sc_int = max(1, min(3, int(sc.get("intensity") or 2)))
                except (TypeError, ValueError):
                    sc_int = 2
                if sc_emo not in EMOTIONS:
                    sc_emo, fallback_intensity = heuristic_emotion(spoken_clean)
                    if not sc.get("intensity"):
                        sc_int = fallback_intensity
                wav_bytes = synthesize_bodhan_tts(
                    client, spoken_clean, voice_name, target_lang, headers,
                    emotion=sc_emo, tone_key=tone_key,
                )

                wav_path = os.path.join(OUTPUT_DIR, f"{job_id}_sb_{idx}.wav")
                with open(wav_path, "wb") as f:
                    f.write(wav_bytes)
                seg = AudioSegment.from_wav(wav_path)
                os.remove(wav_path)
                sc_pitch = float(sc.get("pitch_st") or 0.0)
                sc_eq = str(sc.get("eq_filter") or "")
                seg = level_voice(apply_prosody(
                    seg, sc_emo, sc_int,
                    extra_pitch_st=sc_pitch,
                    eq_filter=sc_eq,
                    preserve_pitch=is_auto_timed or sc.get("character_gender") in ("male", "female"),
                ))

                seg_ms = len(seg)
                chunk_start_ms = intro_ms + len(full_narration)
                chunk_end_ms = chunk_start_ms + seg_ms

                # SRT & captions: strictly show ONLY dialogues inside "" when quotes_only_srt is True
                explicit_cap = str(sc.get("caption", "")).strip()
                if quotes_only_srt:
                    quoted_from_text = extract_quoted_dialogues(raw_text)
                    quoted_from_cap = extract_quoted_dialogues(explicit_cap)
                    if quoted_from_cap:
                        caption_text = quoted_from_cap
                    elif quoted_from_text:
                        caption_text = explicit_cap if explicit_cap else quoted_from_text
                    else:
                        caption_text = ""
                else:
                    caption_text = explicit_cap or spoken_clean

                if caption_text.strip():
                    chunk_timings.append({
                        "start_ms": chunk_start_ms,
                        "end_ms": chunk_end_ms,
                        "text": caption_text.strip(),
                    })

                cue = str(sc.get("sfx_cue", "none")).strip().lower()
                effective_pause_ms = scene_pause_ms
                if use_sfx and cue and cue != "none":
                    sfx_seg = get_or_generate_sfx(cue)
                    if sfx_seg is not None:
                        sfx_events.append((chunk_end_ms + 80, cue))
                        # Keep each effect inside the scene gap so it cannot cover
                        # the next line of dialogue.
                        if is_auto_timed:
                            # Let an enabled effect finish before the next
                            # character speaks; the video uses this exact gap.
                            effective_pause_ms = max(scene_pause_ms, len(sfx_seg) + 180)
                        else:
                            effective_pause_ms = max(base_pause_ms, min(2600, len(sfx_seg) + 180))

                target_dur_sec = sc.get("duration_sec")
                if target_dur_sec and not is_auto_timed:
                    try:
                        extra_ms = int(float(target_dur_sec) * 1000) - seg_ms
                        if extra_ms > effective_pause_ms:
                            effective_pause_ms = min(extra_ms, 6000)
                    except Exception:
                        pass

                scene_audio = seg + AudioSegment.silent(duration=effective_pause_ms)
                # Keep every narration boundary on the same 18 fps frame grid
                # used by the video renderer. This prevents small per-scene
                # rounding errors from accumulating into visible audio drift.
                frame_count = math.ceil(len(scene_audio) * video_fps / 1000.0)
                aligned_ms = math.ceil(frame_count * 1000.0 / video_fps)
                if aligned_ms > len(scene_audio):
                    scene_audio += AudioSegment.silent(duration=aligned_ms - len(scene_audio))
                full_narration += scene_audio
                chunk_sec = len(scene_audio) / 1000.0

                if output_format == "video":
                    img_file = os.path.basename(str(sc.get("image_file", "")))
                    img_path = os.path.join(OUTPUT_DIR, img_file) if img_file else ""
                    if not img_path or not os.path.exists(img_path) or os.path.getsize(img_path) <= 2000:
                        prompt = (
                            str(sc.get("visual_prompt", "")).strip()
                            or f"2D Indian cartoon animatic scene, {CARTOON_BASE_STYLE}"
                        )
                        img_path = os.path.join(OUTPUT_DIR, f"{job_id}_sb_gen_{idx}.jpg")
                        generate_scene_image(client, prompt, img_path, aspect_ratio)
                    if not os.path.exists(img_path) or os.path.getsize(img_path) <= 2000:
                        raise RuntimeError(f"Scene {idx + 1} image failed to save on disk")
                    image_paths.append(img_path)
                    scene_durations.append(chunk_sec)
                    motion_prompts.append(
                        f"Animate this scene while preserving its design. Match the character's expressions and gestures to the {sc_emo} emotion. "
                        f"Visual direction: {sc.get('visual_prompt', '')}. "
                        f"Story action: {raw_text}"
                    )
                    if enable_lipsync:
                        lipsync_meta.append({
                            "rms": _extract_rms_envelope(scene_audio, fps=12),
                            "emotion": sc_emo,
                            "voice": voice_name,
                        })
                    else:
                        lipsync_meta.append(None)

        srt_entries = build_subtitle_entries(chunk_timings)
        out_srt = os.path.join(OUTPUT_DIR, f"{job_id}.srt")
        out_ass = os.path.join(OUTPUT_DIR, f"{job_id}.ass")
        write_srt_and_ass(srt_entries, out_srt, out_ass, aspect_ratio=aspect_ratio, caption_style=caption_style)
        JOBS[job_id]["srt_file"] = out_srt
        JOBS[job_id]["has_srt"] = True
        JOBS[job_id]["sfx_used"] = [cue for _, cue in sfx_events]

        JOBS[job_id]["status"] = "mixing"
        outro_laugh = get_outro_laugh_sfx() if (output_format == "video" and use_sfx) else None
        if outro_laugh is not None:
            outro_ms = max(outro_ms, len(outro_laugh) + 400)

        total_ms = len(full_narration) + intro_ms + outro_ms

        # Always save pure created voiceover MP3 alongside the animatic video
        out_voice_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}_voice.mp3")
        AudioSegment.silent(duration=intro_ms).append(full_narration, crossfade=0).export(
            out_voice_mp3, format="mp3", bitrate="160k"
        )
        JOBS[job_id]["voice_file"] = out_voice_mp3
        JOBS[job_id]["has_voice"] = True

        if bgm_path and os.path.exists(bgm_path):
            bgm = AudioSegment.from_file(bgm_path) + bgm_db
            bgm_looped = (
                (bgm * ((total_ms // len(bgm)) + 1))[:total_ms]
                .fade_in(min(intro_ms, 1500))
                .fade_out(min(outro_ms, 2500))
            )
            bgm_looped = duck_music_under_narration(bgm_looped, full_narration, intro_ms)
            final_audio = bgm_looped.overlay(full_narration, position=intro_ms)
            del bgm, bgm_looped
        else:
            final_audio = AudioSegment.silent(duration=total_ms).overlay(full_narration, position=intro_ms)

        # Apply timestamped inbuilt soundtracks & SFX cues
        if soundtrack_cues:
            final_audio = apply_timestamped_soundtracks(
                final_audio, soundtrack_cues, total_ms,
                narration=full_narration, voice_start_ms=intro_ms,
            )

        for pos_ms, cue in sfx_events:
            sfx_seg = get_or_generate_sfx(cue)
            if sfx_seg is not None:
                sfx_seg = sfx_seg - 2
                final_audio = final_audio.overlay(sfx_seg, position=min(pos_ms, max(0, len(final_audio) - 200)))

        if outro_laugh is not None:
            outro_pos = intro_ms + len(full_narration)
            final_audio = final_audio.overlay(outro_laugh, position=outro_pos)

        out_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}.mp3")
        final_audio.export(out_mp3, format="mp3", bitrate="192k")
        JOBS[job_id]["audio_file"] = out_mp3
        JOBS[job_id]["has_audio"] = True

        del full_narration, final_audio, outro_laugh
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
                ass_path=out_ass if (burn_subtitles and srt_entries) else None,
                tone_key=tone_key,
                aspect_ratio=aspect_ratio,
                lipsync_meta=lipsync_meta if enable_lipsync else None,
                video_engine=video_engine,
                motion_prompts=motion_prompts,
            )
            if os.path.exists(out_ass):
                os.remove(out_ass)
            JOBS[job_id]["file"] = out_mp4
        else:
            JOBS[job_id]["file"] = out_mp3

        JOBS[job_id]["status"] = "completed"
    except Exception as e:
        JOBS[job_id]["status"] = "failed"
        JOBS[job_id]["error"] = str(e)
    finally:
        if bgm_is_temp and bgm_path and os.path.exists(bgm_path):
            try:
                os.remove(bgm_path)
            except OSError:
                pass


@app.post("/api/render-storyboard")
async def render_storyboard(
    background_tasks: BackgroundTasks,
    scenes_json: str = Form(...),
    target_lang: str = Form("hi"),
    bgm_preset: str = Form("upbeat_comedy"),
    bgm: Optional[UploadFile] = File(default=None),
    bgm_db: int = Form(-24),
    output_format: str = Form("video"),
    reel_tone: str = Form("comedy"),
    enable_sfx: bool = Form(False),
    burn_subtitles: bool = Form(True),
    aspect_ratio: str = Form("9:16"),
    caption_style: str = Form("yellow_pop"),
    soundtrack_cues_json: str = Form("[]"),
    quotes_only_srt: bool = Form(True),
    enable_lipsync: bool = Form(True),
    video_engine: str = Form("ffmpeg"),
    x_passcode: str = Header(default=""),
):
    if not _authorized(x_passcode):
        raise HTTPException(status_code=401, detail="Invalid team passcode")
    if video_engine not in ("ffmpeg", "gemini_omni"):
        raise HTTPException(status_code=400, detail="Unsupported video engine")
    if output_format == "video" and video_engine == "gemini_omni" and not _get_gemini_video_keys():
        raise HTTPException(status_code=400, detail="Gemini Omni video is selected but no Gemini video API key is configured")

    try:
        scenes = json.loads(scenes_json)
        if not isinstance(scenes, list) or not scenes:
            raise ValueError("Empty scenes")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid scenes_json payload")

    try:
        soundtrack_cues = json.loads(soundtrack_cues_json) if soundtrack_cues_json else []
        if not isinstance(soundtrack_cues, list):
            soundtrack_cues = []
    except Exception:
        soundtrack_cues = []

    _prune_old_jobs()
    job_id = str(uuid.uuid4())[:8]

    bgm_path = None
    bgm_is_temp = False
    if bgm is not None and bgm.filename:
        bgm_name = os.path.basename(bgm.filename.replace("\\", "/"))
        bgm_path = os.path.join(OUTPUT_DIR, f"{job_id}_{bgm_name}")
        with open(bgm_path, "wb") as f:
            shutil.copyfileobj(bgm.file, f)
        bgm_is_temp = True
    elif bgm_preset and bgm_preset != "none":
        bgm_path = get_or_generate_builtin_bgm(bgm_preset)

    JOBS[job_id] = {
        "status": "queued",
        "current": 0,
        "total": len(scenes),
        "started_at": time.time(),
        "eta_seconds": len(scenes) * 14,
        "has_srt": False,
        "has_audio": False,
        "has_voice": False,
        "video_warnings": [],
    }
    background_tasks.add_task(
        process_storyboard_job,
        job_id,
        scenes,
        bgm_path,
        bgm_is_temp,
        target_lang,
        bgm_db,
        output_format,
        reel_tone,
        enable_sfx,
        burn_subtitles,
        aspect_ratio,
        caption_style,
        soundtrack_cues,
        quotes_only_srt,
        enable_lipsync,
        video_engine,
    )
    return {"job_id": job_id}


# ============================================================================
# OPTION A: 100% FREE 2D CARTOON AUDIO LIP-SYNC + ONE-CLICK AUTO-DRAFT DIRECTOR
# ============================================================================

def _extract_rms_envelope(seg: AudioSegment, fps: int = 12) -> list:
    """Returns normalized 0.0..1.0 speech loudness per frame at `fps`."""
    frame_ms = max(1, int(round(1000.0 / fps)))
    n_frames = max(1, int(round(len(seg) / frame_ms)))
    raw = []
    for i in range(n_frames):
        chunk = seg[i * frame_ms : (i + 1) * frame_ms]
        raw.append(float(chunk.rms) if len(chunk) else 0.0)
    peak = max(raw) if raw else 1.0
    if peak < 1.0:
        return [0.0] * n_frames
    return [min(1.0, v / peak) for v in raw]


def render_lipsync_overlay_mov(
    rms_env: list,
    emotion: str,
    speaker_name: str,
    out_mov: str,
    fps: int = 12,
    size: int = 200,
) -> bool:
    """
    Renders a lightweight 2D cartoon speaking character overlay with audio-driven lip-sync
    (4 mouth visemes), auto-blink, emotion eyebrows, and subtle head bob using Pillow + FFmpeg.
    """
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False

    # Pick consistent shirt/accent color from speaker name
    palette = [
        (229, 154, 60),   # warm amber
        (94, 179, 246),   # sky blue
        (236, 112, 149),  # coral pink
        (110, 211, 154),  # mint green
        (178, 134, 248),  # lavender
    ]
    accent = palette[sum(ord(c) for c in (speaker_name or "A")) % len(palette)]
    skin = (242, 198, 158, 255)
    hair = (34, 28, 36, 255)
    ink = (22, 20, 26, 255)
    white = (255, 255, 255, 255)
    cheek = (240, 140, 140, 150)

    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "rgba",
        "-s", f"{size}x{size}",
        "-r", str(fps),
        "-i", "-",
        "-c:v", "png",
        "-threads", "1",
        out_mov,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        cx = size // 2
        for idx, amp in enumerate(rms_env):
            img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)

            # Circular backdrop badge
            d.ellipse([6, 6, size - 6, size - 6], fill=(16, 16, 22, 215), outline=(*accent, 255), width=4)

            # Subtle head bob when speaking
            bob = int(round(amp * 4.0)) if amp > 0.12 else 0
            cy = size // 2 - 4 - bob

            # Shoulders / shirt
            d.chord([cx - 56, cy + 36, cx + 56, cy + 120], start=180, end=360, fill=(*accent, 255), outline=ink, width=3)

            # Head
            d.ellipse([cx - 42, cy - 46, cx + 42, cy + 44], fill=skin, outline=ink, width=3)

            # Hair cap
            d.chord([cx - 44, cy - 52, cx + 44, cy + 12], start=185, end=355, fill=hair, outline=ink, width=3)

            # Rosy cheeks
            d.ellipse([cx - 32, cy + 4, cx - 18, cy + 14], fill=cheek)
            d.ellipse([cx + 18, cy + 4, cx + 32, cy + 14], fill=cheek)

            # Auto-blink every ~3 seconds
            blinking = (idx % (fps * 3)) in (fps * 3 - 2, fps * 3 - 1)
            eye_y = cy - 6
            if blinking:
                d.line([cx - 24, eye_y, cx - 10, eye_y], fill=ink, width=3)
                d.line([cx + 10, eye_y, cx + 24, eye_y], fill=ink, width=3)
            elif emotion in ("happy", "laughing"):
                d.arc([cx - 25, eye_y - 6, cx - 9, eye_y + 8], start=180, end=360, fill=ink, width=3)
                d.arc([cx + 9, eye_y - 6, cx + 25, eye_y + 8], start=180, end=360, fill=ink, width=3)
            else:
                er = 8 if emotion in ("surprised", "scared") else 6
                d.ellipse([cx - 17 - er, eye_y - er, cx - 17 + er, eye_y + er], fill=white, outline=ink, width=2)
                d.ellipse([cx + 17 - er, eye_y - er, cx + 17 + er, eye_y + er], fill=white, outline=ink, width=2)
                d.ellipse([cx - 19, eye_y - 2, cx - 13, eye_y + 4], fill=ink)
                d.ellipse([cx + 13, eye_y - 2, cx + 19, eye_y + 4], fill=ink)

            # Eyebrows by emotion
            brow_y = cy - 20
            if emotion == "angry":
                d.line([cx - 26, brow_y - 3, cx - 8, brow_y + 4], fill=ink, width=3)
                d.line([cx + 8, brow_y + 4, cx + 26, brow_y - 3], fill=ink, width=3)
            elif emotion in ("sad", "scared"):
                d.line([cx - 26, brow_y + 4, cx - 8, brow_y - 3], fill=ink, width=3)
                d.line([cx + 8, brow_y - 3, cx + 26, brow_y + 4], fill=ink, width=3)
            elif emotion in ("surprised", "excited"):
                d.line([cx - 25, brow_y - 5, cx - 9, brow_y - 5], fill=ink, width=3)
                d.line([cx + 9, brow_y - 5, cx + 25, brow_y - 5], fill=ink, width=3)
            else:
                d.line([cx - 24, brow_y, cx - 10, brow_y], fill=ink, width=3)
                d.line([cx + 10, brow_y, cx + 24, brow_y], fill=ink, width=3)

            # Audio-driven lip-sync mouth (4 visemes)
            my = cy + 20
            if amp < 0.12:
                # Closed mouth
                if emotion in ("happy", "excited", "laughing", "proud"):
                    d.arc([cx - 14, my - 6, cx + 14, my + 8], start=10, end=170, fill=ink, width=3)
                elif emotion in ("sad", "angry"):
                    d.arc([cx - 12, my, cx + 12, my + 12], start=190, end=350, fill=ink, width=3)
                else:
                    d.line([cx - 12, my + 2, cx + 12, my + 2], fill=ink, width=3)
            elif amp < 0.35:
                # Half open
                d.ellipse([cx - 12, my - 3, cx + 12, my + 9], fill=(155, 38, 52, 255), outline=ink, width=2)
            elif amp < 0.65:
                # Wide open
                d.ellipse([cx - 15, my - 5, cx + 15, my + 13], fill=(140, 28, 44, 255), outline=ink, width=2)
                d.chord([cx - 10, my + 3, cx + 10, my + 14], start=180, end=360, fill=(235, 110, 120, 255))
            else:
                # Loud / emphasis open
                d.ellipse([cx - 17, my - 7, cx + 17, my + 16], fill=(130, 22, 38, 255), outline=ink, width=2)
                d.rectangle([cx - 10, my - 6, cx + 10, my - 1], fill=white)
                d.chord([cx - 11, my + 5, cx + 11, my + 17], start=180, end=360, fill=(240, 115, 125, 255))

            proc.stdin.write(img.tobytes())
        proc.stdin.close()
        proc.wait(timeout=60)
        return proc.returncode == 0 and os.path.exists(out_mov)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return False


def overlay_lipsync_on_clip(base_clip: str, overlay_mov: str, out_clip: str, aspect_ratio: str = "9:16") -> bool:
    """Composites the transparent 2D lip-sync character badge onto the scene clip."""
    margin_bottom = 260 if aspect_ratio == "9:16" else (140 if aspect_ratio == "1:1" else 90)
    cmd = [
        "ffmpeg", "-y",
        "-i", base_clip,
        "-i", overlay_mov,
        "-filter_complex", f"[0:v][1:v]overlay=W-w-24:H-h-{margin_bottom}:shortest=1[vout]",
        "-map", "[vout]",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-threads", "1", "-an", out_clip,
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        return os.path.exists(out_clip)
    except Exception:
        return False


class AutoDraftScenesRequest(BaseModel):
    idea: str
    num_scenes: int | None = None
    duration_sec: int | None = None
    target_lang: str = "hi"
    reel_tone: str = "solo"
    visual_style: str = "2D Indian Cartoon"
    aspect_ratio: str = "9:16"
    enable_sfx: bool = False


_BRIEF_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
}
_BRIEF_NUMBER_PATTERN = r"(?:\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen)"


def _brief_number(token: str) -> float | None:
    token = str(token or "").strip().lower()
    if token in _BRIEF_NUMBER_WORDS:
        return float(_BRIEF_NUMBER_WORDS[token])
    try:
        return float(token)
    except (TypeError, ValueError):
        return None


def _explicit_scene_count_from_brief(brief: str) -> int | None:
    patterns = (
        rf"\b({_BRIEF_NUMBER_PATTERN})\s*[- ]?\s*(?:scenes?|shots?)\b",
        rf"\b(?:number\s+of\s+scenes?|scene\s+count)\s*(?:(?:is|should\s+be|:|=)\s*)?({_BRIEF_NUMBER_PATTERN})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, brief or "", flags=re.IGNORECASE)
        if match:
            value = _brief_number(match.group(1))
            if value is not None:
                return max(2, min(15, int(value)))
    return None


def _explicit_duration_from_brief(brief: str) -> int | None:
    quantity = rf"({_BRIEF_NUMBER_PATTERN})\s*(seconds?|secs?|s|minutes?|mins?|m)\b"
    patterns = (
        rf"\b(?:reel|video|animation)\s+(?:duration|length|runtime)\s*(?:of|is|:|=|about)?\s*{quantity}",
        rf"\b(?:duration|length|runtime)\s*(?:of|is|:|=|about)?\s*{quantity}",
        rf"\b{quantity}\s+(?:long\s+)?(?:reel|video|animation)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, brief or "", flags=re.IGNORECASE)
        if match:
            value = _brief_number(match.group(1))
            unit = match.group(2).lower()
            if value is not None:
                seconds = value * 60 if unit.startswith("m") else value
                return max(15, min(300, int(round(seconds))))
    return None


def _run_auto_draft_scenes_job(job_id: str, draft_id: str, req: AutoDraftScenesRequest):
    try:
        scene_keys = _get_gemini_image_keys() or ([GEMINI_API_KEY] if GEMINI_API_KEY else [])
        if not scene_keys:
            raise RuntimeError("GEMINI_API_KEY is not configured on the Render server")

        lang_name = LANG_NAMES.get(req.target_lang, req.target_lang)
        voices = LANG_VOICES.get(req.target_lang, ["Amit", "Kavya"])
        voice_gender_options = LANG_VOICE_GENDERS.get(req.target_lang, {})
        tone_key = req.reel_tone.lower().strip()
        if tone_key not in TONE_PRESETS:
            tone_key = "solo"
        mytho = is_mythology_context(req.idea, tone_key, req.visual_style)
        if mytho:
            tone_key = "devotional"
        preset = TONE_PRESETS[tone_key]
        use_sfx = bool(req.enable_sfx) and (not mytho) and preset.get("default_sfx_allowed", True)

        intro_sec = 0.8 if tone_key in ("comedy", "sales") else 1.6
        outro_sec = 1.5 if tone_key in ("comedy", "sales") else 2.5
        requested_scenes = req.num_scenes if req.num_scenes and req.num_scenes > 0 else None
        requested_duration = req.duration_sec if req.duration_sec and req.duration_sec > 0 else None
        if requested_scenes is None:
            requested_scenes = _explicit_scene_count_from_brief(req.idea)
        if requested_duration is None:
            requested_duration = _explicit_duration_from_brief(req.idea)
        if requested_scenes is None and requested_duration is not None:
            available = max(10.0, float(requested_duration) - intro_sec - outro_sec)
            num_scenes = max(2, min(15, int(round(available / 5.0))))
        elif requested_scenes is None:
            idea_words = len(re.findall(r"\w+", req.idea, flags=re.UNICODE))
            num_scenes = max(3, min(12, 3 + max(0, idea_words - 8) // 18))
        else:
            num_scenes = max(2, min(15, int(requested_scenes)))

        if requested_duration is None:
            total_dur = int(round(num_scenes * 5.0 + intro_sec + outro_sec))
        else:
            total_dur = int(requested_duration)
        total_dur = max(15, min(300, total_dur))
        avg_dur = round(max(1.0, total_dur - intro_sec - outro_sec) / num_scenes, 1)
        pause_budget = 0.22 * max(0, num_scenes - 1)
        speech_budget_sec = max(float(num_scenes), total_dur - intro_sec - outro_sec - pause_budget)
        target_words_per_scene = max(3, int(round(speech_budget_sec * 2.35 / num_scenes)))
        min_words_per_scene = max(2, int(round(target_words_per_scene * 0.78)))
        max_words_per_scene = max(min_words_per_scene + 1, int(round(target_words_per_scene * 1.22)))
        JOBS[job_id]["planned_scene_count"] = num_scenes
        JOBS[job_id]["target_duration_sec"] = total_dur

        real_sfx = available_real_sfx()
        sfx_list = list(real_sfx.keys()) if real_sfx else [c for c in VALID_SFX_CUES if c not in ("none", "laugh")]

        JOBS[job_id]["total"] = num_scenes
        JOBS[job_id]["status"] = "extracting"

        prompt = (
            f"You are an expert {lang_name} microdrama director and screenwriter.\n"
            f"Follow the user's instructions below STRICTLY and literally.\n\n"
            f"USER INSTRUCTIONS / STORY BRIEF:\n{req.idea.strip()}\n\n"
            f"PRODUCTION SPECS:\n"
            f"- Exact number of scenes: {num_scenes}\n"
            f"- Target final reel duration including intro/outro: about {total_dur} seconds (~{avg_dur}s per scene).\n"
            f"- Spoken dialogue budget: about {min_words_per_scene}-{max_words_per_scene} whitespace-separated words per scene, approximately {target_words_per_scene} on average. Keep each spoken line close to this budget so the complete reel fits the target.\n"
            f"- Language: natural spoken {lang_name} ({lang_name} script)\n"
            f"- Available narrator voices for {lang_name}: {json.dumps(voices)}\n"
            f"- Voice gender mapping: {json.dumps(voice_gender_options)}. Match every explicitly male/female character to a voice of that gender.\n"
            f"- Allowed emotions: {json.dumps(EMOTIONS)}\n"
            f"- Allowed SFX cues: {json.dumps(['none'] + sfx_list)}\n"
            f"- Visual style: {req.visual_style}, 2D Indian cartoon animatic\n\n"
            f"LANGUAGE & TONE REQUIREMENT:\n"
            + (
                f"- THIS IS A MYTHOLOGICAL / DEVOTIONAL STORY. You MUST write in pure, majestic, traditional Indian Shuddh Hindi (शुद्ध संस्कृतनिष्ठ हिन्दी) with respectful classical vocabulary (e.g., हे पार्थ, धर्म, अद्भुत, प्रण, संहार, प्रणाम). STRICTLY NO comedy, NO slang, NO Hinglish, NO casual words like भाई, यार, ब्रो, टेंशन.\n\n"
                if mytho
                else f"- Match the requested tone ({preset['voice_tone']}) faithfully.\n\n"
            )
            + f"CRITICAL RULES:\n"
            f"1. NEVER write a joke, roast, or meta-commentary about the user's instructions. Write the ACTUAL story they asked for.\n"
            f"2. Return ONLY a valid JSON array of EXACTLY {num_scenes} objects, with NO markdown fences and NO extra text.\n"
            f"3. Each object MUST have these exact keys:\n"
            f'   - "text": Brief [visual action] followed by spoken {lang_name} dialogue wrapped in double quotes \"...\".\n'
            f'   - "caption": The spoken dialogue ONLY in casual Romanized/Hinglish English letters (no quotes, no action).\n'
            f'   - "duration_sec": Estimate the actual spoken-line duration only; do not add silent filler to reach the target.\n'
            f'   - "character": Short character name speaking in this scene (e.g. "Rahul", "Inspector", "Priya", "Narrator").\n'
            f'   - "character_gender": "male", "female", "nonbinary", or "unknown"; infer from the story brief and character, otherwise use "unknown".\n'
            f'   - "voice": One of {json.dumps(voices)} matching character_gender whenever it is male or female.\n'
            f'   - "emotion": One of {json.dumps(EMOTIONS)}.\n'
            f'   - "intensity": Integer 1, 2, or 3.\n'
            f'   - "sfx_cue": One of {json.dumps(["none"] + sfx_list)} (use "none" on most scenes, only where a moment truly lands).\n'
            f'   - "visual_prompt": Concise English 2D flat-vector Indian cartoon illustration prompt (12-18 words, NO text/letters, NO 3D, NO photorealism).\n'
            f"4. Keep dialogue within the stated word budget. Every scene advances the story in order; do not repeat a previous scene. Characters speak only their own dialogue; never put two characters' lines in the same scene."
        )

        headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 8192, "responseMimeType": "application/json"},
        }

        raw_scenes = None
        partial_scenes = []
        last_error = "No Gemini models responded"
        exhausted_scene_keys = set()
        model_key_pairs = [(api_key, model) for api_key in scene_keys for model in GEMINI_MODELS]

        def request_scene_array(active_prompt: str, api_key: str, model: str):
            request_payload = {
                "contents": [{"parts": [{"text": active_prompt}]}],
                "generationConfig": {"maxOutputTokens": 8192, "responseMimeType": "application/json"},
            }
            request_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(api_key)}"
            response = client.post(request_url, headers={**headers, "x-goog-api-key": api_key}, json=request_payload)
            if response.status_code != 200:
                return None, response
            data = response.json()
            candidates = data.get("candidates") or []
            parts = candidates[0].get("content", {}).get("parts") or [] if candidates else []
            output_text = "".join(str(part.get("text", "")) for part in parts).strip()
            output_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", output_text, flags=re.MULTILINE).strip()
            parsed_output = json.loads(output_text)
            if not isinstance(parsed_output, list):
                return None, response
            valid_scenes = [
                scene for scene in parsed_output
                if isinstance(scene, dict) and str(scene.get("text", "")).strip()
            ]
            return valid_scenes, response

        with httpx.Client(timeout=60.0) as client:
            for api_key, model in model_key_pairs:
                if api_key in exhausted_scene_keys:
                    continue
                try:
                    generated, res = request_scene_array(prompt, api_key, model)
                    if res.status_code in (401, 403, 429):
                        exhausted_scene_keys.add(api_key)
                    if generated is not None:
                        if len(generated) >= num_scenes:
                            raw_scenes = generated[:num_scenes]
                            break
                        if len(generated) > len(partial_scenes):
                            partial_scenes = generated
                        last_error = f"{model}: returned {len(generated)} of {num_scenes} scenes"
                    else:
                        last_error = f"{model}: HTTP {res.status_code} {res.text[:160]}"
                except Exception as e:
                    last_error = f"{model}: {str(e)[:160]}"

            # Some Gemini responses end with a valid short array. Ask for only the
            # missing scenes, carrying the existing outline forward, until the
            # requested count is reached or generation genuinely fails.
            if raw_scenes is None and partial_scenes:
                raw_scenes = partial_scenes[:num_scenes]
                for fill_pass in range(3):
                    missing = num_scenes - len(raw_scenes)
                    if missing <= 0:
                        break
                    existing_outline = [
                        {"character": item.get("character", ""), "character_gender": item.get("character_gender", "unknown"), "text": item.get("text", "")}
                        for item in raw_scenes
                    ]
                    continuation_prompt = (
                        f"Continue this {lang_name} story brief: {req.idea.strip()}\n"
                        f"Tone: {preset['voice_tone']}. Continue after these existing scenes; do not repeat their actions or dialogue:\n"
                        f"{json.dumps(existing_outline, ensure_ascii=False)}\n"
                        f"Generate exactly {missing} NEW consecutive scenes, numbered conceptually from {len(raw_scenes) + 1}. "
                        f"Return only a JSON array of {missing} objects. Each object must have keys: "
                        f"text (brief action plus one character's spoken {lang_name} dialogue in quotes, about {min_words_per_scene}-{max_words_per_scene} words), "
                        f"caption (dialogue only in Romanized letters), duration_sec (spoken duration estimate, around {avg_dur}), "
                        f"character, character_gender (male/female/nonbinary/unknown), voice (one of {json.dumps(voices)} matching gender), "
                        f"emotion (one of {json.dumps(EMOTIONS)}), intensity (1-3), sfx_cue (one of {json.dumps(['none'] + sfx_list)}), "
                        f"visual_prompt (12-18 English words, 2D Indian cartoon, no text). Keep the story sequential; do not reuse a prior scene."
                    )
                    best_addition = []
                    for api_key, model in model_key_pairs:
                        if api_key in exhausted_scene_keys:
                            continue
                        try:
                            generated, res = request_scene_array(continuation_prompt, api_key, model)
                            if res.status_code in (401, 403, 429):
                                exhausted_scene_keys.add(api_key)
                            if generated is not None:
                                if len(generated) >= missing:
                                    raw_scenes.extend(generated[:missing])
                                    break
                                if len(generated) > len(best_addition):
                                    best_addition = generated
                            else:
                                last_error = f"{model}: HTTP {res.status_code} {res.text[:160]}"
                        except Exception as e:
                            last_error = f"{model}: {str(e)[:160]}"
                    else:
                        if best_addition:
                            raw_scenes.extend(best_addition[:missing])
                        else:
                            break

            if not raw_scenes or len(raw_scenes) != num_scenes:
                actual_count = len(raw_scenes or [])
                raise RuntimeError(
                    f"Auto-draft could only create {actual_count} of {num_scenes} scenes after continuation attempts ({last_error})"
                )

            JOBS[job_id]["status"] = "processing"
            JOBS[job_id]["total"] = num_scenes
            scenes = []
            script_lines = []
            # Keep the same native voice assigned to a character across all scenes.
            character_cast = {}
            gender_votes = {}
            for draft_item in raw_scenes:
                if not isinstance(draft_item, dict):
                    continue
                draft_name = str(draft_item.get("character", "")).strip().casefold()
                draft_gender = str(draft_item.get("character_gender", "unknown")).strip().lower()
                if draft_name and draft_gender in ("male", "female"):
                    gender_votes.setdefault(draft_name, []).append(draft_gender)
            def preferred_cast_gender(votes):
                male_count = votes.count("male")
                female_count = votes.count("female")
                if male_count == female_count:
                    return votes[0]
                return "male" if male_count > female_count else "female"

            character_genders = {
                name: preferred_cast_gender(votes)
                for name, votes in gender_votes.items()
            }

            for idx, item in enumerate(raw_scenes):
                JOBS[job_id]["current"] = idx + 1
                if not isinstance(item, dict):
                    continue
                txt = str(item.get("text", "")).strip()
                if not txt:
                    continue
                script_lines.append(txt)

                char_name = str(item.get("character", "")).strip() or f"Char_{idx + 1}"
                char_key = char_name.casefold()
                sc_voice = str(item.get("voice", voices[0])).strip()
                if sc_voice not in voices:
                    sc_voice = voices[0]
                sc_gender = str(item.get("character_gender", "unknown")).strip().lower()
                if sc_gender not in ("male", "female", "nonbinary", "unknown"):
                    sc_gender = "unknown"
                sc_gender = character_genders.get(char_key, sc_gender)
                if char_key in character_cast:
                    cast_entry = character_cast[char_key]
                    # A later scene can clarify a character that the model
                    # initially marked unknown. Upgrade that cast entry and
                    # correct its voice instead of freezing the first guess.
                    if cast_entry["gender"] == "unknown" and sc_gender in ("male", "female"):
                        cast_entry = {
                            "voice": voice_for_gender(req.target_lang, sc_gender, sc_voice),
                            "gender": sc_gender,
                        }
                        character_cast[char_key] = cast_entry
                    sc_voice = cast_entry["voice"]
                    sc_gender = cast_entry["gender"]
                else:
                    if sc_gender in ("male", "female"):
                        sc_voice = voice_for_gender(req.target_lang, sc_gender, sc_voice)
                    character_cast[char_key] = {"voice": sc_voice, "gender": sc_gender}

                sc_emo = str(item.get("emotion", "neutral")).strip().lower()
                if sc_emo not in EMOTIONS:
                    sc_emo, _ = heuristic_emotion(txt)

                try:
                    sc_int = max(1, min(3, int(item.get("intensity", 2))))
                except Exception:
                    sc_int = 2

                spoken_estimate = extract_quoted_dialogues(txt) or clean_for_tts(txt)
                spoken_word_count = len(re.findall(r"\S+", spoken_estimate))
                sc_dur = max(0.8, min(30.0, spoken_word_count / 2.35 + 0.22))

                sc_sfx = str(item.get("sfx_cue", "none")).strip().lower()
                if not use_sfx or sc_sfx not in sfx_list:
                    sc_sfx = "none"

                cap = str(item.get("caption", "")).strip()
                if not cap:
                    cap = extract_quoted_dialogues(txt)

                vprompt = str(item.get("visual_prompt", "")).strip()
                if not vprompt:
                    vprompt = f"Expressive 2D Indian cartoon animatic scene, {preset['visual_direction']}"
                if sc_gender in ("male", "female"):
                    vprompt = f"{vprompt}, {sc_gender} character {char_name}, facial expression and gestures showing {sc_emo}"
                else:
                    vprompt = f"{vprompt}, character expression and gestures showing {sc_emo}"
                if "2D" not in vprompt and "cartoon" not in vprompt.lower():
                    vprompt = f"{vprompt}, {CARTOON_BASE_STYLE}"

                img_filename = f"{draft_id}_scene_{idx}.jpg"
                img_path = os.path.join(OUTPUT_DIR, img_filename)
                image_ok = False
                try:
                    generate_scene_image(client, vprompt, img_path, req.aspect_ratio)
                    image_ok = os.path.exists(img_path) and os.path.getsize(img_path) > 2000
                except Exception as img_err:
                    JOBS[job_id]["image_error"] = f"Scene {idx + 1}: {str(img_err)[:200]}"
                    prev_img = next((os.path.join(OUTPUT_DIR, s["image_file"]) for s in reversed(scenes) if s.get("image_file") and os.path.exists(os.path.join(OUTPUT_DIR, s["image_file"])) and os.path.getsize(os.path.join(OUTPUT_DIR, s["image_file"])) > 2000), "")
                    if prev_img:
                        shutil.copyfile(prev_img, img_path)
                        image_ok = os.path.exists(img_path) and os.path.getsize(img_path) > 2000
                        print(f"[AUTO_DRAFT_IMG] Reused verified prior scene image for scene {idx + 1} after error: {img_err}")

                scenes.append({
                    "id": f"sc_{idx + 1}",
                    "text": txt,
                    "caption": cap,
                    "duration_sec": round(sc_dur, 1),
                    "voice": sc_voice,
                    "character": char_name,
                    "character_gender": sc_gender,
                    "pitch_st": 0.0,
                    "eq_filter": "",
                    "emotion": sc_emo,
                    "intensity": sc_int,
                    "auto_timing": True,
                    "sfx_cue": sc_sfx,
                    "visual_prompt": vprompt,
                    "image_file": img_filename if image_ok else "",
                    "image_url": f"/api/scene-image/{draft_id}/{img_filename}" if image_ok else "",
                })

        DRAFTS[draft_id] = {
            "draft_id": draft_id,
            "aspect_ratio": req.aspect_ratio,
            "planned_duration_sec": total_dur,
            "scenes": scenes,
        }
        JOBS[job_id]["draft_id"] = draft_id
        JOBS[job_id]["scenes"] = scenes
        JOBS[job_id]["script_text"] = "\n".join(script_lines)
        if scenes and not all(s.get("image_url") for s in scenes) and JOBS[job_id].get("image_error"):
            JOBS[job_id]["status"] = "failed"
            JOBS[job_id]["error"] = f"Scenes drafted, but image generation failed: {JOBS[job_id]['image_error']}"
        else:
            JOBS[job_id]["status"] = "completed"
    except Exception as e:
        JOBS[job_id]["status"] = "failed"
        JOBS[job_id]["error"] = str(e)


@app.post("/api/auto-draft-scenes")
def auto_draft_scenes(
    req: AutoDraftScenesRequest,
    background_tasks: BackgroundTasks,
    x_passcode: str = Header(default=""),
):
    if not _authorized(x_passcode):
        raise HTTPException(status_code=401, detail="Invalid team passcode")
    if not req.idea.strip():
        raise HTTPException(status_code=400, detail="Please enter an idea or story brief first")

    _prune_old_jobs()
    job_id = f"ad_{uuid.uuid4().hex[:8]}"
    draft_id = str(uuid.uuid4())[:8]
    JOBS[job_id] = {
        "status": "queued",
        "current": 0,
        "total": max(2, min(15, int(req.num_scenes))) if req.num_scenes is not None else 0,
        "draft_id": draft_id,
        "scenes": [],
    }
    background_tasks.add_task(_run_auto_draft_scenes_job, job_id, draft_id, req)
    return {"job_id": job_id, "draft_id": draft_id}
