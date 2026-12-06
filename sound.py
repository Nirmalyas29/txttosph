"""Audio engine: royalty-free synthesized SFX and music beds, emotion-aware narration shaping,
music ducking and mastering.

Every built-in sound is generated from maths with FFmpeg, so there is nothing to license.
Drop your own files into sfx/ (named after the cue, e.g. sfx/laugh.mp3) to override any of them.
"""
import math
import os
import subprocess
import tempfile
import uuid

from pydub import AudioSegment, effects
from pydub.silence import detect_leading_silence

from config import (
    EMOTION_PROFILES,
    MUSIC_PRESETS,
    OUTPUT_DIR,
    SFX_CACHE_DIR,
    SFX_DIR,
)

SR = 24000
_AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".m4a")


# --------------------------------------------------------------------------- #
# FFmpeg synthesis helpers
# --------------------------------------------------------------------------- #
def _run_lavfi(lavfi: str, out_path: str, af: str = None) -> bool:
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", lavfi]
    if af:
        cmd += ["-af", af]
    cmd += ["-ar", str(SR), "-ac", "1", out_path]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        return os.path.exists(out_path) and os.path.getsize(out_path) > 100
    except Exception:
        return False


def _note_window(freq: float, start: float, end: float, amp: float = 0.5, decay: float = 4.0, harmonics=(1, 0.4, 0.2)):
    """A decaying note active between start and end seconds."""
    tone = "+".join(f"{a}*sin(2*PI*{freq * (i + 1):.3f}*t)" for i, a in enumerate(harmonics))
    return f"between(t,{start},{end})*{amp}*({tone})*exp(-{decay}*(t-{start}))*min(1,(t-{start})/0.01)"


def _build_sfx_specs() -> dict:
    """cue -> (lavfi source, optional audio filter)"""
    sad = "+".join(
        [
            _note_window(233.1, 0.0, 0.45, 0.45, 2.0, (1, 0.6, 0.4)),
            _note_window(220.0, 0.5, 0.95, 0.45, 2.0, (1, 0.6, 0.4)),
            _note_window(207.7, 1.0, 1.45, 0.45, 2.0, (1, 0.6, 0.4)),
            # last note slides down with vibrato
            "between(t,1.5,2.6)*0.5*(sin(2*PI*(196-12*(t-1.5)+3*sin(2*PI*6*t))*t)"
            "+0.5*sin(4*PI*(196-12*(t-1.5))*t))*exp(-1.2*(t-1.5))",
        ]
    )
    sparkle = "+".join(
        _note_window(f, 0.07 * i, 0.07 * i + 0.5, 0.28, 7.0, (1, 0.3))
        for i, f in enumerate([1568.0, 1975.5, 2349.3, 3136.0, 2637.0])
    )
    return {
        "vine_boom": (
            "aevalsrc='0.9*sin(2*PI*(95*exp(-3.2*t)+32)*t)*exp(-3.5*t)"
            "+0.25*sin(2*PI*45*t)*exp(-4*t)':s=24000:d=1.0",
            None,
        ),
        "shock": (
            "aevalsrc='0.45*(sin(2*PI*220*t)+sin(2*PI*311*t)+sin(2*PI*466*t)+sin(2*PI*622*t))"
            "*exp(-2.8*t)':s=24000:d=1.1",
            None,
        ),
        "laugh": (
            "aevalsrc='0.55*sin(2*PI*(420-80*t+65*sin(2*PI*7.5*t))*t)"
            "*abs(sin(2*PI*3.8*t))*exp(-1.1*t)':s=24000:d=1.25",
            None,
        ),
        "bruh": (
            "aevalsrc='0.75*sin(2*PI*(190-95*t)*t)*exp(-2.0*t)"
            "+0.2*sin(2*PI*(380-190*t)*t)*exp(-2.6*t)':s=24000:d=0.85",
            None,
        ),
        "cricket": (
            "aevalsrc='0.35*sin(2*PI*4200*t)*gt(sin(2*PI*18*t),0)"
            "*gt(sin(2*PI*2.2*t),0.2)*exp(-0.6*t)':s=24000:d=1.3",
            None,
        ),
        "rimshot": (
            "aevalsrc='0.7*sin(2*PI*160*exp(-12*t)*t)*exp(-14*t)*lt(t,0.18)"
            "+0.7*sin(2*PI*120*exp(-10*(t-0.22))*(t-0.22))*exp(-12*(t-0.22))*between(t,0.22,0.42)"
            "+0.35*(random(0)*2-1)*exp(-5*(t-0.46))*gt(t,0.46)':s=24000:d=1.0",
            None,
        ),
        "applause": (
            "aevalsrc='0.35*(random(0)*2-1)*(0.5+0.5*sin(2*PI*11*t))*exp(-1.2*t)':s=24000:d=1.3",
            None,
        ),
        "wow": (
            "aevalsrc='0.5*(sin(2*PI*(330+220*sin(2*PI*0.7*t))*t)"
            "+0.5*sin(2*PI*(660+440*sin(2*PI*0.7*t))*t))*exp(-1.8*t)':s=24000:d=0.95",
            None,
        ),
        "pop": ("aevalsrc='0.8*sin(2*PI*(320+900*t)*t)*exp(-18*t)':s=24000:d=0.22", None),
        "ding": (
            "aevalsrc='0.6*(sin(2*PI*1320*t)+0.4*sin(2*PI*2640*t))*exp(-6*t)':s=24000:d=0.9",
            None,
        ),
        "boing": (
            "aevalsrc='0.6*sin(2*PI*(260+180*sin(2*PI*9*t)*exp(-3*t))*t)*exp(-3.2*t)':s=24000:d=0.9",
            None,
        ),
        "record_scratch": (
            "aevalsrc='0.5*(random(0)*2-1)*sin(2*PI*(900-700*t)*t)*exp(-3*t)*lt(t,0.55)"
            "+0.2*(random(0)*2-1)*exp(-6*t)':s=24000:d=0.6",
            "highpass=f=250",
        ),
        "sad_trombone": (f"aevalsrc='{sad}':s=24000:d=2.6", "lowpass=f=2800"),
        "drumroll": (
            "aevalsrc='0.5*(random(0)*2-1)*(0.55+0.45*sin(2*PI*28*t))*min(1,t/1.0)':s=24000:d=1.4",
            "lowpass=f=1800",
        ),
        "gasp": (
            "aevalsrc='0.5*(random(0)*2-1)*pow(sin(PI*min(t,0.5)/0.5),2)':s=24000:d=0.5",
            "highpass=f=900,lowpass=f=4800",
        ),
        "sparkle": (f"aevalsrc='{sparkle}':s=24000:d=1.2", None),
        "whoosh": (
            "aevalsrc='0.5*(random(0)*2-1)*pow(sin(PI*t/0.65),2)"
            "+0.15*sin(2*PI*(250+1700*t)*t)*pow(sin(PI*t/0.65),2)':s=24000:d=0.65",
            "highpass=f=250,lowpass=f=6500",
        ),
    }


_SFX_SPECS = None


def _level_to(seg: AudioSegment, target_dbfs: float, peak_ceiling_db: float = -1.0) -> AudioSegment:
    """Bring a clip to a target loudness without ever pushing its peak past the ceiling."""
    if len(seg) == 0 or not math.isfinite(seg.dBFS):
        return seg
    gain = target_dbfs - seg.dBFS
    if math.isfinite(seg.max_dBFS):
        gain = min(gain, peak_ceiling_db - seg.max_dBFS)
    return seg.apply_gain(gain)


def _finish_sfx(seg: AudioSegment, max_ms: int) -> AudioSegment:
    seg = seg[:max_ms]
    seg = _level_to(seg, -16.0)  # consistent loudness across cues, built-in or custom
    return seg.fade_out(min(80, max(10, len(seg) // 6)))


def get_or_generate_sfx(cue: str, max_ms: int = 2200):
    """
    1. A custom file in sfx/ named after the cue wins (sfx/laugh.mp3, sfx/vine_boom.wav, ...).
    2. Otherwise a punchy built-in sound is synthesized with FFmpeg and cached.
    """
    global _SFX_SPECS
    cue = (cue or "none").lower().strip()
    if cue == "none":
        return None

    if os.path.isdir(SFX_DIR):
        for ext in _AUDIO_EXTS:
            custom_path = os.path.join(SFX_DIR, f"{cue}{ext}")
            if os.path.exists(custom_path):
                try:
                    return _finish_sfx(AudioSegment.from_file(custom_path), max_ms)
                except Exception:
                    break

    cached = os.path.join(SFX_CACHE_DIR, f"{cue}.wav")
    if os.path.exists(cached):
        return _finish_sfx(AudioSegment.from_wav(cached), max_ms)

    if _SFX_SPECS is None:
        _SFX_SPECS = _build_sfx_specs()
    lavfi, af = _SFX_SPECS.get(cue, _SFX_SPECS["pop"])
    if _run_lavfi(lavfi, cached, af):
        return _finish_sfx(AudioSegment.from_wav(cached), max_ms)
    return None


def get_outro_laugh_sfx():
    """Signature outro laugh at the end of video reels: sfx/outro_laugh.* then sfx/laugh.* then built-in."""
    if os.path.isdir(SFX_DIR):
        for base in ("outro_laugh", "laugh"):
            for ext in _AUDIO_EXTS:
                p = os.path.join(SFX_DIR, f"{base}{ext}")
                if os.path.exists(p):
                    try:
                        return AudioSegment.from_file(p)[:5000]
                    except Exception:
                        continue
    return get_or_generate_sfx("laugh", max_ms=5000)


def list_custom_sfx() -> list:
    if not os.path.isdir(SFX_DIR):
        return []
    return sorted(os.path.splitext(f)[0] for f in os.listdir(SFX_DIR) if f.lower().endswith(_AUDIO_EXTS))


# --------------------------------------------------------------------------- #
# Royalty-free synthesized music beds
# --------------------------------------------------------------------------- #
def _pad(chords, bar, loop, amp):
    parts = []
    for i, notes in enumerate(chords):
        tone = "+".join(f"{amp}*sin(2*PI*{f:.3f}*t)" for f in notes)
        env = f"min(1,mod(t,{bar})/0.12)*min(1,({bar}-mod(t,{bar}))/0.18)"
        parts.append(f"between(mod(t,{loop}),{i * bar:.4f},{(i + 1) * bar:.4f})*{env}*({tone})")
    return "+".join(parts)


def _kick(period, amp):
    return f"{amp}*sin(2*PI*(55*mod(t,{period:.4f})+3*(1-exp(-30*mod(t,{period:.4f})))))*exp(-8*mod(t,{period:.4f}))"


def _hat(period, amp, offset=0.0):
    return f"{amp}*(random(0)*2-1)*exp(-70*mod(t+{offset:.4f},{period:.4f}))"


def _music_spec(preset: str):
    """Returns (lavfi, audio filter, loop seconds)."""
    if preset == "lofi":
        bar = 3.0
        chords = [
            [110.0, 220.0, 261.63, 329.63, 392.0],  # Am7
            [87.31, 174.61, 220.0, 261.63, 329.63],  # Fmaj7
            [130.81, 261.63, 329.63, 392.0, 493.88],  # Cmaj7
            [98.0, 196.0, 246.94, 293.66, 329.63],  # G6
        ]
        loop = bar * 4
        expr = "+".join([_pad(chords, bar, loop, 0.075), _kick(1.5, 0.45), _hat(0.375, 0.07, 0.1875)])
        return expr, "lowpass=f=3200,aecho=0.8:0.55:280:0.22,alimiter=limit=0.9", loop
    if preset == "uplift":
        beat = 60 / 112
        bar = beat * 4
        chords = [
            [130.81, 261.63, 329.63, 392.0],  # C
            [98.0, 196.0, 246.94, 293.66],  # G
            [110.0, 220.0, 261.63, 329.63],  # Am
            [87.31, 174.61, 220.0, 261.63],  # F
        ]
        loop = bar * 4
        expr = "+".join(
            [_pad(chords, bar, loop, 0.08), _kick(beat, 0.5), _hat(beat / 2, 0.09, beat / 4)]
        )
        return expr, "highpass=f=40,aecho=0.8:0.5:180:0.15,alimiter=limit=0.9", loop
    if preset == "calm":
        bar = 4.0
        chords = [
            [130.81, 261.63, 329.63, 392.0],
            [110.0, 220.0, 261.63, 329.63],
            [87.31, 174.61, 220.0, 261.63],
            [98.0, 196.0, 246.94, 293.66],
        ]
        loop = bar * 4
        return _pad(chords, bar, loop, 0.1), "lowpass=f=2600,aecho=0.8:0.6:400:0.3,alimiter=limit=0.9", loop
    if preset == "suspense":
        bar = 4.0
        chords = [
            [73.42, 146.83, 174.61, 220.0],  # Dm
            [73.42, 146.83, 174.61, 220.0],
            [58.27, 116.54, 146.83, 174.61],  # Bb
            [55.0, 110.0, 138.59, 164.81],  # A
        ]
        loop = bar * 4
        beat_pair = (
            "0.5*sin(2*PI*(48*mod(t,1.2)+2*(1-exp(-25*mod(t,1.2))))*1)*exp(-10*mod(t,1.2))"
            "+0.35*sin(2*PI*(46*mod(t+0.3,1.2)+2*(1-exp(-25*mod(t+0.3,1.2))))*1)*exp(-10*mod(t+0.3,1.2))"
        )
        trem = "(0.75+0.25*sin(2*PI*0.25*t))"
        return f"{trem}*({_pad(chords, bar, loop, 0.11)})+{beat_pair}", "lowpass=f=1800,alimiter=limit=0.9", loop
    # devotional: tanpura-like drone
    sa = 138.59
    strings = [sa * 1.5, sa * 2.0, sa * 2.0, sa]  # Pa, Sa', Sa', Sa
    period = 3.6
    loop = period * 4
    parts = []
    for k, f in enumerate(strings):
        off = k * 0.9
        tau = f"mod(t-{off},{period})"
        harm = "+".join(f"{1.0 / n:.3f}*sin(2*PI*{f * n * (1 + 0.0007 * n):.3f}*t)" for n in range(1, 7))
        parts.append(f"0.16*({harm})*exp(-1.0*{tau})*min(1,{tau}/0.012)")
    drone = f"0.05*(sin(2*PI*{sa:.2f}*t)+0.5*sin(2*PI*{sa * 1.5:.2f}*t))"
    return "+".join(parts + [drone]), "lowpass=f=4200,aecho=0.8:0.6:350:0.3,alimiter=limit=0.9", loop


def get_music_bed(preset: str):
    """Loopable royalty-free music bed, generated once per process and cached."""
    preset = (preset or "").lower().strip()
    if preset not in MUSIC_PRESETS:
        return None
    expr, af, loop = _music_spec(preset)
    cached = os.path.join(SFX_CACHE_DIR, f"bed_{preset}.wav")
    if not os.path.exists(cached):
        if not _run_lavfi(f"aevalsrc='{expr}':s=24000:d={loop}", cached, af):
            return None
    try:
        bed = AudioSegment.from_wav(cached)
    except Exception:
        return None
    # The echo effect leaves a tail past the loop point: fold it back onto the start so the
    # loop seam is silent-gap free, then match loudness across presets.
    loop_ms = int(round(loop * 1000))
    if len(bed) > loop_ms:
        bed = bed[:loop_ms].overlay(bed[loop_ms:], position=0)
    return _level_to(bed, -22.0)


# --------------------------------------------------------------------------- #
# Narration shaping
# --------------------------------------------------------------------------- #
def trim_silence(seg: AudioSegment, threshold_db: float = -45.0, keep_ms: int = 60) -> AudioSegment:
    """Remove dead air from the start/end of a TTS clip, leaving a small natural margin."""
    if len(seg) < 300:
        return seg
    head = detect_leading_silence(seg, silence_threshold=threshold_db, chunk_size=5)
    tail = detect_leading_silence(seg.reverse(), silence_threshold=threshold_db, chunk_size=5)
    start = max(0, head - keep_ms)
    end = len(seg) - max(0, tail - keep_ms)
    if end - start < 200:
        return seg
    return seg[start:end]


def normalize_level(seg: AudioSegment, target_dbfs: float = -18.0) -> AudioSegment:
    if len(seg) == 0 or not math.isfinite(seg.dBFS):
        return seg
    return seg.apply_gain(target_dbfs - seg.dBFS)


def change_tempo(seg: AudioSegment, speed: float) -> AudioSegment:
    """Time-stretch without changing pitch (FFmpeg atempo). Falls back to the original on any error."""
    speed = max(0.9, min(1.1, speed))
    if abs(speed - 1.0) < 0.01 or len(seg) < 200:
        return seg
    token = uuid.uuid4().hex[:8]
    src = os.path.join(OUTPUT_DIR, f"tempo_{token}_in.wav")
    dst = os.path.join(OUTPUT_DIR, f"tempo_{token}_out.wav")
    try:
        seg.export(src, format="wav")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", src, "-filter:a", f"atempo={speed:.3f}", dst],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        return AudioSegment.from_wav(dst)
    except Exception:
        return seg
    finally:
        for p in (src, dst):
            if os.path.exists(p):
                os.remove(p)


def shape_narration(seg: AudioSegment, emotion: str) -> AudioSegment:
    """
    Make every line sit at the same loudness, then colour it by emotion:
    excited lines are quicker and louder, sad or suspenseful ones slower and softer.
    """
    prof = EMOTION_PROFILES.get(emotion, EMOTION_PROFILES["neutral"])
    seg = trim_silence(seg)
    seg = normalize_level(seg)
    seg = change_tempo(seg, prof["speed"])
    seg = seg.apply_gain(prof["gain_db"])
    return seg.fade_in(8).fade_out(25)


# --------------------------------------------------------------------------- #
# Mixing
# --------------------------------------------------------------------------- #
def loop_to_length(bed: AudioSegment, total_ms: int) -> AudioSegment:
    if len(bed) == 0:
        return AudioSegment.silent(duration=total_ms)
    return (bed * ((total_ms // len(bed)) + 1))[:total_ms]


def duck_music(music: AudioSegment, speech_spans: list, boost_db: float = 6.0, xfade_ms: int = 120) -> AudioSegment:
    """
    Keep the music at its base level while someone is speaking and lift it by `boost_db`
    in the gaps, intro and outro. Total length is preserved exactly.
    """
    if not speech_spans:
        return music
    total = len(music)
    spans = sorted((max(0, int(s)), min(total, int(e))) for s, e in speech_spans if e > s)
    merged = []
    for s, e in spans:
        if merged and s - merged[-1][1] < 350:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    pieces = []  # (start, end, boosted)
    cursor = 0
    for s, e in merged:
        if s > cursor:
            pieces.append((cursor, s, True))
        pieces.append((s, e, False))
        cursor = e
    if cursor < total:
        pieces.append((cursor, total, True))
    pieces = [p for p in pieces if p[1] > p[0]]
    if len(pieces) < 2:
        return music

    shortest = min(e - s for s, e, _ in pieces)
    cf = min(xfade_ms, shortest // 2 - 1)
    if cf < 10:
        return music

    out = None
    for i, (s, e, boosted) in enumerate(pieces):
        end = e + cf if i < len(pieces) - 1 else e
        piece = music[s:end]
        if boosted:
            piece = piece + boost_db
        out = piece if out is None else out.append(piece, crossfade=cf)
    if len(out) < total:
        out += AudioSegment.silent(duration=total - len(out))
    return out[:total]


def master(audio: AudioSegment) -> AudioSegment:
    return effects.normalize(audio, headroom=1.5)
