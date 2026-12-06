"""Video + caption rendering: eased Ken Burns motion, batched xfade transitions, karaoke captions."""
import os
import re
import shutil
import subprocess

from config import OUTPUT_DIR

FPS = 24
OUT_W, OUT_H = 720, 1280
# Source frame size for the zoom/pan. Larger = smoother motion but more RAM/CPU.
# Lower KB_SRC_WIDTH (e.g. 864) if a small instance struggles.
SRC_W = int(os.getenv("KB_SRC_WIDTH", "1080"))
SRC_H = int(round(SRC_W * 16 / 9 / 2)) * 2


# --------------------------------------------------------------------------- #
# Captions
# --------------------------------------------------------------------------- #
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
        text = re.sub(r"\s+", " ", item["text"]).strip()
        start_ms = item["start_ms"]
        end_ms = item["end_ms"]
        dur_ms = max(end_ms - start_ms, 300)

        words = text.split(" ")
        if not words or not text:
            continue

        groups = []
        for i in range(0, len(words), max_words_per_caption):
            groups.append(" ".join(words[i : i + max_words_per_caption]))

        total_chars = sum(max(len(g), 1) for g in groups)
        cursor = start_ms
        for idx, grp in enumerate(groups):
            if idx == len(groups) - 1:
                seg_end = end_ms
            else:
                share = int(dur_ms * (max(len(grp), 1) / total_chars))
                seg_end = min(end_ms, cursor + max(share, 250))
            entries.append({"start_ms": cursor, "end_ms": max(seg_end, cursor + 200), "text": grp})
            cursor = seg_end
    return entries


def _karaoke_text(text: str, dur_ms: int) -> str:
    """ASS karaoke tags: each word lights up in proportion to its length while it is spoken."""
    words = [w for w in text.split(" ") if w]
    if not words:
        return ""
    total_cs = max(int(dur_ms / 10), len(words))
    weights = [max(len(w), 1) for w in words]
    wsum = sum(weights)
    out = []
    used = 0
    for i, (w, wt) in enumerate(zip(words, weights)):
        cs = total_cs - used if i == len(words) - 1 else max(int(total_cs * wt / wsum), 1)
        used += cs
        safe = w.replace("{", "(").replace("}", ")").replace("\\", "")
        out.append(f"{{\\kf{cs}}}{safe}")
    return " ".join(out)


def write_srt_and_ass(entries: list, srt_path: str, ass_path: str):
    """Writes a downloadable .srt and a styled 720x1280 Reel .ass with word-by-word highlighting."""
    with open(srt_path, "w", encoding="utf-8") as f:
        for i, e in enumerate(entries, start=1):
            f.write(f"{i}\n")
            f.write(f"{format_srt_time(e['start_ms'])} --> {format_srt_time(e['end_ms'])}\n")
            f.write(f"{e['text']}\n\n")

    ass_header = """[Script Info]
ScriptType: v4.00+
PlayResX: 720
PlayResY: 1280
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: ReelCap,DejaVu Sans,52,&H0000FFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,5,2,2,45,45,210,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(ass_header)
        for e in entries:
            dur = e["end_ms"] - e["start_ms"]
            text = _karaoke_text(e["text"], dur)
            f.write(
                f"Dialogue: 0,{format_ass_time(e['start_ms'])},{format_ass_time(e['end_ms'])},"
                f"ReelCap,,0,0,0,,{{\\fad(60,40)}}{text}\n"
            )


# --------------------------------------------------------------------------- #
# Frames and motion
# --------------------------------------------------------------------------- #
def make_placeholder_frame(output_path: str, variant: int = 0) -> bool:
    """A soft gradient frame used only when image generation fails for a scene and nothing earlier exists."""
    palettes = [(70, 40, 120), (30, 90, 130), (120, 50, 70), (40, 110, 90)]
    r, g, b = palettes[variant % len(palettes)]
    geq = f"geq=r='{r}+70*Y/H':g='{g}+60*Y/H':b='{b}+80*Y/H'"
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                "-i", f"color=c=black:s={OUT_W}x{OUT_H}:d=1",
                "-vf", geq, "-frames:v", "1", "-q:v", "3", output_path,
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
        )
        return os.path.exists(output_path)
    except Exception:
        return False


def _motion_expr(motion: int, frames: int) -> str:
    """zoompan expression for one of six eased camera moves."""
    e = f"(0.5-0.5*cos(PI*on/{frames}))"  # ease in-out, 0 -> 1
    cx = "x='iw/2-(iw/zoom/2)'"
    cy = "y='ih/2-(ih/zoom/2)'"
    common = f"d={frames}:s={OUT_W}x{OUT_H}:fps={FPS}"
    if motion == 0:  # push in
        return f"zoompan=z='1+0.16*{e}':{cx}:{cy}:{common}"
    if motion == 1:  # pull out
        return f"zoompan=z='1.16-0.16*{e}':{cx}:{cy}:{common}"
    if motion == 2:  # pan left -> right
        return f"zoompan=z='1.14':x='(iw-iw/zoom)*{e}':y='(ih-ih/zoom)*0.4':{common}"
    if motion == 3:  # pan right -> left
        return f"zoompan=z='1.14':x='(iw-iw/zoom)*(1-{e})':y='(ih-ih/zoom)*0.4':{common}"
    if motion == 4:  # push in toward the upper third (faces)
        return f"zoompan=z='1+0.18*{e}':x='(iw-iw/zoom)*0.5':y='(ih-ih/zoom)*0.22':{common}"
    # diagonal drift
    return f"zoompan=z='1.12':x='(iw-iw/zoom)*{e}':y='(ih-ih/zoom)*(1-{e})*0.7':{common}"


def render_ken_burns_clip(img_path: str, duration: float, clip_index: int, output_clip: str):
    """Renders one 720x1280 animated clip with eased zoom/pan and a touch of colour punch."""
    frames = max(int(round(duration * FPS)), FPS)
    motion = [0, 2, 4, 1, 3, 5][clip_index % 6]
    vf = (
        f"scale={SRC_W}:{SRC_H}:force_original_aspect_ratio=increase,crop={SRC_W}:{SRC_H},"
        f"{_motion_expr(motion, frames)},eq=saturation=1.1:contrast=1.04,format=yuv420p"
    )
    cmd = [
        "ffmpeg", "-y", "-i", img_path,
        "-vf", vf,
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
        "-threads", "1", "-an",
        output_clip,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_reel_video(
    image_paths: list,
    durations: list,
    audio_path: str,
    output_mp4: str,
    job_id: str,
    transitions: list,
    ass_path=None,
    progress_cb=None,
):
    """
    Low-RAM Reel pipeline:
    1. Renders each scene sequentially with eased Ken Burns motion.
    2. Applies tone-matched xfade transitions in RAM-safe batches of 3 clips.
    3. Concatenates batches, muxes the mastered audio, and burns karaoke captions.
    """
    fade = 0.55
    batch_size = 3
    temp_files = []
    batch_paths = []
    concat_file = os.path.join(OUTPUT_DIR, f"{job_id}_concat.txt")
    stitched_no_sub = os.path.join(OUTPUT_DIR, f"{job_id}_nosub.mp4")

    try:
        total_scenes = len(image_paths)
        transition_counter = 0

        for b_start in range(0, total_scenes, batch_size):
            b_imgs = image_paths[b_start : b_start + batch_size]
            b_durs = durations[b_start : b_start + batch_size]
            batch_clips = []

            for local_i, (img, dur) in enumerate(zip(b_imgs, b_durs)):
                global_i = b_start + local_i
                is_last_in_batch = local_i == len(b_imgs) - 1
                render_dur = max(dur, 1.6) + (fade if not is_last_in_batch else 0.0)
                clip_path = os.path.join(OUTPUT_DIR, f"{job_id}_kb_{global_i}.mp4")
                render_ken_burns_clip(img, render_dur, global_i, clip_path)
                batch_clips.append(clip_path)
                temp_files.append(clip_path)
                if progress_cb:
                    progress_cb(global_i + 1, total_scenes)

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
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-i", batch_clips[0],
                            "-vf", vf_str,
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                            "-threads", "1", "-an", batch_out,
                        ],
                        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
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

                subprocess.run(
                    [
                        "ffmpeg", "-y", *inputs,
                        "-filter_complex", ";".join(filters),
                        "-map", "[vout]",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                        "-threads", "1", "-an", batch_out,
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )

            for cp in batch_clips:
                if os.path.exists(cp):
                    os.remove(cp)

            batch_paths.append(batch_out)
            temp_files.append(batch_out)

        with open(concat_file, "w", encoding="utf-8") as f:
            for bp in batch_paths:
                f.write(f"file '{bp}'\n")
        temp_files.append(concat_file)
        temp_files.append(stitched_no_sub)

        subprocess.run(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat_file,
                "-i", audio_path,
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                "-threads", "1", "-shortest", "-movflags", "+faststart",
                stitched_no_sub,
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        # Burn karaoke captions (falls back to the caption-free video if libass/fonts are missing)
        if ass_path and os.path.exists(ass_path):
            escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")
            try:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-i", stitched_no_sub,
                        "-vf", f"ass={escaped_ass}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22",
                        "-c:a", "copy", "-threads", "1", "-movflags", "+faststart",
                        output_mp4,
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except Exception:
                shutil.copyfile(stitched_no_sub, output_mp4)
        else:
            shutil.copyfile(stitched_no_sub, output_mp4)
    finally:
        for tf in temp_files:
            if os.path.exists(tf):
                os.remove(tf)
