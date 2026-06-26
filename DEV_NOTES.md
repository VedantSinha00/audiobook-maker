# Audiobook Maker — Dev Notes / Working Tracker

> Internal working doc. NOT the final documentation. We'll write the polished
> "under the hood" doc once the project is further along. This file just keeps
> track of: (a) what our app currently does, (b) what we learned from auditing
> two reference projects, (c) verbatim implementation details worth copying, and
> (d) the decided roadmap. Keep this updated as we go.

Last updated: 2026-06-26 (Tier 1 + Tier 2 + partial Tier 3 shipped & verified;
batches 1–8 done + UI redesign. Remaining: PDF/TXT input, batch queue,
pronunciation dict, editable chapter text, multi-speaker. App now runs fully
in-process on kokoro_onnx — no more kokoro_tts CLI subprocess.)

UI REDESIGN (2026-06-26): Replaced the flat top-to-bottom layout (settings
crammed into one frame with hardcoded padx offsets) with a sidebar layout
inspired by abogen. Structure: header bar (logo + title) / body = left
scrollable sidebar (FILES, VOICE, OUTPUT, OPTIONS sections via `_section()`
helper) + main area (Chapters panel with count + All/None, rows = checkbox +
right-aligned duration badge; Log panel below) / footer bar (status + thin
progress bar + Pause + prominent Convert button). Added a dark palette
(CLR_* constants) and SIDEBAR_W. `_build_ui` now delegates to `_build_header`/
`_build_body`(`_build_sidebar`+`_build_main`)/`_build_footer`. All widget attr
names kept identical so conversion/preview/config logic is unchanged. Verified:
compiles, loads 16 chapters, screenshot confirms layout, all buttons mapped.

VOICE PICKER (2026-06-26): Replaced the flat 25-item CTkOptionMenu (with a
"── Other voices ──" separator hack) with a custom selector button
(`_voice_btn`, shows "Name — group · ♀/♂ REGION ▾") that opens a searchable,
grouped popup (`_open_voice_picker` → CTkToplevel). Popup: search box filtering
by name; groups (★ Favourites first, then Female/Male · American/British) with
headers; rows show gender glyph (♀/♂) + name + region tag (US/UK — text, since
Tk/Windows can't render flag emoji); current voice highlighted in CLR_ACCENT;
selecting calls `_select_voice` which sets `_voice_var` + refreshes the button +
closes. Esc closes; grab_set makes it modal. Helpers added: `_VOICE_GROUPS`
(prefix→group/region/gender), `voice_display`/`voice_short_name`/`voice_meta`.
`_voice_var` still holds the same display string, so blend/convert/config logic
unchanged. VOICE_LABELS + `_on_voice_selected` now unused (left defined, harmless).
Verified: compiles, picker screenshot confirms grouped/searchable layout,
selector button reflects selection.

PREVIEW + VOICES + ENGINE-IMPORT FIX (2026-06-26):
1. Preview now SPEAKS TYPED TEXT. Added a "Preview text" entry
   (`_preview_text_var`); `_start_preview` uses it if non-empty, else first
   selected chapter, else fallback sentence. Blend box relabeled
   "Voice blend — formula (optional)"; if it contains non-formula text (no '*')
   the preview shows a helpful messagebox instead of failing silently. Preview
   failures now also pop a messagebox (was status-bar only).
2. Voice list trimmed to the 4 favourites only (removed OTHER_VOICES / the 20
   extra voices). VOICES = list(FAVOURITE_VOICES). Picker shows a single
   "Voices" header when there are no non-favourites. (Any of the engine's ~50
   voices is still reachable via a blend formula.)
3. ROOT-CAUSE FIX for the intermittent "function() argument 'code' must be code,
   not str" error: `from kokoro_onnx import Kokoro` was lazy inside get_engine()
   and could run first on a WORKER thread (preview/convert). That import pulls in
   asyncio→windows_events which does `class Popen(subprocess.Popen)`; importing
   from a non-main thread races and intermittently fails. FIX: import kokoro_onnx
   eagerly at module load (main thread) as `_Kokoro`; get_engine only constructs
   the model. Added `_warm_engine` background thread in __init__ to pre-build the
   model after the import. Removed sticky `_engine_error`. Verified: 3 consecutive
   GUI previews succeed with zero errors; trimmed picker screenshot confirmed.

VOICE DROPDOWN (2026-06-26): Per user request, reverted the popup picker to a
CTkOptionMenu dropdown. Pretty labels "♀ Name · REGION" via voice_menu_label();
VOICE_MENU_LABELS + _MENU_TO_DISPLAY/_DISPLAY_TO_MENU maps. _voice_choice_var
holds the pretty label, _voice_var holds the canonical display string.
_sync_voice_choice + _on_voice_choice replace the popup methods. Then styled the
open menu (dropdown_fg_color/hover/text/font) to match the dark theme.
DROPDOWN WIDTH: `_WideOptionMenu` subclass overrides `_open_dropdown_menu` to set
the menu's `min_character_width` from the button's pixel width (≈ px / (size*0.6)),
so the open list matches the box width. Shared `_dropdown()` helper used for all 3.

DRAGGABLE CHAPTERS (2026-06-26): chapters can now be reordered by dragging.
Rows are real cards (CLR_CARD_2) built by `_make_chapter_row`: [grip ⠿][num][
checkbox+title][duration]. Source of truth = `self._chapter_rows` (list of dicts
with title/text/var/row/num). Drag from grip/number/row bg (NOT the checkbox):
`_drag_start`/`_drag_motion`/`_drag_end`. Motion compares event.y_root to each
row's screen-space mid and reinserts in the list, then `_repack_rows` +
`_reindex_rows`. `_reindex_rows` renumbers the visible "N." labels AND rebuilds
`_chapters`/`_chapter_vars` from row order — so they stay index-aligned and the
conversion picks chapters in the new order. Verified: programmatic + simulated
mouse-drag reorder both update _chapters correctly and stay aligned with vars.
BINDING FIX: CTk widgets are composite, so plain .bind() on the wrapper never
fires for clicks — `_bind_drag()` binds press/move/release recursively onto the
underlying tk children. (grip stored in rec for visual feedback.)
DRAG ANIMATION POLISH (2026-06-26): pickup = accent-tinted bg (CLR_DRAG
#2b4a73) + 1px accent border + brightened grip + row.lift(); on each crossover
the displaced neighbour gets a `_flash_row` pulse; release runs `_fade_row`
(blends fg_color CLR_DRAG→CLR_CARD_2 over 5 frames @22ms) and clears the border.
Plus per-row hover highlight (CLR_ROW_HOVER #33353b, only when not dragging),
bound recursively. Verified: all state transitions + fade settle correctly.

PAUSE FREES CPU (2026-06-26): pause used to only gate STARTING a chapter, so
in-flight (and other parallel) chapters ran to completion = CPU stayed busy.
Fix: `convert_and_merge` takes `pause_wait`; it blocks between text chunks via
`App._pause_wait` (waits on _pause_event). Now pausing halts all synthesis
within ~1 chunk; resume continues from the next chunk. Verified: chunk count
stays flat while paused, grows after resume.

ADAPTIVE PARALLEL JOBS — INSTANT (2026-06-26): job count changeable mid-run and
now takes effect WITHIN ONE CHUNK (not at the chapter boundary). Pool sized to
MAX_JOBS. New model: every in-flight chapter registers in `_running_ids` (start
order) via `_job_register`/`_job_unregister`; between chunks `convert_and_merge`
calls `throttle_wait=lambda: app._throttle_wait(rid)` which blocks (parks) the
chapter if its rank in `_running_ids` >= live target — so only the first `target`
chapters synthesize; the rest park holding partial audio and auto-resume when a
slot frees or the target rises. `_on_jobs_changed` notify_all()s so raise/lower
is ~instant. Replaced the old block-before-start `_acquire/_release_job_slot`.
KEY ENABLER: SYNTH_CHUNK_CHARS dropped 1000→250 (a 1000-char create() is ~20s on
CPU and can't be interrupted; 250≈4-5s). This is what makes pause, model-unload,
AND job-lowering all responsive — they're all gated on reaching the between-chunk
checkpoint. Unload retry now loops until resumed (no 20s give-up). Status shows
"N running · M paused (jobs=T)". Verified: 4→2→4→1 parks/un-parks exactly, no
deadlock, all chapters stay in flight while parked.
NOTE: test gotcha — `_start_conversion` validates the epub path and pops an error
if missing; verification must call `_conversion_thread` directly with real state.

PAUSE UNLOADS MODEL TO FREE RAM (2026-06-26) — user-requested Option 2:
- On pause, after UNLOAD_GRACE_MS (5 s) of continuous pause, the ~325 MB model
  is dropped to free RAM; resume transparently reloads (~1-2 s). Quick
  pause/resume within the grace keeps it loaded (instant).
- Primitives: `_synth_active`/`_synth_lock` count threads inside create();
  `synth_create()` wraps every chunk call and holds the count; `unload_engine()`
  drops `_engine` ONLY if `_synth_active==0` (else returns False) + gc.collect()
  + SetProcessWorkingSetSize to return arenas to the OS; `get_engine()` reload is
  lock-guarded double-check so N waking workers reload exactly once.
- `convert_and_merge` re-fetches the engine per chunk (no cached local), so a
  mid-pause unload is reloaded on the worker's next chunk.
- GUI: `_schedule_unload`/`_cancel_unload_timer`/`_try_unload` (retries up to 8×
  @500ms while workers park). Cancelled on resume + on conversion finish.
- BUG FOUND + FIXED during verify: kokoro_onnx `self.voices` is a lazy NpzFile
  (one shared zip handle); concurrent `self.voices[name]` from parallel workers
  corrupts it → `BadZipFile: Overlapped entries`. Fix: `_resolve_voice_style`
  copies each voice's style array out of the NpzFile ONCE under a lock
  (`_voice_style_cache`), and synth_create passes the array — so workers never
  touch the shared handle concurrently. (This was a latent race in normal
  parallel conversion too, not just the unload path.)
- Added dependency: psutil (used only for verification, not at runtime).
- Verified: concurrent voice access no errors; 1 load / 1 reload under 4
  concurrent workers; unload refused while synth active; e2e GUI pause→unload
  (RSS 675MB→12MB) → resume→reload (442MB).

---

## 1. Our app today (`audiobook_maker.py`)

CustomTkinter GUI wrapping the **`kokoro_tts` CLI** (we shell out a subprocess
per chapter). Current capabilities:

- EPUB parse via `ebooklib` + BeautifulSoup; handles `_split_000`/`_split_001`
  stub/content pairs (we skip the stub, keep the content). Titles from TOC →
  heading → filename fallback.
- Chapter checkboxes (All/None), per-chapter duration estimate (words/150).
- Voice dropdown (favourites + others), **default = Isabella** (`bf_isabella`).
- **Parallel chapters** via `ThreadPoolExecutor` (UI "Parallel jobs" 1–8, default 3).
- **ONNX thread tuning**: each subprocess gets `OMP_NUM_THREADS` / `ORT_INTRA_OP_NUM_THREADS` = cores//jobs.
- **Pause/Resume** (threading.Event gate, between chapters).
- UTF-8 subprocess env (`PYTHONIOENCODING`/`PYTHONUTF8`) — fixed cp1252 crash.
- Progress-spinner filtering (regex `_PROGRESS_RE`) → live status bar, no log spam.
- Output: **per-chapter MP3** only. Merge step globs `chapter_dir/**/chunk_*.mp3`
  recursively, concats via ffmpeg with absolute forward-slashed paths.
- App icon (generated), robust close (`os._exit`, re-entry guarded), kill-all procs.

### Key architectural fact (drives the roadmap)
We use the **`kokoro_tts` CLI subprocess**. Both reference apps use the **`kokoro`
Python package (`KPipeline`) in-process**. That single difference is why they get
word-level timestamps, voice blending, and avoid reloading the 325 MB model per
chapter. Several Tier-2 features below REQUIRE switching to `KPipeline`.

Hardware note: user machine = 16 logical cores, **no NVIDIA GPU** (CPU-only).
ONNX providers available: Azure, CPU. So GPU features are N/A for now.

---

## 2. Reference projects audited

### santinic/audiblez (v0.4.9, branch `main`)
Closest to us; more mature. wxPython GUI. Uses `kokoro==0.9.4` `KPipeline`,
spaCy `xx_ent_wiki_sm` for sentence split, soundfile, ffmpeg. **Output: .m4b only**
(+ wav intermediates). Sequential (no parallelism). No text normalization.
No voice blending. No subtitles. No settings persistence. No MPS.

### denizsafak/abogen (branch `main`)
Most feature-rich. PyQt6 desktop + Flask web UI + CLI. Two TTS engines
(Kokoro + ONNX "Supertonic"). Headline features: **word-level subtitles +
karaoke**, **voice mixing**, **heuristic multi-speaker**, **heavy text
normalization**, **batch queue**, PDF/EPUB/TXT/MD input, m4b/mp3/opus/flac/wav,
Docker, Audiobookshelf push, Calibre import, 9 languages, GPU CUDA/ROCm/MPS.

---

## 3. Verbatim implementation reference (the important mechanisms)

### 3.1 M4B assembly (audiblez `core.py`) — HIGH PRIORITY for us

Sample rate constant: `sample_rate = 24000` (Kokoro native). Per chapter:
`np.concatenate(audio_segments)` → `soundfile.write(path, audio, 24000)`.

**Resume / skip-if-exists** (the cheap win):
```python
if Path(chapter_wav_path).exists():
    print(f'File for chapter {i} already exists. Skipping')
    stats.processed_chars += len(text)
    continue
```

**Chapter 1 intro card**: `text = f'{title} – {creator}.\n\n' + text`

**FFMETADATA chapter file** (`create_index_file`): probe each file's duration
with ffprobe, write cumulative ms offsets:
```python
def probe_duration(file_name):
    args = ['ffprobe','-i',file_name,'-show_entries','format=duration',
            '-v','quiet','-of','default=noprint_wrappers=1:nokey=1']
    return float(subprocess.run(args, capture_output=True, text=True, check=True).stdout.strip())

# chapters.txt:
f.write(f";FFMETADATA1\ntitle={title}\nartist={creator}\n\n")
start = 0
for i, c in enumerate(chapter_files):
    duration = probe_duration(c)
    end = start + int(duration * 1000)
    f.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start}\nEND={end}\ntitle=Chapter {i}\n\n")
    start = end
```
(NOTE: audiblez uses generic `Chapter {i}` titles starting at 0. WE can do
better — we already have real chapter titles; write `title={real_title}`.)

**Two-stage ffmpeg** (`concat_wavs_with_ffmpeg` then `create_m4b`):
```python
# stage 1: concat demuxer -> intermediate AAC
['ffmpeg','-y','-f','concat','-safe','0','-i', wav_list_txt,
 '-c:a','libfdk_aac','-b:a','192k', concat_file_path]   # .tmp.mp4
# wav_list_txt lines: file '<wav path>'

# stage 2: mux audio + chapters + cover -> .m4b
['ffmpeg','-y','-i', concat_file_path, '-i', chapters_txt_path,
 *cover_args,                       # -i cover -map 2:v -disposition:v attached_pic -c:v copy
 '-map','0:a','-c:a','aac','-b:a','64k',
 '-map_metadata','1','-f','mp4', final_filename]
```
Gotchas to AVOID when we copy this:
- `libfdk_aac` needs a non-stock ffmpeg build → use plain `aac` or our existing approach.
- Double AAC re-encode (192k→64k) is wasteful; we can single-pass.
- Windows espeak path bug in their code (literal glob not expanded) — not our concern unless we adopt KPipeline.

**Cover detection fallback chain** (`find_cover`): ITEM_COVER → OPF `cover`
metadata id → item id `'cover'` → any ITEM_IMAGE with "cover" in name. (We can
reuse this against the epub we already parse.)

### 3.2 Subtitles + karaoke (abogen `pyqt/conversion.py`) — needs KPipeline

Requires per-token timestamps which only `KPipeline` exposes, English only:
```python
for result in tts(text_segment, voice=loaded_voice, speed=self.speed,
                  split_pattern=active_split_pattern):
    # result.audio (np), result.graphemes (str), result.tokens (English only)
    # each tok: tok.text, tok.start_ts, tok.end_ts, tok.whitespace
```
Absolute timeline: `chunk_start = current_time`; token start = `chunk_start + (tok.start_ts or 0)`.

Non-English fallback = one FakeToken spanning the chunk:
```python
class FakeToken:
    def __init__(self, text, start, end):
        self.text=text; self.start_ts=start; self.end_ts=end; self.whitespace=""
tokens_list = [FakeToken(result.graphemes, 0, chunk_dur)]
```

Boundary rule in `_process_subtitle_tokens`:
`if (re.search(separator, token["text"]) and token["whitespace"]==" ") or word_count >= max_subtitle_words:`

Time formatters:
```python
# SRT  HH:MM:SS,mmm
return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
# ASS  H:MM:SS.cc  (centiseconds)
return f"{h:01d}:{m:02d}:{s:02d}.{cs:02d}"
```

Karaoke = ASS `{\kfNN}` per word (NN = centiseconds), effect field `karaoke`,
highlight color sweep via style `SecondaryColour=&H00808080` vs `PrimaryColour=&H00FFFFFF`.
```python
karaoke_text += f"{{\\kf{duration_cs}}}{t['text']}{t.get('whitespace','') or ''}"
# Dialogue: 0,{start},{end},Default,,{margin},{margin},0,{effect},{alignment_tag}{text}
```

Subtitle-fit speed correction (when squeezing audio into a fixed slot): either
regenerate TTS at `speed*factor`, OR ffmpeg `atempo` chained (atempo max 2.0/stage):
```python
num_stages = max(1, int(np.ceil(np.log(speed_factor)/np.log(2.0))))
tempo = speed_factor ** (1.0/num_stages)
filter_str = ",".join([f"atempo={tempo:.6f}"]*num_stages)
```

Subtitle modes: Disabled, Line, Sentence, Sentence + Comma, Sentence + Highlighting,
plus "N words" (1–10). Formats: srt, ass_wide, ass_narrow, ass_centered_wide, ass_centered_narrow.

### 3.3 Voice mixing (abogen `voice_formulas.py`) — needs KPipeline

Formula `voice1*w1 + voice2*w2`, weights normalized to sum 1.0, weighted sum of
embedding tensors loaded via `pipeline.load_single_voice(name)`:
```python
total_weight = sum(w for _, w in terms)
weighted_sum = None
for name, w in terms:
    nw = w / total_weight
    vt = pipeline.load_single_voice(name)
    weighted_sum = nw*vt if weighted_sum is None else weighted_sum + nw*vt
return weighted_sum.to("cpu")   # GPU disabled by them (split_with_sizes error)
```
Detection: a voice string is a formula iff `"*" in voice`. Cache by formula string.

### 3.4 Chunking notes
- audiblez: spaCy `xx_ent_wiki_sm` + `sentencizer`; non-English sentences >400 chars
  pre-split (`split_long_sentence`, split on last space before 400). English fed
  as-is, relying on Kokoro's `split_pattern=r'\n\n\n'` (rarely fires).
- abogen: regex split, abbreviation guard
  `\b(?:Mr|Mrs|Ms|Dr|Prof|Rev|Sr|Jr|St|Gen|Lt|Col|Sgt|Capt|Adm|Cmdr|vs|etc)\.$`,
  paragraph split `(?:\r?\n){2,}`, sentence split `(?<!\b[A-Z])[.!?][\s\n]+`.
  `Chunk` dataclass carries `speaker_id`/`voice`/`voice_formula` for per-speaker routing.

### 3.5 Text normalization (abogen) — engine-agnostic, quality win
`num2words` for numbers/currency/dates/Roman numerals; contraction/apostrophe
engine; abbreviations (St.→street); URLs. Word substitution `Word|Replacement`
(whole-word, optional case-insensitive), heteronym overrides. audiblez has NONE.

---

## 4. Constants cheat-sheet (both projects)
- Kokoro sample rate: **24000 Hz mono float32**. Model: `hexgrad/Kokoro-82M`.
- audiblez defaults: voice `af_sky`, speed 1.0, chars/sec ETA 500 (GPU)/50 (CPU),
  is_chapter min 100 chars, long-sentence split 400, m4b 64k aac.
- abogen: formats wav/mp3/opus/m4b/flac; m4b `aac -q:a 2 +faststart+use_metadata_tags`;
  default speaker "narrator"; chapter silence ~2.0s; Python >=3.10,<3.13; ffmpeg via `static_ffmpeg`.

---

## 5. Roadmap / decisions

Status legend: [ ] todo  [~] in progress  [x] done  [-] decided against

### Already shipped (this project so far)
- [x] Fix chapter list not showing (wraplength bug)
- [x] Robust window close (no skeleton)
- [x] Nicer app icon
- [x] Pause/Resume
- [x] Fix cp1252 UnicodeEncodeError (UTF-8 env)
- [x] Fix "no chunks produced" (recursive glob for chunk subfolders)
- [x] Default voice → Isabella (4th)
- [x] Filter progress-spinner log spam
- [x] Parallel chapters + ONNX thread tuning

### Candidate features (from audit) — to prioritize with user
Tier 1 (high value, works with current CLI-subprocess design): **ALL SHIPPED 2026-06-26**
- [x] **M4B output** with real chapter markers + cover + metadata (uses OUR titles).
      Impl: `load_epub_meta`, `_find_cover`, `_probe_duration`, `build_m4b`.
      UI "Output" dropdown (MP3 per-chapter | M4B single). Single ffmpeg pass,
      plain `aac` 128k + `+faststart`, cover as attached_pic, FFMETADATA chapters.
      Ordered assembly via `_chapter_outputs` slot map (parallel-safe).
      Verified: ffprobe shows correct chapter times/titles, cover stream, tags.
- [x] **Resume / skip-already-done** chapters. UI "Skip existing files" (default on).
      `_convert_one` checks `os.path.exists(output_file)` → records slot + skips TTS.
      Verified: convert_and_merge NOT called when file present; proceeds when absent.
- [x] **Audio preview / voice sample** button (🔊 Preview). Synthesizes first
      `PREVIEW_CHARS=400` of first selected chapter (or `PREVIEW_FALLBACK_TEXT`),
      plays via `ffplay -autoexit -nodisp`. Background thread; disabled during run.
      Verified: produces real mp3, ffplay invoked on existing file, state resets.
- [x] **Text normalization** pass. UI "Normalize text" (default on). Self-contained
      (no num2words dep). `normalize_text()`: currency ($→dollars/cents), percent,
      years (1995→"nineteen ninety-five"), cardinals, abbreviations (Dr/Mr/St/vs…),
      &→and. Skips >7-digit strings (phone/IDs). Applied in `_convert_one` + preview.
      Verified: 11 test cases all correct.

NOTE: For M4B mode the per-chapter MP3s are deleted after assembly, so resume only
helps M4B if a prior run died BEFORE the assembly step. MP3 mode resumes cleanly.

Tier 2:
- [x] **Migrate CLI subprocess → in-process engine** (Batch 5, 2026-06-26).
      DECISION: venv has `kokoro_onnx` (ONNX) but NOT the `kokoro` PyTorch pkg
      (no torch/spacy/misaki). Rather than install ~2GB torch (no faster on
      CPU-only HW), migrated to **kokoro_onnx in-process**. Shared singleton
      `get_engine()` loads model ONCE (1.2s), reused across all chapter threads
      (ONNX session.run is thread-safe). `convert_and_merge` now: chunk_text →
      engine.create() per chunk → np.concatenate → `_encode_audio` (ffmpeg pipe,
      f32le stdin → mp3/wav/flac/opus by extension). Voice→lang via prefix
      (a=en-us, b=en-gb). New sig: convert_and_merge(title, text, voice,
      voice_id, output_file, log, app, speed, cancel_check). `voice` can be a
      name OR a blended ndarray (for Batch 6). Removed subprocess/threads/glob.
      Verified: 4-ch parallel M4B in 76.5s, engine loaded once, mp3s cleaned up.
      CONSTRAINT: kokoro_onnx.create() returns audio only — NO per-token
      timestamps. So Batch 7 (word-level subtitles) can only do sentence/chunk
      timing on this path, not karaoke word-sync (that needs PyTorch KPipeline).
- [x] **Subtitles (.srt)** (Batch 7, 2026-06-26). Sentence-level (NOT word-level
      karaoke — ONNX has no token timestamps). When enabled, synthesize one
      sentence per chunk (chunk_text per_sentence=True), time each cue from its
      real audio duration (len(samples)/SAMPLE_RATE), accumulate. `_srt_time()`
      (HH:MM:SS,mmm w/ rounding-spill guard) + `write_srt()`. `convert_and_merge`
      gains `srt_path`; writes <chapter>.srt next to audio. UI "Subtitles (.srt)"
      (default off). Verified: 5 sentences→5 contiguous cues, last end == audio dur.
- [x] **Voice mixing/blending** (Batch 6, 2026-06-26). Formula
      "v1*w1 + v2*w2", validated against engine.get_voices(), weights
      normalized to 1.0, blend = Σ(wᵢ/Σw)·get_voice_style(nameᵢ) → (510,1,256)
      ndarray passed as `voice` to create(). `is_blend()`/`parse_blend_terms()`/
      `get_blended_voice()` (cached)/`resolve_voice()`. UI: "Voice blend" entry
      (overrides dropdown when non-empty); works in convert + preview. Verified:
      weighted-sum math exact, shape matches, caching, error cases, real synth.
- [ ] **Multi-speaker / per-character voices** (heuristic dialogue attribution)

Tier 3 (nice-to-have):
- [ ] PDF/TXT/Markdown input
- [x] **Multiple output formats** (Batch 8): m4b (single, default), mp3, wav,
      flac, opus per-chapter. `_encode_audio` picks codec by extension.
      Verified: all 4 per-chapter formats produce valid files.
- [ ] Batch queue of multiple books
- [x] **Settings persistence** (Batch 8): JSON at
      %APPDATA%/AudiobookMaker/settings.json. load/save (corruption-tolerant),
      `_apply_config()` on startup, `_gather_config()` saved on close. Persists
      output_dir/voice/format/jobs/skip/normalize/subtitles/blend.
      Verified: full round-trip restores every field.
- [ ] Custom pronunciation dictionary / word substitution
- [ ] Editable chapter text before synthesis

### Things we already do better than the references
- Split-chapter stub handling (audiblez treats each split file as separate chapter).
- Parallel chapter synthesis (neither reference parallelizes).
- Clean filtered progress log.

---

## 6. Open questions for user
- Pick Tier-1 build order (suggest: M4B + resume first, then preview, then normalization).
- Decide whether/when to take on the KPipeline migration (gateway to subtitles +
  voice mixing, plus a real speedup from not reloading the model per chapter).
