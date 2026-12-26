# Star Wars Jedi: Fallen Order — Profanity Filter & Human Scream Removal Mod

A non-destructive, configurable content filter mod and mod-builder toolchain for **Star Wars Jedi: Fallen Order** (Unreal Engine 4.21 / `SwGame`).

It builds a single drop-in Unreal Engine 4 patch archive (`zzz_JFOContentFilter_P.pak`) for `SwGame/Content/Paks/~mods/` with zero modification to original game files.

## Features

- **Subtitle & UI Profanity Filtering (`.locres`)**
  - Native binary reader & writer for UE4 `.locres` (versions 0, 1, 2, 3) preserving all original `FTextKey` and `SourceStringHash` values.
  - Preserves UE4 rich-text markup (`<Bold>`, `</>`) and format placeholders (`{0}`, `{Speaker}`).
  - Curated **Star Wars domain allowlist** so words like `Scrapper`, `assassin`, `helmet`, `cockpit`, and `passage` are never falsely censored.
  - Five replacement styles: `star_wars` (lore-friendly: `damn` → `kriff`, `hell` → `Chaos`, `bastard` → `sleemo`, `crap` → `poodoo`), `asterisks`, `grawlix`, `redact`, and `remove`.
- **Human Scream Removal (`--remove-human-screams`)**
  - **Manifest & Asset-Name Filtering**: Targets human vocalization banks/events (Stormtroopers, Scout Troopers, Purge Troopers, Nightbrothers, Haxion Brood, Cal Kestis) while excluding creatures, droids (`BD-1`), music, ambience, and lightsabers.
  - **Acoustic Human Scream Detector (Pure-Python DSP)**: Analyzes unnamed Wwise `.wem` voice clips using vocal pitch ($F_0$), 30–150 Hz amplitude modulation roughness, 1–4.5 kHz formant energy, and Wiener spectral flatness to detect and remove human death/falling/pain screams — either muting dedicated scream cues (`mute_clip`) or surgically ducking scream intervals inside longer dialogue clips (`duck_segments`).
  - **Closed-Caption Scream Cue Filtering**: Strips bracketed human scream cues (e.g., `[SCREAMS]`, `(trooper screams in pain)`) while preserving non-human captions (`[BD-1 BEEPS]`, `[OGGDO ROARS]`).
- **Spoken Profanity Audio Censoring (Wwise `.bnk` / `.wem`)**
  - Native Wwise `.bnk` (`BKHD` / `DIDX` / `DATA`) parser & 16-byte-aligned rebuilder plus native PCM `.wem` encoder.
  - Supports `silence`, `attenuate`, classic 1 kHz `bleep`, and synthesized **BD-1 droid chirp** (`bd1_chirp`) with smooth raised-cosine crossfades.
- **Audit Reports & Clean Install/Uninstall**
  - Generates `audit_report.html` and `audit_report.json` showing every modified subtitle and audio clip before/after.
  - Zero third-party Python dependencies (standard library only on Python 3.11+).

## Quick Start

```bash
# Install locally in editable mode
pip install -e . --no-build-isolation

# 1. Preview what will be filtered (dry-run audit report only)
jfo-filter build --game-dir "/path/to/Jedi Fallen Order" --output ./dist --dry-run

# 2. (Optional) Scan voice audio with local Whisper + scream DSP to generate an editable manifest
jfo-filter scan-audio \
  --game-dir "/path/to/Jedi Fallen Order" \
  --manifest-out ./dist/audio_manifest.json

# 3. Build & install with Star Wars lore replacements + human scream removal
jfo-filter build \
  --game-dir "/path/to/Jedi Fallen Order" \
  --output ./dist \
  --manifest ./dist/audio_manifest.json \
  --preset strict \
  --style star_wars \
  --audio-padding-ms 35 \
  --remove-human-screams \
  --scream-strategy mute_clip \
  --install

# Or build directly from an FModel / repak unpacked SwGame/ folder:
jfo-filter build --unpacked ./unpacked --output ./dist --style star_wars --remove-human-screams

# 4. Uninstall cleanly at any time
jfo-filter uninstall --game-dir "/path/to/Jedi Fallen Order"
```

## Testing Individual Components

```bash
# Test subtitle + scream-caption filtering on a sample line
jfo-filter filter-text "<Speaker>Trooper:</> What the hell?! [SCREAMS IN PAIN] Damn scrapper!" --style star_wars --remove-human-screams

# Test acoustic human scream detection & removal on any 16-bit WAV file
jfo-filter detect-screams ./sample_voice.wav --output ./cleaned.wav --scream-sensitivity balanced
```

## Optional External Tools for Vanilla Game Extraction & Audio

Vanilla *Jedi: Fallen Order* base `.pak` files and Wwise voice banks may use Oodle compression and Wwise Vorbis `.wem` streams. If your game install uses them, place these tools on your `PATH` (or configure their paths in `configs/default_config.toml`):
- [`repak`](https://github.com/trumank/repak), [FModel](https://fmodel.app/), or UE 4.21 `UnrealPak` — for extracting Oodle-compressed vanilla `.pak` archives (or pass `--unpacked`)
- [`vgmstream-cli`](https://github.com/vgmstream/vgmstream) (or `ww2ogg` + `revorb` + `ffmpeg`) — for decoding Wwise Vorbis `.wem` audio
- `whisper` (OpenAI Whisper CLI) — for `scan-audio` word-level spoken profanity timestamp discovery
- Audiokinetic `WwiseConsole` (`--wwise-project`) — optional Wwise Vorbis `.wem` re-encoding (otherwise `jfo-filter` emits Wwise-native 16-bit PCM `.wem` automatically with zero external tools)

Output mod `.pak` archives and censored PCM `.wem` files are written natively by `jfo-filter` with no external tools required.

See [`docs/DESIGN.md`](docs/DESIGN.md) for the full technical architecture and binary format specifications.
