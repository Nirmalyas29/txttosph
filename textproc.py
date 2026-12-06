"""Text extraction, dialogue detection and chunking."""
import json
import os
import re

from config import LANG_JSON_KEYS

SENTENCE_SPLIT = re.compile(r"(?<=[।॥.?!])\s+|\n+")
# "Raju: kya kar raha hai?" -> speaker label (max ~24 chars, no sentence punctuation inside)
SPEAKER_RE = re.compile(r"^\s*([^\W\d_][^:：।॥.?!\n]{0,23}?)\s*[:：]\s+(\S.*)$", re.UNICODE)


def _collapse_prose(text: str) -> str:
    """PDF/EPUB text has hard line wraps in the middle of sentences. Join them, keep paragraphs."""
    text = text.replace("\r\n", "\n")
    paragraphs = re.split(r"\n\s*\n", text)
    cleaned = []
    for para in paragraphs:
        lines = [ln.strip() for ln in para.split("\n")]
        lines = [ln for ln in lines if ln and not re.fullmatch(r"\d{1,4}", ln)]  # bare page numbers
        if lines:
            cleaned.append(" ".join(lines))
    return "\n".join(cleaned)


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
        try:
            text = "\n".join(p.get_text("text") for p in doc)
        finally:
            doc.close()
        return _collapse_prose(text), False
    elif ext == ".epub":
        import ebooklib
        from bs4 import BeautifulSoup
        from ebooklib import epub

        book = epub.read_epub(file_path)
        text = "\n".join(
            BeautifulSoup(i.get_content(), "html.parser").get_text("\n")
            for i in book.get_items()
            if i.get_type() == ebooklib.ITEM_DOCUMENT
        )
        return _collapse_prose(text), False
    raise ValueError("Unsupported format. Use .json, .txt, .pdf, or .epub")


def _split_long(segment: str, max_chars: int) -> list:
    """Split an over-long run of text at spaces. Never drops characters."""
    pieces = []
    rest = segment.strip()
    while len(rest) > max_chars:
        cut = rest.rfind(" ", 0, max_chars)
        if cut < max_chars * 0.4:  # no sensible space: hard cut
            cut = max_chars
        pieces.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        pieces.append(rest)
    return pieces


def chunk_text(text: str, max_chars: int = 220):
    blocks = text.split("||BREAK||")
    chunks = []
    for block in blocks:
        segments = SENTENCE_SPLIT.split(block)
        cur = ""
        for seg in segments:
            seg = seg.strip()
            if not seg:
                continue
            for piece in _split_long(seg, max_chars):
                if len(cur) + len(piece) + 1 <= max_chars:
                    cur = f"{cur} {piece}".strip()
                else:
                    if cur:
                        chunks.append(cur)
                    cur = piece
        if cur:
            chunks.append(cur)
    return chunks


def detect_dialogue(text: str):
    """
    If the script looks like "Speaker: line" dialogue, return a list of (speaker, line);
    otherwise return None. Needs at least 2 distinct speakers and most lines labelled.
    """
    lines = [ln for ln in (l.strip() for l in text.replace("||BREAK||", "\n").split("\n")) if ln]
    if len(lines) < 4:
        return None
    parsed = []
    labelled = 0
    for ln in lines:
        m = SPEAKER_RE.match(ln)
        if m:
            labelled += 1
            parsed.append((m.group(1).strip(), m.group(2).strip()))
        else:
            parsed.append((None, ln))
    speakers = {s for s, _ in parsed if s}
    if labelled / len(lines) < 0.6 or len(speakers) < 2 or len(speakers) > 6:
        return None
    # Unlabelled lines continue the previous speaker.
    result, last = [], None
    for s, line in parsed:
        last = s or last
        if last:
            result.append((last, line))
    return result


def build_chunks(text: str, max_chars: int = 220):
    """
    Returns a list of dicts: {"text": str, "speaker": Optional[str]}.
    Dialogue scripts keep one speaker per chunk; everything else has speaker=None.
    """
    dialogue = detect_dialogue(text)
    if dialogue:
        out = []
        for speaker, line in dialogue:
            for c in chunk_text(line, max_chars):
                out.append({"text": c, "speaker": speaker})
        return out
    return [{"text": c, "speaker": None} for c in chunk_text(text, max_chars)]
