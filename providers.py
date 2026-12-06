"""External service connectors: Bodhan (translate + TTS), Gemini (analysis), Pollinations (images).

Endpoints, auth headers and payload shapes for Bodhan and Pollinations are unchanged from v1.
"""
import difflib
import json
import random
import re
import time
import urllib.parse

import httpx

from config import (
    BODHAN_STYLE_HINTS,
    CARTOON_BASE_STYLE,
    DEFAULT_TONE,
    DEFAULT_VISUAL_STYLE,
    EMOTION_DEFAULT_SFX,
    EMOTION_PROFILES,
    GEMINI_API_KEY,
    GEMINI_MODELS,
    LANG_NAMES,
    POLLINATIONS_API_KEY,
    TONE_PRESETS,
    VALID_EMOTIONS,
    VALID_SFX_CUES,
    VISUAL_STYLE_PRESETS,
)


def style_tail(visual_style: str) -> str:
    return VISUAL_STYLE_PRESETS.get(visual_style, VISUAL_STYLE_PRESETS[DEFAULT_VISUAL_STYLE])


# --------------------------------------------------------------------------- #
# Gemini
# --------------------------------------------------------------------------- #
def gemini_generate(client: httpx.Client, prompt: str, json_mode: bool = False, timeout: float = 30.0) -> str:
    """Tries each configured model in turn. Returns "" when nothing worked."""
    if not GEMINI_API_KEY:
        return ""
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    if json_mode:
        payload["generationConfig"] = {"responseMimeType": "application/json"}

    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
            try:
                res = client.post(url, headers=headers, json=payload, timeout=timeout)
                if res.status_code == 200:
                    data = res.json()
                    text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                    if text:
                        return text
                    break
                if res.status_code == 429 and attempt == 0:
                    time.sleep(2.0)
                    continue
                break
            except Exception:
                break
    return ""


def _parse_json(raw: str):
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(raw)
    except Exception:
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except Exception:
                return None
    return None


def translate_with_gemini(client: httpx.Client, text_chunk: str, target_lang: str, tone_key: str) -> str:
    """Translates any source language into natural, spoken target language matching the chosen Reel tone."""
    lang_name = LANG_NAMES.get(target_lang, target_lang)
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS[DEFAULT_TONE])
    prompt = (
        f"Translate the following text accurately into natural, spoken {lang_name} "
        f"with a {preset['voice_tone']}. "
        f"Output ONLY the translated {lang_name} text in {lang_name} script. "
        f"Do NOT include the original source language, Sanskrit text, transliteration, quotes, or explanations.\n\n"
        f"Text: {text_chunk}"
    )
    return gemini_generate(client, prompt)


def build_story_bible(
    client: httpx.Client,
    sample_text: str,
    target_lang: str,
    tone_key: str,
    visual_style: str,
    want_video: bool,
    speakers: list,
) -> dict:
    """
    One call per job. Resolves an "auto" tone from the script itself and, for videos, writes a fixed
    description of the recurring characters so every generated frame draws them the same way.
    """
    result = {"tone": tone_key if tone_key in TONE_PRESETS else DEFAULT_TONE, "characters": "", "setting": ""}
    if not GEMINI_API_KEY:
        return result

    need_tone = tone_key not in TONE_PRESETS
    if not need_tone and not want_video:
        return result

    tone_options = ", ".join(TONE_PRESETS.keys())
    speaker_line = (
        f"The script is a dialogue between these speakers: {', '.join(speakers)}. Describe each one. "
        if speakers
        else "Describe the main recurring character(s) of the story (1-3). "
    )
    prompt = (
        "You are a creative director for short vertical animated reels. Read this script excerpt and return ONLY "
        'a JSON object with keys "tone", "characters", "setting".\n'
        f'1. "tone": one of [{tone_options}] that best fits the script.\n'
        f'2. "characters": {speaker_line}Give each a short fixed English visual description (age, build, hair, '
        "outfit colours, one distinctive accessory) in 40 words total or fewer per character. Indian context.\n"
        '3. "setting": one short English phrase for the main recurring location and colour palette.\n\n'
        f"Art style: {visual_style}.\n\nScript excerpt:\n{sample_text[:1800]}"
    )
    raw = gemini_generate(client, prompt, json_mode=True)
    parsed = _parse_json(raw) if raw else None
    if isinstance(parsed, dict):
        tone = str(parsed.get("tone", "")).strip().lower()
        if need_tone and tone in TONE_PRESETS:
            result["tone"] = tone
        chars = parsed.get("characters", "")
        if isinstance(chars, list):
            chars = " ".join(str(c) for c in chars)
        elif isinstance(chars, dict):
            chars = " ".join(f"{k}: {v}." for k, v in chars.items())
        result["characters"] = str(chars).strip()[:900]
        result["setting"] = str(parsed.get("setting", "")).strip()[:200]
    return result


def analyze_chunk_for_reel(
    client: httpx.Client,
    text_chunk: str,
    target_lang: str,
    visual_style: str,
    tone_key: str,
    want_video: bool,
    enable_sfx: bool,
    speaker: str = None,
    story: dict = None,
    max_scenes: int = 3,
) -> dict:
    """
    One Gemini call per line returning:
      romanized_text - spoken words in Latin letters (captions)
      emotion        - how the line should be delivered (drives pace, loudness and pauses)
      sfx_cue        - a sound effect that suits the line, or "none"
      scene_prompts  - up to `max_scenes` illustration prompts (video only)
    """
    preset = TONE_PRESETS.get(tone_key, TONE_PRESETS[DEFAULT_TONE])
    lang_name = LANG_NAMES.get(target_lang, target_lang)
    tail = f"{preset['visual_direction']}, {style_tail(visual_style)}"
    story = story or {}

    fallback_angles = [
        f"Medium-wide shot, expressive Indian character in a lively everyday scene, {tail}",
        f"Close-up reaction shot, exaggerated facial expression and hand gesture, {tail}",
        f"Dynamic two-shot frame, animated conversation and storytelling pose, {tail}",
    ]
    fallback_scenes = [fallback_angles[i % len(fallback_angles)] for i in range(max_scenes)]
    default_sfx = "pop" if (enable_sfx and tone_key in ("comedy", "sales")) else "none"

    result = {
        "romanized_text": text_chunk,
        "emotion": "neutral",
        "sfx_cue": default_sfx,
        "scene_prompts": fallback_scenes if want_video else [],
    }
    if not GEMINI_API_KEY:
        return result

    sfx_cues = [c for c in VALID_SFX_CUES if c != "none"]
    sfx_instruction = (
        f'Choose the best trending Reel sound effect for this line from {sfx_cues}, or "none". '
        f'"laugh"/"rimshot" for punchlines, "vine_boom"/"shock"/"record_scratch" for sudden twists or savage lines, '
        f'"bruh"/"cricket"/"sad_trombone" for awkward or failed moments, "wow"/"applause"/"sparkle" for impressive or '
        f'motivational moments, "gasp" for surprise, "drumroll" for build-up, "ding"/"pop" for quick tips. '
        f'Use "none" for most ordinary lines: sound effects must be rare and earned.'
        if enable_sfx
        else 'Set "sfx_cue" to "none".'
    )

    character_block = ""
    if story.get("characters"):
        character_block = (
            f" Recurring characters must look EXACTLY like this in every frame: {story['characters']}"
            + (f" Setting and palette: {story['setting']}." if story.get("setting") else "")
        )

    scene_instruction = (
        f'Also create "scene_prompts": an array of exactly {max_scenes} distinct English illustration prompts '
        f'(art style: "{visual_style}") acting out this line as {max_scenes} sequential shots '
        f"(establishing shot, then expressive close-up, then reaction). 20-35 words each, clear expressions, "
        f"simple colourful background, strictly NO photorealism, NO 3D, NO text or letters.{character_block}"
        if want_video
        else 'Set "scene_prompts" to [].'
    )

    who = f' Speaker: "{speaker}".' if speaker else ""
    prompt_text = (
        f"Analyze this spoken {lang_name} Reel narration line and return ONLY a valid JSON object with keys "
        f'"romanized_text", "emotion", "sfx_cue", "scene_prompts".{who}\n'
        f'1. "romanized_text": transliterate the EXACT spoken {lang_name} words into casual English letters '
        f'(Hinglish style, e.g. "पूरा पैकेट तोड़ दो" -> "Pura packet tod do"). Do NOT translate the meaning.\n'
        f'2. "emotion": how a voice actor should deliver this line, exactly one of {VALID_EMOTIONS}. '
        f'Judge from the words, punctuation and the "{preset["label"]}" tone.\n'
        f'3. "sfx_cue": {sfx_instruction}\n'
        f"4. {scene_instruction}\n\n"
        f"Spoken line: {text_chunk}"
    )

    raw = gemini_generate(client, prompt_text, json_mode=True)
    parsed = _parse_json(raw) if raw else None
    if not isinstance(parsed, dict):
        return result

    rom = str(parsed.get("romanized_text", "")).strip()
    if rom:
        result["romanized_text"] = rom

    emotion = str(parsed.get("emotion", "neutral")).strip().lower()
    if emotion in EMOTION_PROFILES:
        result["emotion"] = emotion

    cue = str(parsed.get("sfx_cue", "none")).strip().lower()
    if not enable_sfx:
        result["sfx_cue"] = "none"
    elif cue in VALID_SFX_CUES:
        result["sfx_cue"] = cue
        if cue == "none" and result["emotion"] in EMOTION_DEFAULT_SFX and tone_key in ("comedy", "sales"):
            result["sfx_cue"] = EMOTION_DEFAULT_SFX[result["emotion"]]

    if want_video and isinstance(parsed.get("scene_prompts"), list):
        cleaned = [str(p).strip() for p in parsed["scene_prompts"] if str(p).strip()]
        if cleaned:
            while len(cleaned) < max_scenes:
                cleaned.append(fallback_scenes[len(cleaned)])
            result["scene_prompts"] = [f"{p}, {style_tail(visual_style)}" for p in cleaned[:max_scenes]]
    return result


def pick_scene_prompts(prompts: list, wanted: int) -> list:
    """Choose `wanted` of the generated shots, spread across the sequence."""
    if not prompts or wanted <= 0:
        return []
    n = len(prompts)
    wanted = min(wanted, n)
    if wanted == n:
        return list(prompts)
    if wanted == 1:
        return [prompts[n // 2]]
    idx = [round(i * (n - 1) / (wanted - 1)) for i in range(wanted)]
    return [prompts[i] for i in idx]


# --------------------------------------------------------------------------- #
# Bodhan
# --------------------------------------------------------------------------- #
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
        translated = t_data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
    except Exception:
        translated = ""

    similarity = difflib.SequenceMatcher(None, chunk.strip(), translated.strip()).ratio() if translated else 1.0
    if not translated or similarity > 0.72:
        gemini_translated = translate_with_gemini(client, chunk, target_lang, tone_key)
        if gemini_translated:
            return gemini_translated

    return translated or chunk


def synthesize_bodhan_tts(
    client: httpx.Client,
    text_to_speak: str,
    voice: str,
    target_lang: str,
    headers: dict,
    style_hint: str = "",
) -> bytes:
    """Calls Bodhan Indic-Speak with {"lang": target_lang} instructions and automatic retry."""
    instructions = {"lang": target_lang}
    if BODHAN_STYLE_HINTS and style_hint:
        instructions["style"] = style_hint  # experimental, off by default
    payload = {
        "model": "indic-speak",
        "input": text_to_speak,
        "voice": voice,
        "instructions": json.dumps(instructions),
    }
    last_err = None
    for attempt in range(3):
        try:
            tts_res = client.post("https://api.bodhan.ai/v1/audio/speech", headers=headers, json=payload)
            tts_res.raise_for_status()
            return tts_res.content
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


# --------------------------------------------------------------------------- #
# Pollinations
# --------------------------------------------------------------------------- #
def _looks_like_image(data: bytes) -> bool:
    return (
        data[:3] == b"\xff\xd8\xff"  # JPEG
        or data[:8] == b"\x89PNG\r\n\x1a\n"
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def generate_pollinations_image(client: httpx.Client, prompt: str, output_path: str, seed: int = None):
    """Generates a 720x1280 frame via Pollinations.ai with retry. Raises if every attempt fails."""
    encoded = urllib.parse.quote(prompt)
    headers = {"Authorization": f"Bearer {POLLINATIONS_API_KEY}"} if POLLINATIONS_API_KEY else {}
    base_seed = seed if seed is not None else random.randint(1000, 999999)

    last_err = None
    for attempt in range(3):
        url = (
            f"https://gen.pollinations.ai/image/{encoded}"
            f"?model=flux&width=720&height=1280&nologo=true&enhance=true&seed={base_seed + attempt}"
        )
        try:
            res = client.get(url, headers=headers, timeout=90.0)
            res.raise_for_status()
            if len(res.content) > 2000 and _looks_like_image(res.content):
                with open(output_path, "wb") as f:
                    f.write(res.content)
                return
            last_err = RuntimeError("Pollinations returned an invalid image")
        except Exception as e:
            last_err = e
        time.sleep(1.5 * (attempt + 1))

    raise last_err or RuntimeError("Pollinations returned an empty image")
