"""
Audiobook Maker — convert EPUB books into audiobooks using Kokoro TTS.

A CustomTkinter desktop GUI that runs the Kokoro model in-process (kokoro-onnx),
converts selected/reordered chapters in parallel, and outputs an M4B audiobook
(chapter markers + cover + metadata) or per-chapter MP3/WAV/FLAC/OPUS, with an
optional .srt. See docs/HOW_IT_WORKS.md for the design.
"""

import subprocess
import os
import re
import shutil
import threading
import queue
import concurrent.futures
import ebooklib
from ebooklib import epub
from bs4 import BeautifulSoup
import customtkinter as ctk
from tkinter import filedialog, messagebox

# --- Config ---
VENV_PYTHON = os.path.join(os.path.dirname(__file__), "kokoro-tts", ".venv", "Scripts", "python.exe")
MODELS_DIR  = os.path.join(os.path.dirname(__file__), "kokoro-tts")
OUTPUT_BASE = r"G:\Audiobooks"
ICON_ICO    = os.path.join(os.path.dirname(__file__), "app_icon.ico")
ICON_PNG    = os.path.join(os.path.dirname(__file__), "app_icon.png")

MODEL_PATH  = os.path.join(MODELS_DIR, "kokoro-v1.0.onnx")
VOICES_PATH = os.path.join(MODELS_DIR, "voices-v1.0.bin")
SAMPLE_RATE = 24000   # Kokoro native output rate

# --- Settings persistence ---
CONFIG_PATH = os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"),
    "AudiobookMaker", "settings.json")


def load_config() -> dict:
    """Load saved UI settings; tolerate a missing or corrupt file."""
    try:
        import json
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config(data: dict):
    """Persist UI settings; never raise into the UI."""
    try:
        import json
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass

# --- Parallelism ---
# How many chapters to convert concurrently. Chapters share the single in-process
# TTS model and overlap their CPU inference for a real wall-clock speedup. Since
# inference is itself multi-threaded, going too high oversubscribes the CPU and
# stops helping — so the UI caps at 4 (a safe ceiling on this laptop's CPU).
_CORES      = os.cpu_count() or 4
MAX_JOBS    = max(1, min(4, _CORES // 2))          # upper bound offered in the UI
DEFAULT_JOBS = max(1, min(3, MAX_JOBS))            # sensible default

# How long the run must stay paused before the ~325 MB model is unloaded to free
# RAM. Quick pause/resume within this window keeps the model loaded (instant
# resume); a longer pause frees it and resume transparently reloads (~1-2 s).
UNLOAD_GRACE_MS = 5000

# Max characters per synthesis chunk. A single create() call can't be paused, so
# this caps how long pause / model-unload / job-lowering take to act (≈ the time
# to synthesize one chunk). ~250 chars ≈ 4-5 s on CPU — responsive without too
# much per-call overhead. (1000 chars was ~20 s — far too coarse.)
SYNTH_CHUNK_CHARS = 250

# --- Output formats ---
# (label shown in the dropdown, internal id). M4B is the single-file audiobook;
# the rest are one file per chapter. The engine encodes all of these via ffmpeg.
FORMATS = [
    ("M4B — single audiobook (chapters + cover)", "m4b"),
    ("MP3 — one file per chapter", "mp3"),
    ("WAV — one file per chapter", "wav"),
    ("FLAC — one file per chapter", "flac"),
    ("OPUS — one file per chapter", "opus"),
]
FORMAT_LABELS = [label for label, _ in FORMATS]

# Spoken when previewing a voice with no book/chapter loaded.
PREVIEW_FALLBACK_TEXT = (
    "This is a preview of the selected voice. "
    "The quick brown fox jumps over the lazy dog."
)
PREVIEW_CHARS = 400

# The voices offered in the picker. Trimmed to the four the user actually uses.
# (The engine still ships ~50 voices; any of them can be reached via the Voice
# blend formula, but only these are listed in the UI.)
FAVOURITE_VOICES = [
    ("af_heart",    "Heart — Female American"),
    ("am_eric",     "Eric — Male American"),
    ("bf_emma",     "Emma — Female British"),
    ("bf_isabella", "Isabella — Female British"),
]

# Flat list used for voice-id lookup.
VOICES = list(FAVOURITE_VOICES)

# Plain label list (kept for back-compat; the picker builds its own rows).
VOICE_LABELS = [display for _, display in VOICES]

# Voice-id prefix → (group label shown in the picker, region tag, gender glyph).
# The 2-letter prefix encodes language + gender, e.g. af = American Female.
# Region uses short text tags rather than flag emoji, which Tk/Windows can't
# render (they'd show as "US"/"GB" boxes anyway).
_VOICE_GROUPS = {
    "af": ("Female · American", "US", "♀"),
    "am": ("Male · American",   "US", "♂"),
    "bf": ("Female · British",  "UK", "♀"),
    "bm": ("Male · British",    "UK", "♂"),
}
_FAV_IDS = {vid for vid, _ in FAVOURITE_VOICES}


def voice_display(voice_id: str) -> str:
    """The human label for a voice id (e.g. 'Isabella — Female British')."""
    return next((d for vid, d in VOICES if vid == voice_id), voice_id)


def voice_short_name(display: str) -> str:
    """Just the given name from a display label ('Isabella — …' → 'Isabella')."""
    return display.split(" — ")[0].strip()


def voice_meta(voice_id: str):
    """Return (group_label, region, gender) for a voice id."""
    return _VOICE_GROUPS.get(voice_id[:2], ("Other", "", "🎙"))


def voice_menu_label(voice_id: str) -> str:
    """Pretty dropdown label, e.g. '♀  Isabella · UK'."""
    _, region, gender = voice_meta(voice_id)
    return f"{gender}  {voice_short_name(voice_display(voice_id))} · {region}"


# Pretty dropdown labels + maps to/from the canonical display string.
VOICE_MENU_LABELS = [voice_menu_label(vid) for vid, _ in VOICES]
_MENU_TO_DISPLAY = {voice_menu_label(vid): d for vid, d in VOICES}
_DISPLAY_TO_MENU = {d: voice_menu_label(vid) for vid, d in VOICES}


# ---------------------------------------------------------------------------
# TTS engine — in-process kokoro_onnx, loaded ONCE and shared across all
# chapter threads. Replaces the old per-chapter `kokoro_tts` CLI subprocess
# (which reloaded the 325 MB model every chapter). ONNX InferenceSession.run
# is thread-safe, so parallel chapters can share a single engine instance.
# ---------------------------------------------------------------------------

# IMPORTANT: the kokoro_onnx IMPORT is done here at module load on the MAIN
# thread. Importing it pulls in asyncio/windows_events, which subclasses
# subprocess.Popen; doing that lazily from a worker thread (preview/convert)
# races with the main thread and intermittently fails with the cryptic
# "function() argument 'code' must be code, not str". Importing eagerly on the
# main thread makes the later, thread-spawned engine construction safe.
try:
    from kokoro_onnx import Kokoro as _Kokoro
    _import_error = None
except Exception as _imp_e:     # surfaced only when the user starts a job
    _Kokoro = None
    _import_error = _imp_e

_engine = None
_engine_lock = threading.Lock()

# Tracks how many threads are *inside* engine.create() right now. The model may
# only be unloaded when this is 0 (nobody is mid-synthesis), which is exactly the
# case when all workers are parked at the pause barrier between chunks.
_synth_active = 0
_synth_lock = threading.Lock()

# Map our voice-id prefix → espeak language for correct accent/phonemes.
# a = American, b = British (others fall back to en-us for now).
_VOICE_LANG = {"a": "en-us", "b": "en-gb"}


def get_engine():
    """Construct (once) and return the shared Kokoro ONNX engine.

    The module import already happened on the main thread (see above); only the
    325 MB model construction is deferred to first use here. On resume after an
    unload, the FIRST caller reloads under the lock and the rest reuse it — so a
    burst of waking workers triggers exactly one reload, not N.
    """
    global _engine
    if _engine is not None:
        return _engine
    if _Kokoro is None:
        raise RuntimeError(
            f"Kokoro TTS engine could not be imported: {_import_error}")
    with _engine_lock:
        if _engine is None:
            _engine = _Kokoro(MODEL_PATH, VOICES_PATH)
    return _engine


def engine_is_loaded() -> bool:
    return _engine is not None


# kokoro_onnx stores voices as a lazy NpzFile (one shared zip handle). Reading
# `self.voices[name]` from several threads at once corrupts that handle
# (BadZipFile "Overlapped entries"). So we resolve a voice NAME to its style
# ndarray ONCE, under a lock, and cache it — after which every synth call passes
# a plain array and never touches the shared file handle concurrently.
_voice_style_cache: dict[str, object] = {}
_voice_style_lock = threading.Lock()


def _resolve_voice_style(engine, voice):
    """Return a style ndarray for `voice` (a name string or an array)."""
    import numpy as np
    if not isinstance(voice, str):
        return voice                       # already a (blended) array
    with _voice_style_lock:
        cached = _voice_style_cache.get(voice)
        if cached is None:
            cached = np.array(engine.get_voice_style(voice))   # copy out of NpzFile
            _voice_style_cache[voice] = cached
        return cached


def synth_create(piece, voice, speed, lang):
    """engine.create() wrapped so the unloader knows synthesis is in flight.

    Holding the synth-active count across the call guarantees the model can't be
    unloaded out from under an active create(). The voice is pre-resolved to a
    thread-safe style array so concurrent workers don't corrupt the NpzFile.
    """
    global _synth_active
    engine = get_engine()
    style = _resolve_voice_style(engine, voice)
    with _synth_lock:
        _synth_active += 1
    try:
        return engine.create(piece, voice=style, speed=speed, lang=lang)
    finally:
        with _synth_lock:
            _synth_active -= 1


def unload_engine() -> bool:
    """Drop the loaded model to free ~325 MB, but ONLY if no synthesis is in
    flight. Returns True if it actually unloaded. Safe to call when already
    unloaded (returns False)."""
    global _engine
    import gc
    with _engine_lock:
        if _engine is None:
            return False
        with _synth_lock:
            if _synth_active > 0:      # someone is mid-create(); don't pull the rug
                return False
            _engine = None
    gc.collect()
    # Best-effort: ask ONNX Runtime / allocator to return freed arenas to the OS.
    try:
        import ctypes
        ctypes.CDLL("kernel32").SetProcessWorkingSetSize(
            ctypes.c_void_p(-1), ctypes.c_size_t(-1), ctypes.c_size_t(-1))
    except Exception:
        pass
    return True


def voice_lang(voice_id: str) -> str:
    return _VOICE_LANG.get(voice_id[:1], "en-us")


# --- Voice blending -------------------------------------------------------
# A blend formula looks like "bf_isabella*0.6 + bf_emma*0.4". The result is a
# weighted sum of each voice's style array, which the engine accepts in place
# of a voice name. Blended arrays are cached by formula string.
_blend_cache: dict[str, object] = {}
_blend_lock = threading.Lock()


def is_blend(voice: str) -> bool:
    return isinstance(voice, str) and "*" in voice


def parse_blend_terms(formula: str) -> list[tuple[str, float]]:
    """Parse 'v1*w1 + v2*w2' → [(v1, w1), …], validating names and weights."""
    engine = get_engine()
    valid = set(engine.get_voices())
    terms = []
    for seg in formula.split("+"):
        part = seg.strip()
        if not part:
            continue
        if "*" not in part:
            raise ValueError("Each term must look like  voice*weight")
        name, raw = part.split("*", 1)
        name = name.strip()
        if name not in valid:
            raise ValueError(f"Unknown voice: {name}")
        try:
            w = float(raw.strip())
        except ValueError:
            raise ValueError(f"Invalid weight for {name}: {raw!r}")
        if w <= 0:
            raise ValueError(f"Weight for {name} must be positive")
        terms.append((name, w))
    if not terms:
        raise ValueError("Empty voice blend")
    return terms


def get_blended_voice(formula: str):
    """Return a cached blended style array for the given formula."""
    with _blend_lock:
        if formula in _blend_cache:
            return _blend_cache[formula]
    import numpy as np
    engine = get_engine()
    terms = parse_blend_terms(formula)
    total = sum(w for _, w in terms)
    blended = None
    for name, w in terms:
        style = np.asarray(engine.get_voice_style(name), dtype=np.float32)
        contrib = (w / total) * style
        blended = contrib if blended is None else blended + contrib
    with _blend_lock:
        _blend_cache[formula] = blended
    return blended


def resolve_voice(voice_spec: str):
    """Map a UI voice spec to what the engine wants: a blended array for a
    formula, else the plain voice-name string. Returns (engine_voice, voice_id)
    where voice_id is a representative id used for language inference."""
    if is_blend(voice_spec):
        terms = parse_blend_terms(voice_spec)
        return get_blended_voice(voice_spec), terms[0][0]
    return voice_spec, voice_spec


def chunk_text(text: str, max_chars: int = 1000,
               per_sentence: bool = False) -> list[str]:
    """Split text into chunks at sentence boundaries, each <= max_chars.
    Long single sentences are split on word boundaries. With per_sentence=True,
    each sentence becomes its own chunk (used for sentence-level subtitles)."""
    chunks, cur, cur_len = [], [], 0
    for raw in text.replace("\n", " ").split("."):
        s = raw.strip()
        if not s:
            continue
        s += "."
        if len(s) > max_chars:                      # giant sentence → word-split
            if cur:
                chunks.append(" ".join(cur)); cur, cur_len = [], 0
            words, piece, plen = s.split(), [], 0
            for w in words:
                if plen + len(w) + 1 > max_chars and piece:
                    chunks.append(" ".join(piece)); piece, plen = [], 0
                piece.append(w); plen += len(w) + 1
            if piece:
                chunks.append(" ".join(piece))
            continue
        if per_sentence:                            # one cue per sentence
            chunks.append(s)
            continue
        if cur_len + len(s) > max_chars and cur:
            chunks.append(" ".join(cur)); cur, cur_len = [], 0
        cur.append(s); cur_len += len(s)
    if cur:
        chunks.append(" ".join(cur))
    return chunks


# ---------------------------------------------------------------------------
# EPUB / audio helpers  (same logic as the CLI version)
# ---------------------------------------------------------------------------

def load_epub(path: str) -> list[tuple[str, str]]:
    book = epub.read_epub(path)

    # Build a map of filename → title from the epub's table of contents
    toc_titles: dict[str, str] = {}
    def _walk_toc(nodes):
        for node in nodes:
            if isinstance(node, tuple):
                section, children = node
                if hasattr(section, 'href') and hasattr(section, 'title'):
                    toc_titles[section.href.split('#')[0]] = section.title
                _walk_toc(children)
            elif hasattr(node, 'href') and hasattr(node, 'title'):
                toc_titles[node.href.split('#')[0]] = node.title
    _walk_toc(book.toc)

    # For split chapters, the _split_001 file has content; _split_000 is just a
    # header shell that also appears in the TOC. Collect which base names have a
    # _split_001 counterpart so we can skip the _split_000 stub.
    all_names = {item.get_name() for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT)}
    has_split_content = {
        name for name in all_names if name.replace("_split_000", "_split_001") in all_names
    }

    chapters = []
    for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        name = item.get_name()
        if name in has_split_content and "_split_000" in name:
            continue  # stub header — real content is in _split_001

        soup = BeautifulSoup(item.get_content(), "html.parser")
        text = soup.get_text(separator="\n", strip=True)
        if len(text.strip()) < 100:
            continue

        # For _split_001 files, look up the title using the _split_000 TOC key
        toc_key = name.replace("_split_001", "_split_000") if "_split_001" in name else name
        heading = soup.find(["h1", "h2", "h3"])
        title = (toc_titles.get(toc_key)
                 or toc_titles.get(name)
                 or (heading.get_text(strip=True) if heading else None)
                 or name)

        chapters.append((title, text))
    return chapters


def load_epub_meta(path: str) -> dict:
    """Return book-level metadata for the M4B: title, author, and cover bytes."""
    book = epub.read_epub(path)
    meta_title = book.get_metadata("DC", "title")
    meta_creator = book.get_metadata("DC", "creator")
    title = meta_title[0][0] if meta_title else os.path.splitext(os.path.basename(path))[0]
    author = meta_creator[0][0] if meta_creator else ""

    cover = _find_cover(book)
    cover_bytes = cover.get_content() if cover is not None else b""
    cover_ext = ""
    if cover is not None:
        mt = (cover.media_type or "").lower()
        cover_ext = ".png" if "png" in mt else ".jpg"
    return {"title": title, "author": author,
            "cover_bytes": cover_bytes, "cover_ext": cover_ext}


def _find_cover(book):
    """Locate the cover image via a fallback chain (mirrors audiblez's approach)."""
    def is_image(item):
        return item is not None and (item.media_type or "").startswith("image/")

    for item in book.get_items_of_type(ebooklib.ITEM_COVER):
        if is_image(item):
            return item
    for meta in book.get_metadata("OPF", "cover"):
        try:
            item = book.get_item_with_id(meta[1]["content"])
        except Exception:
            item = None
        if is_image(item):
            return item
    item = book.get_item_with_id("cover")
    if is_image(item):
        return item
    for item in book.get_items_of_type(ebooklib.ITEM_IMAGE):
        if "cover" in item.get_name().lower() and is_image(item):
            return item
    return None


def sanitize(name: str) -> str:
    return "".join(c if c.isalnum() or c in " _-" else "_" for c in name).strip().replace(" ", "_")


# ---------------------------------------------------------------------------
# Text normalization — make numbers, currency and common abbreviations read
# naturally. Self-contained (no extra dependencies). Conservative on purpose:
# only transforms cases that clearly improve TTS output. Toggleable in the UI.
# ---------------------------------------------------------------------------

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
         "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
         "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
         "eighty", "ninety"]
_SCALES = [(10**9, "billion"), (10**6, "million"), (1000, "thousand"), (100, "hundred")]


def _int_to_words(n: int) -> str:
    if n < 0:
        return "minus " + _int_to_words(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("" if n % 10 == 0 else "-" + _ONES[n % 10])
    for value, name in _SCALES:
        if n >= value:
            head = _int_to_words(n // value)
            rest = n % value
            tail = "" if rest == 0 else (" " + _int_to_words(rest))
            return f"{head} {name}{tail}"
    return str(n)  # unreachable for non-negative ints


def _year_to_words(y: int) -> str:
    # 1995 -> "nineteen ninety-five"; 2000 -> "two thousand"; 2010 -> "twenty ten"
    if 1100 <= y <= 1999 or 2010 <= y <= 2099:
        hi, lo = divmod(y, 100)
        if lo == 0:
            return _int_to_words(hi) + " hundred"
        if lo < 10:
            return _int_to_words(hi) + " oh " + _int_to_words(lo)
        return _int_to_words(hi) + " " + _int_to_words(lo)
    return _int_to_words(y)


# Abbreviations expanded as whole words (case-insensitive, keep it small/safe).
_ABBREV = {
    "Mr": "Mister", "Mrs": "Missus", "Ms": "Miss", "Dr": "Doctor",
    "Prof": "Professor", "St": "Saint", "vs": "versus", "etc": "et cetera",
    "Inc": "Incorporated", "Ltd": "Limited", "Jr": "Junior", "Sr": "Senior",
    "No": "Number", "approx": "approximately", "Fig": "Figure",
}
_ABBREV_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _ABBREV) + r")\.", re.IGNORECASE)

_CURRENCY_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{1,2}))?")
_NUMBER_RE = re.compile(r"\b\d{1,3}(?:,\d{3})+\b|\b\d+\b")


def _expand_currency(m: re.Match) -> str:
    dollars = int(m.group(1).replace(",", ""))
    cents = m.group(2)
    out = f"{_int_to_words(dollars)} dollar" + ("" if dollars == 1 else "s")
    if cents:
        c = int(cents.ljust(2, "0"))
        if c:
            out += f" and {_int_to_words(c)} cent" + ("" if c == 1 else "s")
    return out


def _expand_number(m: re.Match) -> str:
    raw = m.group(0)
    digits = raw.replace(",", "")
    # Leave very long digit strings (phone numbers, IDs) alone — reading them
    # as one huge number sounds worse than letting the engine handle them.
    if len(digits) > 7:
        return raw
    n = int(digits)
    # Plausible years read as years; everything else as cardinals.
    if "," not in raw and 1100 <= n <= 2099 and len(digits) == 4:
        return _year_to_words(n)
    return _int_to_words(n)


def normalize_text(text: str) -> str:
    """Expand currency, numbers and common abbreviations for nicer narration.

    Order matters: handle $ and % (which read off the raw digits) before the
    generic number expansion turns those digits into words.
    """
    text = _ABBREV_RE.sub(lambda m: _ABBREV[_abbrev_key(m.group(1))], text)
    text = _CURRENCY_RE.sub(_expand_currency, text)
    text = re.sub(r"\b(\d+)\s?%", lambda m: _int_to_words(int(m.group(1))) + " percent", text)
    text = re.sub(r"\s&\s", " and ", text)
    text = _NUMBER_RE.sub(_expand_number, text)
    return text


def _abbrev_key(found: str) -> str:
    """Map a matched abbreviation (any case) back to its canonical dict key."""
    for k in _ABBREV:
        if k.lower() == found.lower():
            return k
    return found


def _probe_duration(path: str) -> float:
    """Return audio duration in seconds via ffprobe."""
    out = subprocess.run(
        ["ffprobe", "-i", path, "-show_entries", "format=duration",
         "-v", "quiet", "-of", "default=noprint_wrappers=1:nokey=1"],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def build_m4b(chapter_files: list[tuple[str, str]], meta: dict, output_path: str,
              log: callable):
    """Assemble per-chapter MP3s into a single .m4b with chapter markers,
    cover art, and metadata.

    chapter_files: ordered list of (title, mp3_path).
    meta: dict from load_epub_meta (title/author/cover_bytes/cover_ext).
    """
    files = [(t, p) for t, p in chapter_files if p and os.path.exists(p)]
    if not files:
        raise RuntimeError("No chapter audio files to assemble into M4B.")

    work_dir = os.path.dirname(output_path)
    base = os.path.splitext(os.path.basename(output_path))[0]

    # 1. Concat list (absolute, forward-slashed paths for ffmpeg concat demuxer).
    list_file = os.path.join(work_dir, f"_{base}_concat.txt")
    with open(list_file, "w", encoding="utf-8") as f:
        for _, p in files:
            f.write(f"file '{os.path.abspath(p).replace(chr(92), '/')}'\n")

    # 2. FFMETADATA chapter file with REAL chapter titles + book metadata.
    meta_file = os.path.join(work_dir, f"_{base}_meta.txt")
    start_ms = 0
    with open(meta_file, "w", encoding="utf-8") as f:
        f.write(";FFMETADATA1\n")
        f.write(f"title={meta.get('title', '')}\n")
        f.write(f"artist={meta.get('author', '')}\n")
        f.write(f"album={meta.get('title', '')}\n\n")
        for title, p in files:
            dur = _probe_duration(p)
            end_ms = start_ms + int(dur * 1000)
            safe_title = title.replace("\n", " ").replace("=", " ").replace(";", " ")
            f.write("[CHAPTER]\nTIMEBASE=1/1000\n")
            f.write(f"START={start_ms}\nEND={end_ms}\ntitle={safe_title}\n\n")
            start_ms = end_ms

    # 3. Optional cover image written to a temp file.
    cover_file = ""
    cover_bytes = meta.get("cover_bytes") or b""
    if cover_bytes:
        cover_file = os.path.join(work_dir, f"_{base}_cover{meta.get('cover_ext', '.jpg')}")
        with open(cover_file, "wb") as f:
            f.write(cover_bytes)

    # 4. Single ffmpeg pass: concat audio + chapters + (cover) → AAC .m4b.
    cmd = ["ffmpeg", "-y",
           "-f", "concat", "-safe", "0", "-i", list_file,   # input 0: audio
           "-i", meta_file]                                  # input 1: chapters/meta
    if cover_file:
        cmd += ["-i", cover_file,                            # input 2: cover
                "-map", "0:a", "-map", "2:v",
                "-disposition:v", "attached_pic", "-c:v", "copy"]
    else:
        cmd += ["-map", "0:a"]
    cmd += ["-map_metadata", "1",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            "-f", "mp4", output_path]

    log("Assembling M4B (chapters + cover + metadata)…")
    proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace")

    for tmp in (list_file, meta_file, cover_file):
        if tmp and os.path.exists(tmp):
            os.remove(tmp)

    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed building M4B:\n{proc.stderr[-1500:]}")


def _encode_audio(audio, output_file: str):
    """Encode a float32 mono numpy array (24 kHz) to the file's format via ffmpeg.

    Container is chosen from the output extension (.mp3/.wav/.flac/.opus).
    Raw f32le is piped on stdin so we never touch disk for intermediates.
    """
    import numpy as np
    ext = os.path.splitext(output_file)[1].lower().lstrip(".")
    codec = {"mp3": ["-c:a", "libmp3lame", "-q:a", "2"],
             "flac": ["-c:a", "flac"],
             "opus": ["-c:a", "libopus", "-b:a", "64k"],
             "wav": ["-c:a", "pcm_s16le"]}.get(ext, ["-c:a", "libmp3lame", "-q:a", "2"])
    cmd = ["ffmpeg", "-y", "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "1",
           "-i", "pipe:0", *codec, output_file]
    proc = subprocess.run(cmd, input=np.asarray(audio, dtype=np.float32).tobytes(),
                          capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"ffmpeg encode failed:\n{proc.stderr.decode('utf-8', 'replace')[-1000:]}")


def _srt_time(t: float) -> str:
    """Seconds → SRT timestamp HH:MM:SS,mmm."""
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:        # guard rounding spill
        s += 1; ms = 0
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(segments: list[tuple[float, float, str]], path: str):
    """Write (start, end, text) segments to an SRT file."""
    with open(path, "w", encoding="utf-8") as f:
        for i, (start, end, text) in enumerate(segments, 1):
            f.write(f"{i}\n{_srt_time(start)} --> {_srt_time(end)}\n"
                    f"{text.strip()}\n\n")


def convert_and_merge(title: str, text: str, voice, voice_id: str,
                      output_file: str, log: callable, app=None,
                      speed: float = 1.0, cancel_check=None, srt_path: str = None,
                      pause_wait=None, throttle_wait=None):
    """Synthesize a chapter in-process with the shared Kokoro engine and write
    it to output_file. `voice` may be a voice-name string OR a pre-blended
    numpy style array (for voice mixing). `voice_id` is used only for the
    language inference and logging.

    If srt_path is given, a sentence/chunk-level SRT is written, timed from the
    real per-chunk audio durations. (kokoro_onnx exposes no per-token timings,
    so subtitles are chunk-level, not word-level karaoke.)

    pause_wait, if given, is called between chunks and should BLOCK while the
    run is paused — so pausing actually halts CPU work (not just at chapter
    boundaries). It returns False if the run was cancelled while waiting.
    """
    import numpy as np
    lang = voice_lang(voice_id)

    # Chunk size is a responsiveness knob: a single create() call can't be
    # interrupted, so the time per chunk is the floor for how fast pause / model-
    # unload / job-count-lowering can take effect. ~1000 chars ≈ 20s on CPU,
    # which is far too coarse; ~250 chars ≈ 4-5s, much snappier. Subtitle mode
    # already splits per sentence.
    pieces = chunk_text(text, max_chars=SYNTH_CHUNK_CHARS,
                        per_sentence=bool(srt_path))
    total = max(1, len(pieces))
    audio_parts = []
    segments = []          # (start_s, end_s, text) per chunk for subtitles
    elapsed = 0.0
    for i, piece in enumerate(pieces, 1):
        if cancel_check is not None and cancel_check():
            raise RuntimeError("cancelled")
        # Block here while paused — this is what makes pause free the CPU mid-
        # chapter instead of only between chapters.
        if pause_wait is not None and not pause_wait():
            raise RuntimeError("cancelled")
        # Block here if this chapter is "excess" under a lowered job count — so
        # lowering Parallel jobs parks in-flight chapters within one chunk
        # (not only at chapter boundaries). Returns False on cancel.
        if throttle_wait is not None and not throttle_wait():
            raise RuntimeError("cancelled")
        if app is not None:
            app._progress_q(title, f"Generating audio… {i}/{total} chunks")
        # synth_create re-fetches the engine each chunk, so if the model was
        # unloaded during a pause it is transparently reloaded here on resume.
        samples, _ = synth_create(piece, voice, speed, lang)
        audio_parts.append(samples)
        if srt_path:
            dur = len(samples) / SAMPLE_RATE
            segments.append((elapsed, elapsed + dur, piece))
            elapsed += dur

    if not audio_parts:
        raise RuntimeError(f"No audio produced for '{title}'")

    audio = np.concatenate(audio_parts)
    _encode_audio(audio, output_file)
    if srt_path:
        write_srt(segments, srt_path)


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

PAD = 12

# --- Palette (dark theme) ---------------------------------------------------
CLR_BG        = "#1a1b1e"   # window background
CLR_CARD      = "#25262b"   # panel / card background
CLR_CARD_2    = "#2c2e33"   # nested / input background
CLR_ACCENT    = "#3b82f6"   # primary blue
CLR_ACCENT_HV = "#2f6fd6"
CLR_GREEN     = "#3a8a52"   # preview / success accent
CLR_GREEN_HV  = "#46a061"
CLR_MUTED     = "#8b8d93"   # secondary text
CLR_HEADING   = "#aeb0b6"   # section header text
CLR_BORDER    = "#34363c"
CLR_DRAG      = "#2b4a73"   # accent-tinted bg for a row being dragged
CLR_ROW_HOVER = "#33353b"   # slightly lighter than a card, for row hover

SIDEBAR_W = 290


def _section(parent, text):
    """A small uppercase section header used inside the sidebar."""
    return ctk.CTkLabel(
        parent, text=text.upper(), anchor="w",
        font=ctk.CTkFont(size=11, weight="bold"), text_color=CLR_HEADING)


def _bind_drag(widget, on_press, on_move, on_release):
    """Bind press/move/release on a CTk widget AND all its internal tk children.

    CustomTkinter widgets are composite (a frame wrapping a canvas + inner tk
    widget); a click lands on an inner child, so binding only the wrapper misses
    it. Binding recursively guarantees the drag fires wherever the row is grabbed.
    """
    def _apply(w):
        try:
            w.bind("<Button-1>", on_press, add="+")
            w.bind("<B1-Motion>", on_move, add="+")
            w.bind("<ButtonRelease-1>", on_release, add="+")
        except Exception:
            pass
        for child in w.winfo_children():
            _apply(child)
    _apply(widget)


class _WideOptionMenu(ctk.CTkOptionMenu):
    """A CTkOptionMenu whose popped-up list matches the button's own width.

    CTk sizes the dropdown to its content (via a character count), not to the
    button, so a wide button shows a narrow menu. We size the menu's
    `min_character_width` from the button's actual pixel width just before it
    opens, so the list lines up under the box it came from.
    """

    def _open_dropdown_menu(self):
        try:
            px = self.winfo_width()
            # Approx average glyph width for the menu font (~size*0.6 px).
            size = 13
            try:
                size = self._dropdown_menu._font.cget("size")
            except Exception:
                pass
            char_px = max(6, int(size * 0.6))
            chars = max(18, int(px / char_px))
            self._dropdown_menu.configure(min_character_width=chars)
        except Exception:
            pass
        super()._open_dropdown_menu()


def _dropdown(parent, variable, values, **kw):
    """A CTkOptionMenu styled to match the dark theme — including the popped-up
    menu list, which otherwise renders as an ugly pale-gray Tk menu, and is
    sized to match the button's width."""
    opts = dict(
        variable=variable, values=values, height=36,
        fg_color=CLR_CARD_2, button_color=CLR_CARD_2, button_hover_color=CLR_ACCENT,
        text_color="#e6e7ea",
        dropdown_fg_color=CLR_CARD_2, dropdown_hover_color=CLR_ACCENT,
        dropdown_text_color="#e6e7ea",
        dropdown_font=ctk.CTkFont(size=13),
        corner_radius=8,
    )
    opts.update(kw)
    return _WideOptionMenu(parent, **opts)


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Audiobook Maker")
        self.geometry("1040x720")
        self.minsize(940, 620)
        self.resizable(True, True)
        self.configure(fg_color=CLR_BG)
        self._set_app_icon()

        self._chapters: list[tuple[str, str]] = []
        self._chapter_vars: list[ctk.BooleanVar] = []
        self._chapter_rows: list[dict] = []   # per-row widgets, in display order
        self._drag = None                     # state while dragging a row
        self._running = False
        self._paused = False
        self._closing = False
        # Live "parallel jobs" gate. All in-flight chapters register in
        # _running_ids (in start order). Between chunks each worker checks its
        # rank: only the first `target` ranks may synthesize; the rest PARK
        # (block on _job_cond) until a slot frees or the target is raised. So
        # lowering the job count parks excess chapters within one chunk (~5s),
        # and raising it un-parks them — both effectively instant.
        self._job_cond = threading.Condition()
        self._running_ids: list[int] = []   # active chapter ids, in start order
        self._next_run_id = 0
        self._active_jobs = 0               # kept for status display compatibility
        self._last_logged_jobs = None
        self._unload_timer = None   # pending after() id for pause-time unload
        # Multiple chapters may convert in parallel, so track all live procs.
        self._active_procs: set[subprocess.Popen] = set()
        self._proc_lock = threading.Lock()
        self._log_queue: queue.Queue = queue.Queue()
        # Set = running; cleared = paused. The conversion thread waits on this
        # between chapters so a pause never corrupts a half-written file.
        self._pause_event = threading.Event()
        self._pause_event.set()
        # Live progress per in-flight chapter, shown aggregated on the status bar.
        self._chapter_progress: dict[str, str] = {}
        self._done_count = 0
        self._total_count = 0
        self._chapter_outputs: dict[int, tuple[str, str]] = {}
        self._previewing = False
        self._cfg = load_config()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build_ui()
        self._apply_config()
        self._poll_log()
        # Warm the TTS engine in the background so the first Preview/Convert
        # isn't a cold start. The import already ran on the main thread; this
        # just kicks off the 325 MB model construction early.
        if _Kokoro is not None:
            threading.Thread(target=self._warm_engine, daemon=True).start()

    def _warm_engine(self):
        try:
            get_engine()
        except Exception:
            pass   # surfaced later if the user actually starts a job

    def _set_app_icon(self):
        # .ico gives the proper Windows titlebar/taskbar icon; the PNG via
        # iconphoto is a cross-platform fallback. Both are best-effort.
        try:
            if os.path.exists(ICON_ICO):
                self.iconbitmap(ICON_ICO)
        except Exception:
            pass
        try:
            if os.path.exists(ICON_PNG):
                from tkinter import PhotoImage
                self._icon_img = PhotoImage(file=ICON_PNG)  # keep a ref alive
                self.iconphoto(True, self._icon_img)
        except Exception:
            pass

    def _register_proc(self, proc):
        with self._proc_lock:
            self._active_procs.add(proc)

    def _unregister_proc(self, proc):
        with self._proc_lock:
            self._active_procs.discard(proc)

    def _kill_all_procs(self):
        with self._proc_lock:
            procs = list(self._active_procs)
        for p in procs:
            try:
                p.kill()
            except Exception:
                pass

    def _apply_config(self):
        """Restore saved UI settings after the widgets are built."""
        c = self._cfg
        if not c:
            return
        try:
            if c.get("output_dir"):
                self._out_var.set(c["output_dir"])
            if c.get("voice") in [d for _, d in VOICES]:
                self._voice_var.set(c["voice"])
            if c.get("format") in FORMAT_LABELS:
                self._format_var.set(c["format"])
            if c.get("jobs"):
                try:                       # clamp a stale saved value into 1..MAX_JOBS
                    j = max(1, min(MAX_JOBS, int(c["jobs"])))
                except (ValueError, TypeError):
                    j = DEFAULT_JOBS
                self._jobs_var.set(str(j))
            if "skip_existing" in c:
                self._skip_existing_var.set(bool(c["skip_existing"]))
            if "normalize" in c:
                self._normalize_var.set(bool(c["normalize"]))
            if "subtitles" in c:
                self._subtitles_var.set(bool(c["subtitles"]))
            if c.get("blend"):
                self._blend_var.set(c["blend"])
            self._sync_voice_choice()
        except Exception:
            pass

    def _gather_config(self) -> dict:
        try:
            return {
                "output_dir": self._out_var.get(),
                "voice": self._voice_var.get(),
                "format": self._format_var.get(),
                "jobs": self._jobs_var.get(),
                "skip_existing": bool(self._skip_existing_var.get()),
                "normalize": bool(self._normalize_var.get()),
                "subtitles": bool(self._subtitles_var.get()),
                "blend": self._blend_var.get().strip(),
            }
        except Exception:
            return {}

    def _on_close(self):
        # Guard against re-entry: clicking X while the main thread is mid-parse
        # (inside a nested event loop) could otherwise tear down widgets that an
        # in-flight render still references, leaving a "skeleton" window behind.
        if self._closing:
            return
        self._closing = True
        save_config(self._gather_config())
        self._pause_event.set()   # unblock any paused dispatcher thread
        self._kill_all_procs()
        # Skip self.destroy() entirely — tearing down widgets from within a
        # suspended event loop is what causes the stuck skeleton. os._exit kills
        # the process immediately and cleanly regardless of UI state.
        os._exit(0)

    # ------------------------------------------------------------------
    # Layout
    # ------------------------------------------------------------------

    def _build_ui(self):
        # Window grid: header (row 0), body (row 1, expands), footer (row 2).
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        self._build_header()
        self._build_body()
        self._build_footer()

    # ── Header ───────────────────────────────────────────────────────
    def _build_header(self):
        header = ctk.CTkFrame(self, corner_radius=0, fg_color=CLR_CARD, height=58)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_propagate(False)
        header.grid_columnconfigure(1, weight=1)

        # Small logo tile (uses the app icon png if present).
        try:
            from PIL import Image
            if os.path.exists(ICON_PNG):
                img = ctk.CTkImage(Image.open(ICON_PNG), size=(30, 30))
                ctk.CTkLabel(header, image=img, text="").grid(
                    row=0, column=0, padx=(PAD + 4, 8), pady=14)
        except Exception:
            pass

        title_box = ctk.CTkFrame(header, fg_color="transparent")
        title_box.grid(row=0, column=1, sticky="w", pady=8)
        ctk.CTkLabel(title_box, text="Audiobook Maker",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w")
        ctk.CTkLabel(title_box, text="EPUB → audiobook · Kokoro TTS",
                     font=ctk.CTkFont(size=11), text_color=CLR_MUTED).pack(anchor="w")

    # ── Body: sidebar (settings) + main (chapters/log) ───────────────
    def _build_body(self):
        body = ctk.CTkFrame(self, corner_radius=0, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=PAD, pady=(PAD, 6))
        body.grid_columnconfigure(0, minsize=SIDEBAR_W)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        self._build_sidebar(body)
        self._build_main(body)

    def _build_sidebar(self, parent):
        bar = ctk.CTkScrollableFrame(parent, corner_radius=12, fg_color=CLR_CARD,
                                     width=SIDEBAR_W, label_text="")
        bar.grid(row=0, column=0, sticky="nsew", padx=(0, PAD))
        bar.grid_columnconfigure(0, weight=1)
        r = 0

        def add(widget, pady=(0, 6), sticky="ew"):
            nonlocal r
            widget.grid(row=r, column=0, sticky=sticky, padx=12, pady=pady)
            r += 1

        # FILES ------------------------------------------------------
        add(_section(bar, "Files"), pady=(10, 4))
        self._epub_var = ctk.StringVar()
        epub_entry = ctk.CTkEntry(bar, textvariable=self._epub_var,
                                  placeholder_text="EPUB file…", fg_color=CLR_CARD_2)
        epub_entry.bind("<Return>",
                        lambda e: self._load_chapters(self._epub_var.get().strip().strip('"')))
        add(epub_entry, pady=(0, 4))
        add(ctk.CTkButton(bar, text="Browse EPUB", height=30,
                          command=self._browse_epub), pady=(0, 10))

        self._out_var = ctk.StringVar(value=OUTPUT_BASE)
        add(ctk.CTkEntry(bar, textvariable=self._out_var,
                         placeholder_text="Output folder…", fg_color=CLR_CARD_2), pady=(0, 4))
        add(ctk.CTkButton(bar, text="Browse output", height=30,
                          fg_color=CLR_CARD_2, hover_color=CLR_BORDER,
                          command=self._browse_output), pady=(0, 14))

        # VOICE ------------------------------------------------------
        add(_section(bar, "Voice"), pady=(0, 4))
        self._voice_var = ctk.StringVar(value=FAVOURITE_VOICES[3][1])   # Isabella default
        # Pretty dropdown: each entry shows gender glyph + name + region, e.g.
        # "♀  Isabella · UK". The menu var holds these pretty labels; we map
        # back to the canonical display string in _on_voice_choice.
        self._voice_choice_var = ctk.StringVar()
        add(_dropdown(bar, self._voice_choice_var, VOICE_MENU_LABELS,
                      height=38, command=self._on_voice_choice))
        self._sync_voice_choice()   # set the pretty label from _voice_var

        # Voice blend (advanced): a formula mixing two voices, NOT text to read.
        ctk.CTkLabel(bar, text="Voice blend — formula (optional)", anchor="w",
                     font=ctk.CTkFont(size=11), text_color=CLR_MUTED).grid(
            row=r, column=0, sticky="ew", padx=12, pady=(4, 2)); r += 1
        self._blend_var = ctk.StringVar(value="")
        add(ctk.CTkEntry(bar, textvariable=self._blend_var, fg_color=CLR_CARD_2,
                         placeholder_text="e.g. bf_isabella*0.6 + bf_emma*0.4"))

        # Preview text: type any sentence and click Preview to hear the voice.
        ctk.CTkLabel(bar, text="Preview text", anchor="w",
                     font=ctk.CTkFont(size=11), text_color=CLR_MUTED).grid(
            row=r, column=0, sticky="ew", padx=12, pady=(6, 2)); r += 1
        self._preview_text_var = ctk.StringVar(value="")
        add(ctk.CTkEntry(bar, textvariable=self._preview_text_var, fg_color=CLR_CARD_2,
                         placeholder_text="Type a sentence to hear…"))
        self._preview_btn = ctk.CTkButton(
            bar, text="🔊 Preview voice", height=30,
            command=self._start_preview, fg_color=CLR_GREEN, hover_color=CLR_GREEN_HV)
        add(self._preview_btn, pady=(2, 14))

        # OUTPUT -----------------------------------------------------
        add(_section(bar, "Output"), pady=(0, 4))
        self._format_var = ctk.StringVar(value=FORMAT_LABELS[0])
        add(_dropdown(bar, self._format_var, FORMAT_LABELS))

        jobs_box = ctk.CTkFrame(bar, fg_color="transparent")
        ctk.CTkLabel(jobs_box, text="Parallel jobs",
                     text_color=CLR_MUTED).pack(side="left")
        self._jobs_var = ctk.StringVar(value=str(DEFAULT_JOBS))
        _dropdown(jobs_box, self._jobs_var, [str(n) for n in range(1, MAX_JOBS + 1)],
                  width=72, height=30, command=self._on_jobs_changed).pack(side="right")
        add(jobs_box, pady=(6, 14))

        # OPTIONS ----------------------------------------------------
        add(_section(bar, "Options"), pady=(0, 6))
        self._skip_existing_var = ctk.BooleanVar(value=True)
        add(ctk.CTkCheckBox(bar, text="Skip existing files",
                            variable=self._skip_existing_var), pady=(0, 8))
        self._normalize_var = ctk.BooleanVar(value=True)
        add(ctk.CTkCheckBox(bar, text="Normalize text (numbers, etc.)",
                            variable=self._normalize_var), pady=(0, 8))
        self._subtitles_var = ctk.BooleanVar(value=False)
        add(ctk.CTkCheckBox(bar, text="Generate subtitles (.srt)",
                            variable=self._subtitles_var), pady=(0, 12))

    def _build_main(self, parent):
        main = ctk.CTkFrame(parent, corner_radius=0, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(0, weight=3)   # chapters
        main.grid_rowconfigure(1, weight=2)   # log

        # Chapters panel
        ch = ctk.CTkFrame(main, corner_radius=12, fg_color=CLR_CARD)
        ch.grid(row=0, column=0, sticky="nsew", pady=(0, PAD))
        ch.grid_columnconfigure(0, weight=1)
        ch.grid_rowconfigure(1, weight=1)

        ch_head = ctk.CTkFrame(ch, fg_color="transparent")
        ch_head.grid(row=0, column=0, sticky="ew", padx=PAD, pady=(10, 4))
        ch_head.grid_columnconfigure(0, weight=1)
        self._chapters_title = ctk.CTkLabel(
            ch_head, text="Chapters", font=ctk.CTkFont(size=14, weight="bold"))
        self._chapters_title.grid(row=0, column=0, sticky="w")
        btns = ctk.CTkFrame(ch_head, fg_color="transparent")
        btns.grid(row=0, column=1, sticky="e")
        ctk.CTkButton(btns, text="All", width=46, height=26, fg_color=CLR_CARD_2,
                      hover_color=CLR_BORDER, command=self._select_all).pack(side="left", padx=2)
        ctk.CTkButton(btns, text="None", width=52, height=26, fg_color=CLR_CARD_2,
                      hover_color=CLR_BORDER, command=self._select_none).pack(side="left", padx=2)

        self._chapter_scroll = ctk.CTkScrollableFrame(
            ch, corner_radius=8, fg_color=CLR_BG, label_text="")
        self._chapter_scroll.grid(row=1, column=0, sticky="nsew", padx=PAD, pady=(0, PAD))
        self._chapter_placeholder = ctk.CTkLabel(
            self._chapter_scroll, text="Load an EPUB to see its chapters.",
            text_color=CLR_MUTED)
        self._chapter_placeholder.pack(pady=20)

        # Log panel
        log = ctk.CTkFrame(main, corner_radius=12, fg_color=CLR_CARD)
        log.grid(row=1, column=0, sticky="nsew")
        log.grid_columnconfigure(0, weight=1)
        log.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(log, text="Log", font=ctk.CTkFont(size=14, weight="bold")).grid(
            row=0, column=0, sticky="w", padx=PAD, pady=(10, 4))
        self._log_box = ctk.CTkTextbox(
            log, state="disabled", wrap="word", fg_color=CLR_BG,
            font=ctk.CTkFont(family="Consolas", size=11))
        self._log_box.grid(row=1, column=0, sticky="nsew", padx=PAD, pady=(0, PAD))

    # ── Footer: status + progress + action buttons ───────────────────
    def _build_footer(self):
        footer = ctk.CTkFrame(self, corner_radius=0, fg_color=CLR_CARD)
        footer.grid(row=2, column=0, sticky="ew")
        footer.grid_columnconfigure(0, weight=1)

        left = ctk.CTkFrame(footer, fg_color="transparent")
        left.grid(row=0, column=0, sticky="ew", padx=(PAD + 4, PAD), pady=8)
        left.grid_columnconfigure(0, weight=1)
        self._status_var = ctk.StringVar(value="Load an EPUB to begin.")
        ctk.CTkLabel(left, textvariable=self._status_var, anchor="w",
                     font=ctk.CTkFont(size=11), text_color=CLR_MUTED).grid(
            row=0, column=0, sticky="ew")
        # Determinate bar driven by real progress (done chapters + in-flight
        # chunk fractions). Unlike an indeterminate bar it only repaints when
        # the value changes — no per-frame redraw loop burning CPU while the
        # window is open.
        self._progress = ctk.CTkProgressBar(left, mode="determinate", height=6)
        self._progress.set(0)
        self._progress.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self._progress.grid_remove()

        actions = ctk.CTkFrame(footer, fg_color="transparent")
        actions.grid(row=0, column=1, sticky="e", padx=(0, PAD), pady=8)
        self._pause_btn = ctk.CTkButton(
            actions, text="Pause", width=96, height=38,
            command=self._toggle_pause, fg_color=CLR_CARD_2,
            hover_color=CLR_BORDER, state="disabled")
        self._pause_btn.pack(side="left", padx=(0, 8))
        self._convert_btn = ctk.CTkButton(
            actions, text="Convert Selected", width=180, height=38,
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._start_conversion, fg_color=CLR_ACCENT,
            hover_color=CLR_ACCENT_HV)
        self._convert_btn.pack(side="left")

    # ------------------------------------------------------------------
    # File pickers
    # ------------------------------------------------------------------

    def _browse_epub(self):
        path = filedialog.askopenfilename(
            title="Select EPUB file",
            filetypes=[("EPUB files", "*.epub"), ("All files", "*.*")])
        if path:
            self._epub_var.set(path)
            self._load_chapters(path)

    def _browse_output(self):
        path = filedialog.askdirectory(title="Select output directory", initialdir=OUTPUT_BASE)
        if path:
            self._out_var.set(path)

    # ------------------------------------------------------------------
    # Voice dropdown
    # ------------------------------------------------------------------

    def _sync_voice_choice(self):
        """Point the dropdown's pretty label at the current `_voice_var`."""
        display = self._voice_var.get()
        self._voice_choice_var.set(_DISPLAY_TO_MENU.get(display, VOICE_MENU_LABELS[0]))

    def _on_voice_choice(self, pretty_label: str):
        """Dropdown selection → store the canonical display string."""
        self._voice_var.set(_MENU_TO_DISPLAY.get(pretty_label, self._voice_var.get()))

    # ------------------------------------------------------------------
    # Chapter list management
    # ------------------------------------------------------------------

    def _load_chapters(self, path: str):
        self._status("Parsing epub…")
        self.update_idletasks()  # repaint the status label without re-entering the event loop
        try:
            self._chapters = load_epub(path)
        except Exception as e:
            messagebox.showerror("Error", f"Could not parse epub:\n{e}")
            self._status("Failed to load epub.")
            return

        # Clear existing rows
        for widget in self._chapter_scroll.winfo_children():
            widget.destroy()
        self._chapter_vars.clear()
        self._chapter_rows.clear()

        for title, text in self._chapters:
            self._make_chapter_row(title, text, selected=True)

        self._reindex_rows()
        self._chapters_title.configure(text=f"Chapters  ({len(self._chapters)})")
        self._status(f"Loaded {len(self._chapters)} chapters. "
                     f"Drag to reorder · select chapters · then Convert.")

    @staticmethod
    def _fmt_duration(text: str) -> str:
        minutes = len(text.split()) / 150
        if minutes < 1:
            return f"{int(minutes * 60)}s"
        h, m = divmod(int(minutes), 60)
        return f"{h}h {m:02d}m" if h else f"{m}m"

    def _make_chapter_row(self, title: str, text: str, selected: bool):
        var = ctk.BooleanVar(value=selected)

        # Row layout: [grip] [checkbox + title ........] [duration]
        row = ctk.CTkFrame(self._chapter_scroll, fg_color=CLR_CARD_2, corner_radius=6)
        row.pack(fill="x", padx=4, pady=2)
        row.grid_columnconfigure(2, weight=1)

        grip = ctk.CTkLabel(row, text="⠿", width=18, text_color=CLR_MUTED,
                            font=ctk.CTkFont(size=15), cursor="fleur")
        grip.grid(row=0, column=0, padx=(8, 2), pady=4)

        num = ctk.CTkLabel(row, text="", width=24, anchor="e", text_color=CLR_MUTED,
                           font=ctk.CTkFont(size=12))
        num.grid(row=0, column=1, padx=(0, 4))

        cb = ctk.CTkCheckBox(row, variable=var, text=title)
        cb.grid(row=0, column=2, sticky="w", pady=2)

        dur = ctk.CTkLabel(row, text=self._fmt_duration(text), width=58, anchor="e",
                           text_color=CLR_MUTED, font=ctk.CTkFont(size=11))
        dur.grid(row=0, column=3, sticky="e", padx=(6, 10))

        rec = {"title": title, "text": text, "var": var,
               "row": row, "num": num, "grip": grip}
        self._chapter_rows.append(rec)
        self._chapter_vars.append(var)

        # Dragging from the grip / number / row background reorders the list.
        # CTk widgets are composite — a plain .bind() on the wrapper doesn't see
        # clicks, so bind on the real underlying tk widgets (recursively). The
        # checkbox is intentionally NOT bound, so clicking it still toggles.
        for w in (grip, num, row):
            _bind_drag(w, on_press=lambda e, r=rec: self._drag_start(r),
                       on_move=self._drag_motion, on_release=lambda e: self._drag_end())

        # Subtle hover highlight (only when not mid-drag) so the row feels live.
        def _enter(_e, r=rec):
            if self._drag is None:
                self._safe_set_fg(r["row"], CLR_ROW_HOVER)
                r["grip"].configure(text_color="#c8cad0")
        def _leave(_e, r=rec):
            if self._drag is None:
                self._safe_set_fg(r["row"], CLR_CARD_2)
                r["grip"].configure(text_color=CLR_MUTED)

        def _bind_hover(w):
            try:
                w.bind("<Enter>", _enter, add="+")
                w.bind("<Leave>", _leave, add="+")
            except Exception:
                pass
            for child in w.winfo_children():
                _bind_hover(child)
        for w in (grip, num, row, dur):
            _bind_hover(w)

    def _reindex_rows(self):
        """Renumber the visible rows to match their current order."""
        for i, rec in enumerate(self._chapter_rows, 1):
            rec["num"].configure(text=f"{i}.")
        # Keep the canonical lists in sync with the on-screen order.
        self._chapters = [(r["title"], r["text"]) for r in self._chapter_rows]
        self._chapter_vars = [r["var"] for r in self._chapter_rows]

    # --- drag-to-reorder ---------------------------------------------
    def _drag_start(self, rec):
        self._drag = {"rec": rec, "moved": False}
        row = rec["row"]
        try:
            # "Pick up" look: accent-tinted, raised border, grip brightened.
            row.configure(fg_color=CLR_DRAG, border_width=1, border_color=CLR_ACCENT)
            rec["grip"].configure(text_color="#e6e7ea")
            row.lift()
        except Exception:
            pass

    def _drag_motion(self, event):
        if not self._drag:
            return
        rec = self._drag["rec"]
        rows = self._chapter_rows
        try:
            cur = rows.index(rec)
        except ValueError:
            return
        y = event.y_root
        # Find the row whose vertical center the pointer has crossed, move there.
        target = cur
        for j, other in enumerate(rows):
            if other is rec:
                continue
            top = other["row"].winfo_rooty()
            mid = top + other["row"].winfo_height() / 2
            if j < cur and y < mid:
                target = min(target, j)
            elif j > cur and y > mid:
                target = max(target, j)
        if target != cur:
            self._drag["moved"] = True
            rows.insert(target, rows.pop(cur))
            self._repack_rows()
            self._reindex_rows()
            rec["row"].configure(fg_color=CLR_DRAG, border_width=1,
                                 border_color=CLR_ACCENT)
            rec["row"].lift()
            # Brief flash on the displaced neighbour for feedback.
            self._flash_row(rows[target + 1] if target + 1 < len(rows) else
                            (rows[target - 1] if target > 0 else None))

    def _drag_end(self):
        if not self._drag:
            return
        rec = self._drag["rec"]
        try:
            rec["grip"].configure(text_color=CLR_MUTED)
            # Settle back: fade the accent tint out to the normal card colour.
            self._fade_row(rec["row"], CLR_DRAG, CLR_CARD_2, steps=5)
        except Exception:
            try:
                rec["row"].configure(fg_color=CLR_CARD_2, border_width=0)
            except Exception:
                pass
        self._drag = None

    def _flash_row(self, rec):
        """Quick highlight pulse on a row to signal it shifted."""
        if not rec:
            return
        try:
            rec["row"].configure(fg_color=CLR_CARD)
            self.after(110, lambda: self._safe_set_fg(rec["row"], CLR_CARD_2))
        except Exception:
            pass

    def _safe_set_fg(self, widget, color):
        try:
            widget.configure(fg_color=color)
        except Exception:
            pass

    def _fade_row(self, widget, c_from, c_to, steps=5, i=0):
        """Animate a row's fg_color from c_from → c_to over a few frames."""
        def mix(a, b, t):
            a = a.lstrip("#"); b = b.lstrip("#")
            ar, ag, ab = int(a[0:2], 16), int(a[2:4], 16), int(a[4:6], 16)
            br, bg, bb = int(b[0:2], 16), int(b[2:4], 16), int(b[4:6], 16)
            r = round(ar + (br - ar) * t)
            g = round(ag + (bg - ag) * t)
            bl = round(ab + (bb - ab) * t)
            return f"#{r:02x}{g:02x}{bl:02x}"
        try:
            t = i / steps
            widget.configure(fg_color=mix(c_from, c_to, t))
            if i >= steps:
                widget.configure(fg_color=c_to, border_width=0)
                return
            self.after(22, lambda: self._fade_row(widget, c_from, c_to, steps, i + 1))
        except Exception:
            pass

    def _repack_rows(self):
        for rec in self._chapter_rows:
            rec["row"].pack_forget()
        for rec in self._chapter_rows:
            rec["row"].pack(fill="x", padx=4, pady=2)

    def _select_all(self):
        for v in self._chapter_vars:
            v.set(True)

    def _select_none(self):
        for v in self._chapter_vars:
            v.set(False)

    # ------------------------------------------------------------------
    # Conversion
    # ------------------------------------------------------------------

    def _toggle_pause(self):
        if not self._running:
            return
        if self._paused:
            # Resume
            self._paused = False
            self._pause_event.set()
            self._cancel_unload_timer()
            self._pause_btn.configure(text="Pause", fg_color=CLR_CARD_2, hover_color=CLR_BORDER)
            # Determinate bar: nothing to restart — it just resumes advancing as
            # chunks complete and _render_status updates its value.
            if not engine_is_loaded():
                self._log("▶ Resumed — reloading model…")
                self._status("Resumed — reloading model…")
            else:
                self._log("▶ Resumed.")
                self._status("Resumed.")
        else:
            # Pause — stops between text chunks, so CPU work halts within a
            # second or two (not only at chapter boundaries).
            self._paused = True
            self._pause_event.clear()
            self._pause_btn.configure(text="Resume", fg_color=CLR_ACCENT, hover_color=CLR_ACCENT_HV)
            # Determinate bar simply holds its current value while paused.
            self._log("⏸ Paused — synthesis halts after the current chunk; "
                      "resume to continue.")
            self._status("Paused — CPU idle.")
            # After a grace period (still paused), free the ~325 MB model.
            self._schedule_unload()

    # --- pause-time model unloading ----------------------------------
    def _schedule_unload(self):
        """Arrange to free the model after UNLOAD_GRACE_MS of continuous pause."""
        self._cancel_unload_timer()
        if not engine_is_loaded():
            return   # nothing to free
        secs = UNLOAD_GRACE_MS // 1000
        self._log(f"  • Will free the model from RAM if still paused in {secs}s…")
        self._unload_timer = self.after(UNLOAD_GRACE_MS, self._try_unload)

    def _cancel_unload_timer(self):
        t = getattr(self, "_unload_timer", None)
        if t is not None:
            try:
                self.after_cancel(t)
            except Exception:
                pass
            self._unload_timer = None

    def _try_unload(self, attempt: int = 0):
        """Unload the model if we're still paused and no chunk is mid-synthesis.
        Workers park between chunks; keep checking for as long as we stay paused
        (the loop exits the moment you resume, so it can't spin forever)."""
        self._unload_timer = None
        if not (self._paused and self._running) or self._closing:
            return
        if unload_engine():
            self._log("  ✓ Model unloaded — RAM freed. Resume reloads it (~1–2s).")
            self._status("Paused — model unloaded, RAM freed.")
            return
        # A chunk is still synthesizing; wait for it to finish, then try again.
        if attempt == 0:
            self._log("  • Waiting for the current chunk to finish before "
                      "freeing memory…")
        self._unload_timer = self.after(500, lambda: self._try_unload(attempt + 1))

    def _start_preview(self):
        if self._previewing or self._running:
            return
        voice_display = self._voice_var.get()
        voice_id = next((vid for vid, disp in VOICES if disp == voice_display), None)
        if not voice_id:
            messagebox.showerror("Error", "Please select a valid voice.")
            return

        # A blend formula (contains '*') overrides the dropdown voice.
        blend = self._blend_var.get().strip()
        try:
            if blend and is_blend(blend):
                voice, voice_id = resolve_voice(blend)
                voice_display = f"blend: {blend}"
            elif blend:
                # Looks like text/garbage, not a formula — guide the user.
                messagebox.showerror(
                    "Voice blend",
                    "The 'Voice blend' box expects a formula like\n"
                    "  bf_isabella*0.6 + bf_emma*0.4\n\n"
                    "To preview spoken words, use the 'Preview text' box instead.")
                return
            else:
                voice = voice_id
        except Exception as e:
            messagebox.showerror("Invalid voice blend", str(e))
            return

        # What to speak: the typed Preview text if given, else the start of the
        # first selected chapter, else a fixed fallback sentence.
        typed = self._preview_text_var.get().strip()
        if typed:
            sample = typed
        elif self._chapters:
            sel = [i for i, v in enumerate(self._chapter_vars) if v.get()]
            idx = sel[0] if sel else 0
            sample = self._chapters[idx][1][:PREVIEW_CHARS] or PREVIEW_FALLBACK_TEXT
        else:
            sample = PREVIEW_FALLBACK_TEXT
        if bool(self._normalize_var.get()):
            sample = normalize_text(sample)

        self._previewing = True
        self._preview_btn.configure(state="disabled", text="Generating…")
        self._status(f"Generating preview — {voice_display}…")
        threading.Thread(target=self._preview_thread,
                         args=(sample, voice, voice_id, voice_display), daemon=True).start()

    def _preview_thread(self, sample: str, voice, voice_id: str, voice_display: str):
        import tempfile
        tmp_dir = tempfile.mkdtemp(prefix="abk_preview_")
        out_mp3 = os.path.join(tmp_dir, "preview.mp3")
        try:
            convert_and_merge("Preview", sample, voice, voice_id, out_mp3,
                              log=lambda m: None, app=self,
                              cancel_check=lambda: self._closing)
            if self._closing:
                return
            self._status_q(f"Playing preview — {voice_display}")
            # ffplay ships with the ffmpeg suite; play once, no window.
            proc = subprocess.Popen(
                ["ffplay", "-autoexit", "-nodisp", "-loglevel", "quiet", out_mp3])
            self._register_proc(proc)
            try:
                proc.wait()
            finally:
                self._unregister_proc(proc)
        except Exception as e:
            self._status_q(f"Preview failed: {e}")
            self._queue_call(lambda e=e: messagebox.showerror(
                "Preview failed", str(e)))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self._queue_call(self._preview_finished)

    def _preview_finished(self):
        self._previewing = False
        self._preview_btn.configure(state="normal", text="🔊 Preview")
        if not self._running:
            self._status("Ready.")

    def _start_conversion(self):
        if self._running:
            return

        epub_path = self._epub_var.get().strip()
        if not epub_path or not os.path.exists(epub_path):
            messagebox.showerror("Error", "Please select a valid epub file.")
            return
        if not self._chapters:
            messagebox.showerror("Error", "No chapters loaded.")
            return

        selected = [i for i, v in enumerate(self._chapter_vars) if v.get()]
        if not selected:
            messagebox.showwarning("Nothing selected", "Please check at least one chapter.")
            return

        voice_display = self._voice_var.get()
        voice_id = next((vid for vid, disp in VOICES if disp == voice_display), None)
        if not voice_id:
            messagebox.showerror("Error", "Please select a valid voice.")
            return

        # A non-empty blend formula overrides the dropdown voice.
        blend = self._blend_var.get().strip()
        try:
            if blend:
                voice, voice_id = resolve_voice(blend)
                voice_display = f"blend: {blend}"
            else:
                voice, voice_id = voice_id, voice_id
        except Exception as e:
            messagebox.showerror("Invalid voice blend", str(e))
            return

        output_dir = self._out_var.get().strip()
        os.makedirs(output_dir, exist_ok=True)

        try:
            jobs = int(self._jobs_var.get())
        except (ValueError, AttributeError):
            jobs = DEFAULT_JOBS
        jobs = max(1, min(MAX_JOBS, jobs))

        fmt = next((fid for label, fid in FORMATS
                    if label == self._format_var.get()), "mp3")
        skip_existing = bool(self._skip_existing_var.get())
        self._normalize = bool(self._normalize_var.get())
        self._subtitles = bool(self._subtitles_var.get())
        # M4B is assembled from per-chapter MP3s; otherwise the chosen format
        # IS the per-chapter format. Track the per-chapter audio extension.
        self._audio_ext = "mp3" if fmt in ("mp3", "m4b") else fmt

        self._running = True
        self._paused = False
        self._pause_event.set()
        self._chapter_progress = {}
        self._done_count = 0
        self._total_count = len(selected)
        # Ordered slot per selected chapter, for assembling an M4B in reading order.
        self._chapter_outputs: dict[int, tuple[str, str]] = {}
        self._convert_btn.configure(state="disabled", text="Converting…")
        self._preview_btn.configure(state="disabled")
        self._pause_btn.configure(state="normal", text="Pause",
                                  fg_color=CLR_CARD_2, hover_color=CLR_BORDER)
        self._progress.grid()
        self._progress.set(0)
        self._log_clear()
        self._log(f"Starting conversion — voice: {voice_display}")
        self._log(f"Parallel jobs: {jobs} (adjustable during run)   Format: {fmt.upper()}   "
                  f"Skip existing: {'on' if skip_existing else 'off'}   Output: {output_dir}\n")

        # Seed the "jobs changed" log so the starting value isn't re-announced.
        self._last_logged_jobs = jobs

        threading.Thread(
            target=self._conversion_thread,
            args=(selected, voice, voice_id, output_dir, fmt, epub_path, skip_existing),
            daemon=True
        ).start()

    def _pause_wait(self) -> bool:
        """Block while paused so CPU work actually stops; called between chunks.
        Returns False if the run is closing (so the worker can bail out)."""
        while not self._pause_event.wait(timeout=0.2):
            if self._closing:
                return False
        return not self._closing

    def _current_job_target(self) -> int:
        """The live 'Parallel jobs' value (re-read each chapter so it's adaptive)."""
        try:
            return max(1, min(MAX_JOBS, int(self._jobs_var.get())))
        except (ValueError, AttributeError):
            return DEFAULT_JOBS

    def _on_jobs_changed(self, _value=None):
        """User changed the 'Parallel jobs' dropdown. Wake all parked workers so
        the new target takes effect immediately — a raise un-parks extras, a
        lower makes the excess park at their next between-chunk check."""
        target = self._current_job_target()
        with self._job_cond:
            self._job_cond.notify_all()
        if self._running and target != self._last_logged_jobs:
            self._last_logged_jobs = target
            self._log(f"  • Parallel jobs set to {target} "
                      f"(in-flight chapters adjust within a few seconds)")

    def _job_register(self) -> int:
        """Register an in-flight chapter; returns its run-id (start order)."""
        with self._job_cond:
            rid = self._next_run_id
            self._next_run_id += 1
            self._running_ids.append(rid)
            self._active_jobs = len(self._running_ids)
            return rid

    def _job_unregister(self, rid: int):
        with self._job_cond:
            if rid in self._running_ids:
                self._running_ids.remove(rid)
            self._active_jobs = len(self._running_ids)
            self._job_cond.notify_all()   # a freed slot may un-park a parked worker

    def _throttle_wait(self, rid: int) -> bool:
        """Between-chunk gate: allow only the first `target` chapters (by start
        order) to synthesize; park the rest until a slot frees or the target is
        raised. Returns False on cancel/close."""
        with self._job_cond:
            while True:
                if self._closing:
                    return False
                target = self._current_job_target()
                try:
                    rank = self._running_ids.index(rid)
                except ValueError:
                    return True   # not tracked (shouldn't happen) — let it run
                if rank < target:
                    return True   # within the live limit → synthesize
                # Excess under a lowered count → park until woken/timeout.
                self._job_cond.wait(timeout=0.5)

    def _convert_one(self, n: int, total: int, idx: int, voice, voice_id: str,
                     output_dir: str, skip_existing: bool):
        """Convert a single chapter — runs inside a thread-pool worker.
        `voice` is a voice-name string or a pre-blended style array."""
        # Honour pause: don't start a new chapter while paused.
        while not self._pause_event.wait(timeout=0.2):
            if self._closing:
                return
        if self._closing:
            return

        title, text = self._chapters[idx]
        safe = sanitize(title) or f"chapter_{idx+1:03d}"
        ext = "." + self._audio_ext
        output_file = os.path.join(output_dir, safe + ext)
        srt_path = (os.path.join(output_dir, safe + ".srt")
                    if getattr(self, "_subtitles", False) else None)

        # Resume: if the audio already exists, skip re-synthesizing it. (No need
        # to register in the job gate — there's no synthesis to throttle.)
        if skip_existing and os.path.exists(output_file):
            with self._proc_lock:
                self._chapter_outputs[n] = (title, output_file)
            self._log(f"[{n}/{total}] {title}")
            self._log(f"  ⏭ Skipped (already exists): {os.path.basename(output_file)}")
            self._chapter_done(title)
            return

        if getattr(self, "_normalize", False):
            text = normalize_text(text)

        # Register this chapter in the live job gate; its between-chunk throttle
        # parks it if it's "excess" under a lowered Parallel jobs count.
        rid = self._job_register()
        self._log(f"[{n}/{total}] {title}")
        try:
            convert_and_merge(title, text, voice, voice_id, output_file,
                              log=self._log, app=self,
                              cancel_check=lambda: self._closing,
                              srt_path=srt_path, pause_wait=self._pause_wait,
                              throttle_wait=lambda: self._throttle_wait(rid))
            # Record in reading-order slot n so an M4B can be assembled in order
            # even though chapters finish out of order under parallelism.
            with self._proc_lock:
                self._chapter_outputs[n] = (title, output_file)
            self._log(f"  ✓ Saved: {os.path.basename(output_file)}")
        except Exception as e:
            self._log(f"  ✗ Failed [{title}]: {e}")
        finally:
            self._job_unregister(rid)
            self._chapter_done(title)

    def _conversion_thread(self, selected: list[int], voice, voice_id: str,
                           output_dir: str, fmt: str, epub_path: str,
                           skip_existing: bool):
        try:
            total = len(selected)
            with self._job_cond:
                self._running_ids.clear()
                self._next_run_id = 0
                self._active_jobs = 0
            # Pool is sized to the ceiling; the per-chunk throttle in _convert_one
            # narrows actual synthesis concurrency to the current dropdown value,
            # so the user can raise/lower "Parallel jobs" mid-run.
            with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_JOBS) as pool:
                futures = [
                    pool.submit(self._convert_one, n, total, idx,
                                voice, voice_id, output_dir, skip_existing)
                    for n, idx in enumerate(selected, 1)
                ]
                for f in concurrent.futures.as_completed(futures):
                    if self._closing:
                        break

            converted = sum(1 for n in range(1, total + 1)
                            if n in self._chapter_outputs)
            self._log(f"\nConverted {converted}/{total} chapter(s).")

            if fmt == "m4b" and not self._closing and converted:
                self._status_q("Assembling M4B…")
                try:
                    meta = load_epub_meta(epub_path)
                    ordered = [self._chapter_outputs[n]
                               for n in sorted(self._chapter_outputs)]
                    safe_book = sanitize(meta["title"]) or "audiobook"
                    m4b_path = os.path.join(output_dir, safe_book + ".m4b")
                    build_m4b(ordered, meta, m4b_path, log=self._log)
                    self._log(f"  ✓ M4B: {os.path.basename(m4b_path)}")
                    # Clean up the per-chapter MP3s now folded into the M4B.
                    for _, p in ordered:
                        try:
                            if os.path.exists(p):
                                os.remove(p)
                        except OSError:
                            pass
                except Exception as e:
                    self._log(f"  ✗ M4B assembly failed: {e}")
                    self._log("  (Per-chapter MP3s were kept.)")

            self._log("\nAll done!")
            self._status_q(f"Done. {converted} chapter(s) converted.")
        finally:
            self._queue_call(self._conversion_finished)

    def _conversion_finished(self):
        self._running = False
        self._paused = False
        self._pause_event.set()
        self._cancel_unload_timer()
        self._convert_btn.configure(state="normal", text="Convert Selected")
        self._preview_btn.configure(state="normal", text="🔊 Preview")
        self._pause_btn.configure(state="disabled", text="Pause")
        self._progress.set(1)        # snap to full before hiding
        self._progress.grid_remove()

    # ------------------------------------------------------------------
    # Log helpers
    # ------------------------------------------------------------------

    def _log(self, msg: str):
        self._log_queue.put(("log", msg))

    def _log_clear(self):
        self._log_queue.put(("clear", ""))

    def _status_q(self, msg: str):
        self._log_queue.put(("status", msg))

    def _progress_q(self, title: str, msg: str):
        self._log_queue.put(("progress", (title, msg)))

    def _chapter_done(self, title: str):
        self._log_queue.put(("chapter_done", title))

    def _queue_call(self, fn):
        self._log_queue.put(("call", fn))

    def _render_status(self):
        """Aggregate status across all chapters converting in parallel."""
        done, total = self._done_count, self._total_count
        active = self._chapter_progress
        target = self._current_job_target()
        inflight = len(self._running_ids)            # registered chapters
        running = min(inflight, target)              # actively synthesizing
        parked = max(0, inflight - target)           # held back by a lowered count
        head = f"Converting — {done}/{total} done · {running} running"
        if parked:
            head += f" · {parked} paused (jobs={target})"
        parts = [head]
        if active:
            shown = ", ".join(f"{t} ({p})" for t, p in list(active.items())[:3])
            more = len(active) - 3
            if more > 0:
                shown += f", +{more} more"
            parts.append(shown)
        self._status_var.set("   |   ".join(parts))
        self._update_progress_bar()

    def _update_progress_bar(self):
        """Drive the determinate bar from real work: finished chapters plus the
        chunk-fraction of each in-flight chapter. Setting the value only repaints
        when it changes, so there's no per-frame redraw cost."""
        total = self._total_count
        if total <= 0:
            return
        # Each in-flight chapter contributes its "i/total chunks" fraction so the
        # bar advances smoothly between chapter completions.
        partial = 0.0
        for p in self._chapter_progress.values():
            m = re.search(r"(\d+)\s*/\s*(\d+)", p)
            if m:
                cur, tot = int(m.group(1)), int(m.group(2))
                if tot > 0:
                    partial += min(1.0, cur / tot)
        frac = (self._done_count + partial) / total
        self._progress.set(max(0.0, min(1.0, frac)))

    def _poll_log(self):
        try:
            while True:
                kind, val = self._log_queue.get_nowait()
                if kind == "log":
                    self._log_box.configure(state="normal")
                    self._log_box.insert("end", val + "\n")
                    self._log_box.see("end")
                    self._log_box.configure(state="disabled")
                elif kind == "clear":
                    self._log_box.configure(state="normal")
                    self._log_box.delete("1.0", "end")
                    self._log_box.configure(state="disabled")
                elif kind == "status":
                    self._status_var.set(val)
                elif kind == "progress":
                    # Per-chapter chunk progress; aggregated, never spams the log.
                    title, msg = val
                    short = (title[:24] + "…") if len(title) > 25 else title
                    self._chapter_progress[short] = msg.replace("Generating audio… ", "")
                    self._render_status()
                elif kind == "chapter_done":
                    short = (val[:24] + "…") if len(val) > 25 else val
                    self._chapter_progress.pop(short, None)
                    self._done_count += 1
                    self._render_status()
                elif kind == "call":
                    val()
        except queue.Empty:
            pass
        if not self._closing:
            self.after(100, self._poll_log)

    def _status(self, msg: str):
        self._status_var.set(msg)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    app = App()
    app.mainloop()
