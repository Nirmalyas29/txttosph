# Sound effects

Drop `<cue>.mp3|wav|ogg|m4a` here and it is picked up automatically. Every file is trimmed on load,
levelled to a common loudness and faded out, so raw files are fine.

| Cue | Used when the script has... |
|---|---|
| `what_meme` | a sudden absurd twist / "wait, what?" reveal |
| `ki_kore` | confusion or blame after a blunder ("how did this happen?") |
| `yeah_boy` | a win, success, celebration or high-energy call-to-action |
| `outro_laugh_adult` | **always** at the very end of every video (never mid-video) |

Placement rules (see `process_job` in `main.py`): never on the first line (hook) or last line, no back-to-back
repeats, at least 6 s apart, and at most 2 uses of one effect per video (3 for long scripts).
Not every effect is used in every video; the director only picks one when the script clearly matches.

See `LICENSES.md` for sources.
