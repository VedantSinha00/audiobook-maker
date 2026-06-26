<div align="center">
  <img src="app_icon.png" width="96" alt="Audiobook Maker logo">
  <h1>Audiobook Maker</h1>
  <p><strong>Turn EPUB books into narrated audiobooks — locally, offline, on your own machine.</strong></p>
  <p>A desktop GUI on top of the <a href="https://github.com/thewh1teagle/kokoro-onnx">Kokoro</a> text-to-speech model.</p>
</div>

---

## What it does

Audiobook Maker reads an EPUB, lets you pick and reorder its chapters, and synthesizes them into audio using the Kokoro neural TTS model — entirely on your computer, no cloud, no API keys. It can produce a single **M4B audiobook** (with chapter markers, cover art and metadata) or per-chapter **MP3 / WAV / FLAC / OPUS** files, and optionally **subtitles**.

<div align="center">
  <img src="docs/screenshot.png" width="800" alt="Audiobook Maker screenshot">
</div>

## Features

- **EPUB parsing** with automatic chapter detection (handles split chapters, skips cover/TOC stubs) and real chapter titles from the table of contents.
- **Drag-to-reorder chapters** and per-chapter checkboxes — convert only what you want, in any order.
- **Output formats:** M4B (single audiobook with chapter markers + embedded cover + metadata), or per-chapter MP3 / WAV / FLAC / OPUS.
- **Voices:** a curated set of natural Kokoro voices (US/UK), with an optional **voice-blend** formula to mix two voices (e.g. `bf_isabella*0.6 + bf_emma*0.4`).
- **Voice preview:** type any sentence and hear it in the selected voice before committing to a full run.
- **Subtitles (.srt):** optional sentence-level subtitles timed to the audio.
- **Text normalization:** numbers, currency, percentages, years and common abbreviations are read naturally (e.g. `$1,250.50` → "one thousand two hundred fifty dollars and fifty cents").
- **Resume:** "Skip existing files" continues an interrupted run without redoing finished chapters.
- **Parallel conversion** with an **adjustable, live job count** — change how many chapters convert at once *during* a run; lowering it parks the extra chapters within a few seconds (CPU drops), raising it resumes them.
- **Pause that actually frees your machine:** pausing halts synthesis within ~one chunk (CPU goes idle), and after a few seconds of pause it **unloads the model to free RAM**, transparently reloading on resume.
- **Settings persistence:** your voice, format, folders and options are remembered between sessions.
- **Dark, modern UI** built with CustomTkinter.

## How it works

```
EPUB ──(ebooklib + BeautifulSoup)──► chapters & text
       │
       ├─ text normalization (optional)
       ▼
  Kokoro (kokoro-onnx, in-process, CPU) ──► audio chunks ──► per-chapter audio
       │
       └─ ffmpeg ──► MP3 / WAV / FLAC / OPUS, or assembled into an M4B
                     (chapter markers + cover art + metadata)
```

The Kokoro ONNX model is loaded **once** and shared across parallel chapter workers (ONNX inference is thread-safe). On a CPU-only machine, running a few chapters in parallel is the main speed lever.

> 📖 **Want the deep version?** [`docs/HOW_IT_WORKS.md`](docs/HOW_IT_WORKS.md) is a
> study write-up of the interesting engineering behind this app — the concurrency,
> the pause-frees-CPU-and-RAM design, the bugs we hit — framed as portable
> systems-thinking lessons.

## Requirements

- **Windows** (the launcher and a few Windows-specific touches are Windows-only; the core Python app is cross-platform).
- **Python 3.12**
- **[FFmpeg](https://ffmpeg.org/)** on your `PATH` (provides `ffmpeg`, `ffprobe`, and `ffplay` for preview).
- The **Kokoro model files** (not included in this repo — see setup):
  - `kokoro-v1.0.onnx` (~325 MB)
  - `voices-v1.0.bin` (~25 MB)

## Setup

```bash
# 1. Clone
git clone https://github.com/VedantSinha00/audiobook-maker.git
cd audiobook-maker

# 2. Create the virtual environment where the app expects it
python -m venv kokoro-tts/.venv

# 3. Install dependencies
kokoro-tts\.venv\Scripts\python -m pip install -r requirements.txt
```

**4. Download the Kokoro model files** into the `kokoro-tts/` folder
(from the [kokoro-onnx releases](https://github.com/thewh1teagle/kokoro-onnx/releases)):

- `kokoro-v1.0.onnx` → `kokoro-tts/kokoro-v1.0.onnx`
- `voices-v1.0.bin`  → `kokoro-tts/voices-v1.0.bin`

**5. Install FFmpeg** and make sure `ffmpeg`, `ffprobe` and `ffplay` are on your `PATH`.

## Running

Once set up, run it any of these ways:

- **Double-click `Launch Audiobook Maker.vbs`** (no console window), or
- Run directly: `kokoro-tts\.venv\Scripts\pythonw audiobook_maker.py`

### Optional: build a desktop `.exe`

A tiny launcher executable (with the app icon) can be built so you can keep a clean shortcut on your desktop:

```bash
kokoro-tts\.venv\Scripts\python -m pip install pyinstaller
cd launcher
..\kokoro-tts\.venv\Scripts\python -m PyInstaller --noconfirm --onefile --windowed ^
  --name "Audiobook Maker" --icon "..\app_icon.ico" launch.py
# copy launcher\dist\"Audiobook Maker.exe" to the project root
```

The launcher just starts the app using the project's venv; it must stay inside the project folder.

## Usage

1. **Browse** to an EPUB and an output folder.
2. Pick a **voice** (or enter a blend formula). Hit **🔊 Preview voice** to sample it.
3. Choose an **output format** and options (Skip existing / Normalize text / Subtitles).
4. **Drag chapters** to reorder, check the ones you want.
5. Click **Convert Selected**. Adjust **Parallel jobs** or **Pause** any time during the run.

## Tips

- **Parallel jobs:** more isn't always faster on a CPU — `3–4` is a good range. Lower it (or pause) when you need the machine for other work.
- **Resume:** keep "Skip existing files" on and the same output folder/format to continue an interrupted run. (Note: in M4B mode the per-chapter files are deleted after the final book is assembled, so resume only helps if you stopped before assembly — use a per-chapter format if you want bulletproof resume across sessions.)
- **No GPU?** That's fine — this runs on CPU. A machine with an NVIDIA GPU would be dramatically faster, and `kokoro-onnx` will use it automatically if available.

## Documentation

- **[`docs/HOW_IT_WORKS.md`](docs/HOW_IT_WORKS.md)** — a deep, conceptual study of
  the engineering behind the app (concurrency, the pause/memory design, the bugs
  and lessons). The "why" behind the code.
- **`DEV_NOTES.md`** — the build-history tracker: what was implemented and how.
- **This README** — setup and usage.

## Project layout

```
audiobook_maker.py          # the whole application (GUI + engine)
docs/HOW_IT_WORKS.md        # study doc — the engineering, explained
DEV_NOTES.md                # build-history tracker
launcher/                   # small launcher used to build the desktop .exe
app_icon.ico / app_icon.png # app logo
requirements.txt            # Python dependencies
Launch Audiobook Maker.vbs  # no-console launcher
kokoro-tts/                 # model files + venv live here (gitignored)
```

## Credits

- [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M) — the TTS model.
- [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx) — the ONNX runtime wrapper.
- [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter), [ebooklib](https://github.com/aerkalov/ebooklib), [FFmpeg](https://ffmpeg.org/).

## License

MIT — see [LICENSE](LICENSE).
