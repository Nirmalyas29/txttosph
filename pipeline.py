"""The job pipeline: script -> narration (emotion-shaped) -> captions -> music/SFX mix -> optional video."""
import gc
import io
import os
import random
import shutil
import threading

import httpx
from pydub import AudioSegment

import sound
import video
from config import (
    BODHAN_API_KEY,
    BODHAN_TRANSLATE_KEY,
    DEFAULT_TONE,
    EMOTION_PROFILES,
    LANG_VOICES,
    MAX_CONCURRENT_JOBS,
    MUSIC_PRESETS,
    OUTPUT_DIR,
    TONE_PRESETS,
)
from providers import (
    analyze_chunk_for_reel,
    build_story_bible,
    generate_pollinations_image,
    pick_scene_prompts,
    synthesize_bodhan_tts,
    translate_chunk,
)
from textproc import build_chunks, extract_text

JOB_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)


class JobCancelled(Exception):
    pass


def describe_error(exc: Exception) -> str:
    """Turn provider failures into messages a person can act on."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        host = exc.request.url.host
        hint = {
            401: "the API key was rejected - check it in the server settings",
            403: "access was denied - check the API key and plan",
            402: "the account is out of credit",
            429: "the rate limit or quota was hit - wait a moment and try again",
        }.get(code, "the service had a problem - try again shortly")
        return f"{host} returned HTTP {code}: {hint}."
    if isinstance(exc, httpx.TimeoutException):
        return "A provider took too long to respond. Please try again."
    return str(exc) or exc.__class__.__name__


def _load_wav(data: bytes) -> AudioSegment:
    try:
        return AudioSegment.from_wav(io.BytesIO(data))
    except Exception:
        return AudioSegment.from_file(io.BytesIO(data))


def process_job(store, job_id: str, book_path: str, bgm_path, opts: dict):
    """Entry point run in a worker thread. Never raises: failures are recorded on the job."""
    acquired = False
    try:
        while not JOB_SLOTS.acquire(timeout=1.0):
            if store.is_cancelled(job_id):
                raise JobCancelled()
        acquired = True
        if store.is_cancelled(job_id):
            raise JobCancelled()
        _run(store, job_id, book_path, bgm_path, opts)
    except JobCancelled:
        store.update(job_id, status="failed", stage="Cancelled", error="Cancelled by user.")
    except Exception as exc:  # noqa: BLE001 - record every failure on the job
        store.update(job_id, status="failed", stage="Failed", error=describe_error(exc))
    finally:
        if acquired:
            JOB_SLOTS.release()
        for p in (book_path, bgm_path):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        gc.collect()


def _check(store, job_id):
    if store.is_cancelled(job_id):
        raise JobCancelled()


def _run(store, job_id: str, book_path: str, bgm_path, o: dict):
    target_lang = o["target_lang"]
    want_video = o["output_format"] == "video"
    warnings = []

    # ---- 1. read the script -------------------------------------------------
    store.update(job_id, status="extracting", stage="Reading your script")
    raw_text, already_in_target = extract_text(book_path, o["book_name"], target_lang)
    chunks = build_chunks(raw_text)
    if not chunks:
        raise ValueError("No readable text was found in the uploaded file.")
    if o["preview"]:
        chunks = chunks[:3]
    total = len(chunks)

    speakers = []
    for c in chunks:
        if c["speaker"] and c["speaker"] not in speakers:
            speakers.append(c["speaker"])
    voices = [o["voice"]] + [v for v in LANG_VOICES.get(target_lang, []) if v != o["voice"]]
    speaker_voice = {s: voices[i % len(voices)] for i, s in enumerate(speakers)}

    store.update(job_id, status="processing", total=total, current=0, stage="Preparing", speakers=speakers)

    headers = {"Authorization": f"Bearer {BODHAN_API_KEY}", "Content-Type": "application/json"}
    translate_headers = {
        "Authorization": f"Bearer {BODHAN_TRANSLATE_KEY or BODHAN_API_KEY}",
        "Content-Type": "application/json",
    }

    requested_tone = (o["reel_tone"] or "").lower().strip()
    if requested_tone != "auto" and requested_tone not in TONE_PRESETS:
        requested_tone = DEFAULT_TONE

    full_narration = AudioSegment.empty()
    image_paths, scene_durations = [], []
    chunk_timings, sfx_events = [], []
    emotions_used = []
    last_good_image = None
    fallback_frames = 0
    job_seed = random.randint(1000, 900000)  # one seed per job keeps the look consistent

    with httpx.Client(timeout=60.0) as client:
        # ---- 2. story bible: resolves "auto" tone, fixes character look -------
        store.update(job_id, stage="Reading the mood of your script")
        sample = " ".join(c["text"] for c in chunks[:8])
        story = build_story_bible(
            client, sample, target_lang, requested_tone, o["visual_style"], want_video, speakers
        )
        tone_key = story["tone"]
        preset = TONE_PRESETS[tone_key]
        use_sfx = o["enable_sfx"] and preset.get("default_sfx_allowed", True)
        store.update(job_id, tone=tone_key)

        intro_ms = 800 if tone_key in ("comedy", "sales") else 2000
        outro_ms = 1500 if tone_key in ("comedy", "sales") else 3000

        # ---- 3. narrate line by line ------------------------------------------
        for idx, ch in enumerate(chunks):
            _check(store, job_id)
            speaker = ch["speaker"]
            line_voice = speaker_voice.get(speaker, o["voice"])
            store.update(job_id, current=idx + 1, stage=f"Line {idx + 1} of {total}: translating and analysing")

            text_to_speak = ch["text"]
            if o["mode"] == "translate" and not already_in_target:
                text_to_speak = translate_chunk(client, text_to_speak, target_lang, translate_headers, tone_key)

            analysis = analyze_chunk_for_reel(
                client=client,
                text_chunk=text_to_speak,
                target_lang=target_lang,
                visual_style=o["visual_style"],
                tone_key=tone_key,
                want_video=want_video,
                enable_sfx=use_sfx,
                speaker=speaker,
                story=story,
            )

            emotion = analysis["emotion"] if o["emotion_mode"] else "neutral"
            if emotion == "neutral" and tone_key == "devotional":
                emotion = "devotional"
            profile = EMOTION_PROFILES[emotion]
            emotions_used.append(emotion)

            store.update(job_id, stage=f"Line {idx + 1} of {total}: narrating ({emotion})")
            wav_bytes = synthesize_bodhan_tts(
                client, text_to_speak, line_voice, target_lang, headers, style_hint=profile["hint"]
            )
            seg = _load_wav(wav_bytes).set_channels(1)
            seg = sound.shape_narration(seg, emotion)
            seg_ms = len(seg)

            base_pause_ms = int(preset["pause_ms"] * profile["pause_mult"])
            num_scenes = 0
            if want_video:
                approx_sec = (seg_ms + base_pause_ms) / 1000.0
                num_scenes = max(1, min(3, int(round(approx_sec / preset["scene_cut_sec"]))))
                if approx_sec >= 4.0 and num_scenes < 2:
                    num_scenes = 2

            chunk_start_ms = intro_ms + len(full_narration)
            chunk_end_ms = chunk_start_ms + seg_ms
            chunk_timings.append(
                {"start_ms": chunk_start_ms, "end_ms": chunk_end_ms, "text": analysis["romanized_text"]}
            )

            cue = analysis["sfx_cue"]
            effective_pause_ms = base_pause_ms
            if use_sfx and cue != "none":
                sfx_events.append((chunk_end_ms + 80, cue))
                effective_pause_ms = max(base_pause_ms, 850)

            full_narration += seg + AudioSegment.silent(duration=effective_pause_ms, frame_rate=seg.frame_rate)
            chunk_sec = (seg_ms + effective_pause_ms) / 1000.0

            # ---- 4. draw the scenes for this line -----------------------------
            if want_video and analysis["scene_prompts"]:
                prompts = pick_scene_prompts(analysis["scene_prompts"], num_scenes)
                per_scene_sec = chunk_sec / len(prompts)
                for s_idx, prompt in enumerate(prompts):
                    _check(store, job_id)
                    store.update(job_id, stage=f"Line {idx + 1} of {total}: drawing scene {s_idx + 1} of {len(prompts)}")
                    img_path = os.path.join(OUTPUT_DIR, f"{job_id}_scene_{idx}_{s_idx}.jpg")
                    try:
                        generate_pollinations_image(client, prompt, img_path, seed=job_seed)
                        last_good_image = img_path
                    except Exception:
                        # One bad frame must not throw away the whole job.
                        fallback_frames += 1
                        if last_good_image and os.path.exists(last_good_image):
                            shutil.copyfile(last_good_image, img_path)
                        elif not video.make_placeholder_frame(img_path, fallback_frames):
                            raise
                    image_paths.append(img_path)
                    scene_durations.append(per_scene_sec)

    if fallback_frames:
        warnings.append(
            f"{fallback_frames} scene(s) reused an earlier frame because image generation failed for them."
        )

    # ---- 5. captions ---------------------------------------------------------
    _check(store, job_id)
    store.update(job_id, stage="Building captions")
    srt_entries = video.build_subtitle_entries(chunk_timings)
    out_srt = os.path.join(OUTPUT_DIR, f"{job_id}.srt")
    out_ass = os.path.join(OUTPUT_DIR, f"{job_id}.ass")
    video.write_srt_and_ass(srt_entries, out_srt, out_ass)
    store.update(job_id, srt_file=out_srt, has_srt=True, sfx_used=[cue for _, cue in sfx_events])

    # ---- 6. music + effects mix ---------------------------------------------
    store.update(job_id, status="mixing", stage="Mixing music and sound effects")
    outro_laugh = sound.get_outro_laugh_sfx() if want_video else None
    if outro_laugh is not None:
        outro_ms = max(outro_ms, len(outro_laugh) + 400)

    total_ms = len(full_narration) + intro_ms + outro_ms

    music_name = None
    if bgm_path and os.path.exists(bgm_path):
        bgm = AudioSegment.from_file(bgm_path).set_channels(1).set_frame_rate(32000) + o["bgm_db"]
        boost_db = 6.0
        music_name = "uploaded"
    else:
        requested_music = (o["bgm_preset"] or "auto").lower()
        music_name = requested_music if requested_music in MUSIC_PRESETS else preset["music"]
        bed = sound.get_music_bed(music_name)
        if bed is None:
            bed = AudioSegment.silent(duration=1000)
            warnings.append("Built-in music could not be generated; the reel has no background music.")
        # Built-in beds are mastered to -22 dBFS; sit them ~8 dB lower under speech by default,
        # and let the BGM slider (default -24 dB) move them up or down from there.
        bgm = bed + (-8 + (o["bgm_db"] + 24))
        boost_db = 7.0
    store.update(job_id, music=music_name)

    bgm_looped = sound.loop_to_length(bgm, total_ms)
    if o["duck_bgm"]:
        bgm_looped = sound.duck_music(bgm_looped, [(t["start_ms"], t["end_ms"]) for t in chunk_timings], boost_db)
    bgm_looped = bgm_looped.fade_in(min(intro_ms, 1500)).fade_out(min(outro_ms, 2500))
    final_audio = bgm_looped.overlay(full_narration, position=intro_ms)

    # Scene-change whooshes for the punchier tones.
    if want_video and o["enable_whoosh"] and preset.get("whoosh") and len(scene_durations) > 1:
        whoosh = sound.get_or_generate_sfx("whoosh", max_ms=900)
        if whoosh is not None:
            t_ms, last_w = intro_ms, -10_000
            for dur in scene_durations[:-1]:
                t_ms += int(dur * 1000)
                if t_ms - last_w >= 2500:
                    pos = max(0, t_ms - 350)
                    final_audio = final_audio.overlay(whoosh - 5, position=min(pos, max(0, len(final_audio) - 200)))
                    last_w = t_ms

    # Script-aware punchline effects at exact timestamps.
    for pos_ms, cue in sfx_events:
        sfx_seg = sound.get_or_generate_sfx(cue)
        if sfx_seg is not None:
            final_audio = final_audio.overlay(sfx_seg - 4, position=min(pos_ms, max(0, len(final_audio) - 200)))

    if outro_laugh is not None:
        final_audio = final_audio.overlay(outro_laugh - 2, position=intro_ms + len(full_narration))

    final_audio = sound.master(final_audio)
    duration_sec = round(len(final_audio) / 1000.0, 1)

    out_mp3 = os.path.join(OUTPUT_DIR, f"{job_id}.mp3")
    final_audio.export(out_mp3, format="mp3", bitrate="192k")

    # Free pydub RAM before FFmpeg starts (critical on a 512 MB instance)
    del full_narration, bgm, bgm_looped, final_audio, outro_laugh
    gc.collect()

    # ---- 7. video ------------------------------------------------------------
    if want_video and image_paths:
        _check(store, job_id)
        store.update(job_id, status="rendering_video", stage="Animating scenes", current=0, total=len(image_paths))
        scene_durations[0] += intro_ms / 1000.0
        scene_durations[-1] += outro_ms / 1000.0
        out_mp4 = os.path.join(OUTPUT_DIR, f"{job_id}.mp4")

        def on_scene(done, count):
            _check(store, job_id)
            store.update(job_id, current=done, total=count, stage=f"Animating scene {done} of {count}")

        video.build_reel_video(
            image_paths=image_paths,
            durations=scene_durations,
            audio_path=out_mp3,
            output_mp4=out_mp4,
            job_id=job_id,
            transitions=preset["transitions"],
            ass_path=out_ass if o["burn_subtitles"] else None,
            progress_cb=on_scene,
        )
        for p in image_paths:
            if os.path.exists(p):
                os.remove(p)
        if os.path.exists(out_ass):
            os.remove(out_ass)
        if os.path.exists(out_mp3):
            os.remove(out_mp3)
        final_file = out_mp4
    else:
        final_file = out_mp3
        if os.path.exists(out_ass):
            os.remove(out_ass)

    store.update(
        job_id,
        file=final_file,
        status="completed",
        stage="Done",
        duration_sec=duration_sec,
        scenes=len(image_paths),
        emotions=emotions_used,
        warnings=warnings,
        output_format="video" if final_file.endswith(".mp4") else "audio",
    )
