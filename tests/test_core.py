import json

import pytest

import sound
import textproc
import video
from config import MUSIC_PRESETS, VALID_SFX_CUES


def test_chunk_text_never_drops_text():
    long_sentence = " ".join(f"word{i}" for i in range(120))  # ~800 chars, no punctuation
    chunks = textproc.chunk_text(long_sentence, max_chars=220)
    assert all(len(c) <= 220 for c in chunks)
    assert " ".join(chunks).split() == long_sentence.split()  # v1 silently lost everything past 220 chars


def test_chunk_text_splits_on_danda_and_break_marker():
    chunks = textproc.chunk_text("पहला वाक्य। दूसरा वाक्य।\n||BREAK||\nतीसरा वाक्य।", max_chars=20)
    assert len(chunks) >= 3


def test_extract_verse_json_prefers_target_language(tmp_path):
    p = tmp_path / "v.json"
    p.write_text(json.dumps({"verses": [{"sanskrit": "अ", "hindi": "हिन्दी एक"}, {"sanskrit": "ब", "hindi": "हिन्दी दो"}]}), encoding="utf-8")
    text, already = textproc.extract_text(str(p), "v.json", "hi")
    assert already is True and "हिन्दी एक" in text and "अ" not in text


def test_new_languages_have_json_keys(tmp_path):
    p = tmp_path / "v.json"
    p.write_text(json.dumps({"verses": [{"nepali": "नमस्ते"}]}), encoding="utf-8")
    text, already = textproc.extract_text(str(p), "v.json", "ne")
    assert already is True and "नमस्ते" in text


def test_dialogue_detection_and_voice_labels():
    script = "Raju: Arre bhai kya hua?\nMonu: Kuch nahi yaar.\nRaju: Phir ro kyun raha hai?\nMonu: Pyaaz kat raha tha."
    d = textproc.detect_dialogue(script)
    assert d and {s for s, _ in d} == {"Raju", "Monu"}
    chunks = textproc.build_chunks(script)
    assert chunks[0]["speaker"] == "Raju" and "Raju:" not in chunks[0]["text"]


def test_plain_prose_is_not_dialogue():
    assert textproc.detect_dialogue("Ek tha raja.\nEk thi rani.\nDono khush the.\nPhir kahani khatam.") is None
    assert all(c["speaker"] is None for c in textproc.build_chunks("Ek tha raja. Ek thi rani."))


def test_subtitles_cover_chunk_and_karaoke_tags(tmp_path):
    entries = video.build_subtitle_entries([{"start_ms": 1000, "end_ms": 4000, "text": "Pura packet tod do bhai aaj hi"}])
    assert entries[0]["start_ms"] == 1000 and entries[-1]["end_ms"] == 4000
    assert all(e["end_ms"] > e["start_ms"] for e in entries)
    srt, ass = tmp_path / "a.srt", tmp_path / "a.ass"
    video.write_srt_and_ass(entries, str(srt), str(ass))
    assert "00:00:01,000 -->" in srt.read_text()
    assert "\\kf" in ass.read_text()


def test_karaoke_durations_sum_to_caption_length():
    tagged = video._karaoke_text("ek do teen", 3000)
    import re
    assert sum(int(x) for x in re.findall(r"\\kf(\d+)", tagged)) == 300


@pytest.mark.parametrize("cue", [c for c in VALID_SFX_CUES if c != "none"] + ["whoosh"])
def test_every_sfx_cue_synthesizes(cue):
    seg = sound.get_or_generate_sfx(cue)
    assert seg is not None and 100 < len(seg) <= 2600


@pytest.mark.parametrize("preset", MUSIC_PRESETS)
def test_music_beds_loop_exactly(preset):
    bed = sound.get_music_bed(preset)
    assert bed is not None and len(bed) >= 8000
    assert len(sound.loop_to_length(bed, 45_000)) == 45_000


def test_ducking_preserves_length_and_lifts_gaps():
    music = sound.loop_to_length(sound.get_music_bed("calm"), 20_000)
    ducked = sound.duck_music(music, [(2000, 6000), (14000, 17000)], boost_db=6.0)
    assert len(ducked) == len(music)
    assert ducked[9000:11000].dBFS > ducked[3000:5000].dBFS  # gap is louder than speech region


def test_emotion_changes_pace_and_level():
    from pydub import AudioSegment
    from pydub.generators import Sine
    voice = AudioSegment.silent(300, frame_rate=24000) + Sine(180).to_audio_segment(2500).set_frame_rate(24000) + AudioSegment.silent(300, frame_rate=24000)
    fast = sound.shape_narration(voice, "excited")
    slow = sound.shape_narration(voice, "sad")
    assert len(fast) < len(slow)
    assert fast.dBFS > slow.dBFS
