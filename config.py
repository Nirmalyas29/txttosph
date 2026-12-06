"""Central configuration, constants and presets for the Indic AudioStory / Reel backend.

Everything environment-driven lives here so the rest of the code never calls os.getenv directly.
"""
import os
import tempfile

# --------------------------------------------------------------------------- #
# Environment
# --------------------------------------------------------------------------- #
BODHAN_API_KEY = os.getenv("BODHAN_API_KEY", "")
BODHAN_TRANSLATE_KEY = os.getenv("BODHAN_TRANSLATE_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
POLLINATIONS_API_KEY = os.getenv("POLLINATIONS_API_KEY", "")

# Empty means "not configured": create-job is then refused with a clear 503 instead of
# silently accepting a guessable default passcode.
TEAM_PASSCODE = os.getenv("TEAM_PASSCODE", "")

# Comma separated list of allowed browser origins. "*" keeps the previous open behaviour.
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()] or ["*"]

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "50"))
# Job submissions allowed per client IP per hour (protects your provider credits).
RATE_LIMIT_PER_HOUR = int(os.getenv("RATE_LIMIT_PER_HOUR", "30"))
JOB_TTL_MINUTES = int(os.getenv("JOB_TTL_MINUTES", "180"))
# Free Render instances have 512 MB RAM, so one heavy job at a time is the safe default.
MAX_CONCURRENT_JOBS = max(1, int(os.getenv("MAX_CONCURRENT_JOBS", "1")))

# Experimental: forward an emotional style hint to the TTS provider (only if it supports it).
BODHAN_STYLE_HINTS = os.getenv("BODHAN_STYLE_HINTS", "0") == "1"

GEMINI_MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_MODELS", "gemini-2.5-flash-lite,gemini-2.5-flash,gemini-3.5-flash-lite"
    ).split(",")
    if m.strip()
]

OUTPUT_DIR = tempfile.mkdtemp(prefix="audiostory_")
SFX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sfx")
SFX_CACHE_DIR = os.path.join(OUTPUT_DIR, "sfx_cache")
os.makedirs(SFX_CACHE_DIR, exist_ok=True)

BOOK_EXTENSIONS = (".json", ".txt", ".pdf", ".epub")
BGM_EXTENSIONS = (".mp3", ".wav", ".ogg", ".m4a")

# --------------------------------------------------------------------------- #
# Languages
# --------------------------------------------------------------------------- #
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
    "mni": "Manipuri (Meitei)",
    "ne": "Nepali",
    "sat": "Santali",
    "sd": "Sindhi",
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
    "brx": ["bodo", "brx"],
    "doi": ["dogri", "doi"],
    "ks": ["kashmiri", "ks"],
    "kok": ["konkani", "kok"],
    "mai": ["maithili", "mai"],
    "mni": ["manipuri", "meitei", "mni"],
    "ne": ["nepali", "ne"],
    "sat": ["santali", "sat"],
    "sd": ["sindhi", "sd"],
}

# Mirrors the frontend voice list. Used to give different speakers in a dialogue script
# different voices. The voice the user picked is always used first.
LANG_VOICES = {
    "hi": ["Amit", "Kavya", "Suhani"],
    "sa": ["Aryaman", "Bharati"],
    "bn": ["Sourav", "Ishita"],
    "as": ["Ankur", "Prastuti"],
    "brx": ["Sansuma", "Gwrbw"],
    "doi": ["Sham", "Preeti"],
    "gu": ["Parth", "Dhara"],
    "kn": ["Adarsh", "Deepika"],
    "ks": ["Ishfaq", "Zoon"],
    "kok": ["Sandeep", "Anjali"],
    "mai": ["Madhukar", "Vaidehi"],
    "ml": ["Kiran", "Lakshmi"],
    "mni": ["Chaoba", "Thoibi"],
    "mr": ["Chinmay", "Anagha"],
    "ne": ["Sagar", "Srijana"],
    "or": ["Akash", "Itishree"],
    "pa": ["Manpreet", "Kaur"],
    "sat": ["Sibu", "Phulmani"],
    "sd": ["Rano", "Moomal"],
    "ta": ["Arun", "Anitha"],
    "te": ["Vamsi", "Sravani"],
    "ur": ["Zaid", "Saba"],
    "en": ["Amit", "Kavya"],
}

# --------------------------------------------------------------------------- #
# Visual styles (the frontend names are the keys)
# --------------------------------------------------------------------------- #
_NO_TEXT_TAIL = (
    "vertical 9:16 composition, strictly no text, no speech bubbles, no letters, "
    "no watermark, not 3D, not photorealistic"
)

# Original locked style, kept for backwards compatibility.
CARTOON_BASE_STYLE = (
    "2D flat vector cartoon animation illustration, bold clean black ink outlines, "
    "vibrant flat cel-shaded colors, expressive cute Indian cartoon characters with "
    "clean stylized faces and rosy cheeks, relatable everyday Indian background, "
    "modern Instagram animated comic reel style, " + _NO_TEXT_TAIL
)

VISUAL_STYLE_PRESETS = {
    "2D Indian Cartoon": CARTOON_BASE_STYLE,
    "Vibrant Comic Strip": (
        "comic book panel illustration, halftone shading, bold ink outlines, saturated pop-art "
        "colors, dynamic camera angles, expressive Indian characters, " + _NO_TEXT_TAIL
    ),
    "Playful Flat Vector": (
        "playful minimalist flat vector illustration, simple geometric shapes, bright color blocks, "
        "soft shadows, friendly Indian characters, clean modern motion-graphics look, " + _NO_TEXT_TAIL
    ),
    "Warm Storybook 2D": (
        "warm hand-painted 2D storybook illustration, soft gouache texture, cozy golden light, "
        "gentle rounded Indian characters, rich detailed background, " + _NO_TEXT_TAIL
    ),
    "Mythological 2D Art": (
        "2D Indian mythological illustration inspired by Madhubani and Pattachitra folk art, "
        "rich jewel tones, golden accents, graceful stylised figures, ornate detail, " + _NO_TEXT_TAIL
    ),
}
DEFAULT_VISUAL_STYLE = "2D Indian Cartoon"

# --------------------------------------------------------------------------- #
# Tones
# --------------------------------------------------------------------------- #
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
        "music": "uplift",
        "whoosh": True,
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
        "music": "lofi",
        "whoosh": False,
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
        "music": "uplift",
        "whoosh": True,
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
        "music": "uplift",
        "whoosh": True,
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
        "music": "devotional",
        "whoosh": False,
    },
}
DEFAULT_TONE = "solo"

# --------------------------------------------------------------------------- #
# Emotion profiles: how each detected emotion shapes delivery of that line.
#   speed      - tempo multiplier (pitch preserved), kept within +-8% to avoid artefacts
#   gain_db    - loudness offset applied after loudness normalisation
#   pause_mult - multiplies the tone's gap after the line
# --------------------------------------------------------------------------- #
EMOTION_PROFILES = {
    "neutral":   {"speed": 1.00, "gain_db": 0.0,  "pause_mult": 1.00, "hint": "natural, clear"},
    "excited":   {"speed": 1.07, "gain_db": 1.5,  "pause_mult": 0.80, "hint": "energetic, fast, enthusiastic"},
    "funny":     {"speed": 1.04, "gain_db": 1.0,  "pause_mult": 0.90, "hint": "playful, comic timing"},
    "surprised": {"speed": 1.05, "gain_db": 1.5,  "pause_mult": 0.90, "hint": "surprised, expressive"},
    "angry":     {"speed": 1.05, "gain_db": 2.0,  "pause_mult": 0.90, "hint": "firm, intense, forceful"},
    "inspiring": {"speed": 1.00, "gain_db": 1.0,  "pause_mult": 1.10, "hint": "confident, uplifting"},
    "calm":      {"speed": 0.95, "gain_db": -1.0, "pause_mult": 1.15, "hint": "calm, soft, relaxed"},
    "sad":       {"speed": 0.93, "gain_db": -1.5, "pause_mult": 1.30, "hint": "soft, slow, sorrowful"},
    "suspense":  {"speed": 0.94, "gain_db": -1.0, "pause_mult": 1.35, "hint": "hushed, tense, dramatic"},
    "devotional": {"speed": 0.92, "gain_db": -1.0, "pause_mult": 1.40, "hint": "serene, reverent"},
}
VALID_EMOTIONS = list(EMOTION_PROFILES.keys())

# Emotion -> default SFX when the model returns "none" for a strongly emotional line.
EMOTION_DEFAULT_SFX = {
    "surprised": "gasp",
    "suspense": "drumroll",
    "funny": "rimshot",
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
    "ding",
    "boing",
    "record_scratch",
    "sad_trombone",
    "drumroll",
    "gasp",
    "sparkle",
]
# "whoosh" is used internally for scene transitions and is not selectable by the model.
INTERNAL_SFX_CUES = ["whoosh"]

MUSIC_PRESETS = ["lofi", "uplift", "calm", "suspense", "devotional"]
