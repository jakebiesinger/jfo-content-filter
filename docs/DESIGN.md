# Star Wars Jedi: Fallen Order — Profanity Filter & Human Scream Removal Mod

## Technical Design Document

### 1. Overview & Goals

This project designs and implements a non-destructive, configurable content filter mod and mod-builder toolchain for **Star Wars Jedi: Fallen Order** (`SwGame`, Unreal Engine 4.21). It provides two independently toggleable capabilities:

1. **Profanity Filtering** — Filters profanity across subtitles, UI/databank text (`.locres`), and spoken voice lines (Wwise `.bnk`/`.wem`).
2. **Human Scream Removal** — Detects and removes/mutes human pain, combat, falling, and death screams from Wwise voice audio and optional closed-caption subtitle cues while preserving non-human sound effects, music, ambience, and normal speech.

Because *Star Wars Jedi: Fallen Order*'s game assets are proprietary and cannot be redistributed directly, the mod is delivered as an **automated local mod builder** (`jfo-filter`) that inspects the player's own game installation, applies all configured filters, generates a human-readable audit report, and packages a single drop-in Unreal Engine 4 patch archive (`zzz_JFOContentFilter_P.pak`) for `SwGame/Content/Paks/~mods/`.

---

### 2. Target Game Architecture (`SwGame` / UE 4.21)

| Subsystem | Game Implementation | Mod Strategy |
|---|---|---|
| **Engine** | Unreal Engine 4.21.2 (`SwGame`) | Standard UE4 `_P.pak` patch override in `SwGame/Content/Paks/~mods/` |
| **Archive Format** | UE4 `.pak` (v7/v8, magic `0x5A6F12E1`, Zlib/Oodle) | Pure-Python `.pak` reader/writer (v4/v7/v8) with automatic `repak` / `UnrealPak` fallback for Oodle-compressed vanilla paks |
| **Subtitles & UI Text** | Binary `.locres` (`SwGame/Content/Localization/Game/<locale>/Game.locres`, versions 0–3, default v2 `Optimized`) | Native binary parser & round-trip serializer preserving original `FTextKey` hashes and `SourceStringHash` values |
| **Voice & Combat Audio** | Audiokinetic Wwise SoundBanks (`.bnk`) & Wwise Encoded Media (`.wem`), language-split across `pakchunk` archives | Native `.bnk` (`BKHD`/`DIDX`/`DATA`) extractor & rebuilder + `.wem` codec bridge (`vgmstream-cli`/`ww2ogg`/`ffmpeg` + native PCM `.wem` emitter) |
| **Mod Loading** | UE4 mounts `_P.pak` files lexicographically after base chunks; `~mods/` has highest priority | Output `zzz_JFOContentFilter_P.pak` with mount point `../../../`; zero original files altered |

---

### 3. System Architecture

```mermaid
flowchart TD
    A["Game Installation\nSwGame/Content/Paks/*.pak"] --> B["UE4 Pak Scanner\n(Native Python + repak/UnrealPak)"]
    C["User Config (TOML)\nProfanity + Scream Settings"] --> D["Text & Caption Pipeline"]
    C --> E["Audio & Scream Pipeline"]

    B -->|".locres files"| D
    B -->|".bnk / .wem files"| E

    subgraph D ["Text & Subtitle Pipeline"]
        D1["UE4 .locres Binary Parser\n(v0/v1/v2/v3)"] --> D2["Rich-Text & Placeholder\nTokenizer"]
        D2 --> D3["Profanity Matcher\n(Allowlist + Inflection Aware)"]
        D3 --> D4["Scream Closed-Caption\nFilter (Optional)"]
        D4 --> D5["UE4 .locres Serializer\n(Hash-Preserving)"]
    end

    subgraph E ["Audio & Human Scream Pipeline"]
        E1["Wwise .bnk Parser\n(BKHD / DIDX / DATA)"] --> E2["WEM Decoder Bridge\n(Native PCM / vgmstream / ww2ogg)"]
        E2 --> E3["Profanity Audio Censor\n(Manifest Timestamps / STT)"]
        E2 --> E4["Human Scream Detector & Remover\n(Asset Rules + Acoustic DSP)"]
        E3 --> E5["DSP Processor\n(Silence / 1kHz Bleep / BD-1 Chirp)"]
        E4 --> E5
        E5 --> E6["WEM Encoder & .bnk Rebuilder\n(16-byte aligned DATA + DIDX)"]
    end

    D5 --> F["UE4 Mod Pak Packager\nzzz_JFOContentFilter_P.pak"]
    E6 --> F
    D5 --> G["Audit Report\n(HTML + JSON Diff)"]
    E6 --> G
    F --> H["SwGame/Content/Paks/~mods/"]
```

---

### 4. Profanity Filter Design

#### 4.1 Severity Presets
*Jedi: Fallen Order* is rated ESRB Teen and uses mild-to-moderate language (primarily `damn`, `hell`, `bastard`, `crap`, `ass`, `goddamn`, etc.). We support three tiers:
- **`mild`** — Moderate/strong profanity (`bastard`, `crap`, `ass`, `asshole`, `shit`, `fuck`, `bitch`, `goddamn`, `piss`, `bullshit`, etc.).
- **`strict`** — Everything in `mild` plus `damn`, `damned`, `dammit`, `hell`, `hellish`, `oh god`, `for god's sake`, `bloody hell`.
- **`custom`** — User-supplied word lists and regex overrides via TOML/JSON.

#### 4.2 False-Positive Prevention (Star Wars Domain Allowlist)
A naive substring filter breaks *Jedi: Fallen Order* dialogue immediately — Cal Kestis is literally a **Scrapper** on Bracca (`scrap`, `scrapper`, `scrapping` contain `crap`), and common Star Wars / English terms contain false-positive substrings (`assassin`, `shell`, `hello`, `helmet`, `passage`, `massive`, `compass`, `class`, `glass`, `grass`, `amass`, `bastion`, `damage`, `damask`).

Our engine enforces:
1. **Whole-word boundary matching** (`\b`) with explicit morphological/inflection rules rather than raw substring scanning.
2. **Protected allowlist** (configurable, pre-populated with Star Wars & English false positives).
3. **UE4 Rich-Text & Format Token Preservation** — Markup tags (`<Bold>`, `</>`, `<Speaker>`) and Unreal format placeholders (`{0}`, `{PlayerName}`, `\r\n`) are tokenized out before filtering and reassembled verbatim, guaranteeing subtitles never break layout or localization substitution.

#### 4.3 Replacement Styles
- **`asterisks`** — `damn` → `d***` (or full `****`, preserving first letter optionally)
- **`grawlix`** — `damn` → `$#@!`
- **`star_wars`** — In-universe Star Wars lore replacements preserving capitalization (`damn` → `kriff`, `hell` → `stang`, `bastard` → `sleemo`, `crap` → `poodoo`, `goddamn` → `dank farrik`, `shit` → `karabast`, `ass` → `shebs`, `bullshit` → `bantha poodoo`)
- **`redact`** — `[filtered]`
- **`remove`** — Removes the word and cleans up duplicate spaces/orphan punctuation

---

### 5. Human Scream Removal Design

Human screams in *Jedi: Fallen Order* occur during combat hits, lightsaber finishers, Stormtrooper/Scout Trooper/Purge Trooper/Nightbrother death and falling yells (e.g., Force-pushing troopers off cliffs), fire/shock hazards, and certain cutscenes.

Because JFO stores ~21,375 unnamed Wwise `.wem` audio clips across `.bnk` soundbanks and loose streams, a single-method approach is insufficient. Our design combines **three complementary layers**:

#### Layer 1: Manifest & Event-ID Matching
- Matches known human vocalization Wwise `.wem` IDs, `.bnk` names, and path/event patterns (e.g., `vo_trooper_*_death`, `vo_trooper_*_fall`, `vo_cal_*_pain_scream`, `vo_nightbrother_*_scream`) from `configs/scream_rules.json` or a user-supplied community ID manifest.
- Explicitly excludes non-human creature/droid banks (`bd1`, `oggdo`, `jotaz`, `nydak`, `k2so`, `probe_droid`, `music`, `ambience`, `lightsaber`) to prevent false positives on creature roars or lightsaber clashes.

#### Layer 2: Pure-Python Acoustic Human Scream Detector (DSP)
For unnamed `.wem` voice clips not listed in a manifest, the offline DSP classifier analyzes sliding 50 ms frames (25 ms hop) using psychoacoustic properties of human screams (informed by Arnal et al., *Current Biology* 2015 — "Human Screams Occupy a Privileged Niche in the Communication Soundscape"):

1. **Vocal Energy & Onset Gating** — Active frame RMS must exceed a configurable dBFS threshold (default `-24 dBFS`) and exhibit sustained vocal energy (`>= 200 ms`).
2. **Elevated Fundamental Frequency ($F_0$)** — Autocorrelation / normalized difference pitch estimator checks for voiced pitch elevated into the human scream register (`280 Hz – 1400 Hz`), well above typical conversational speech (`85 Hz – 250 Hz`).
3. **Acoustic Roughness (30–150 Hz Amplitude Modulation Energy)** — Extracts the Hilbert-like full-wave-rectified amplitude envelope and computes DFT power in the `30–150 Hz` roughness band relative to total envelope modulation power (`0–300 Hz`). Human screams exhibit strong nonlinear vocal-fold roughness in this band, whereas normal speech peaks at `3–8 Hz` (syllabic rate).
4. **High-Frequency Vocal Formant Ratio & Spectral Flatness** — Measures energy concentration in the `1.0–4.5 kHz` vocal scream formant band while rejecting broadband white-noise bursts (explosions, static, blaster fire) via Wiener spectral flatness (tonality check) and harmonic-to-noise periodicity.
5. **Composite Scream Score & Hysteresis Segmentation** — Combines normalized feature scores into a `[0, 1]` confidence per frame, merges contiguous scream intervals with configurable pre/post padding (default `60 ms`), and classifies the clip as:
   - **Full-clip scream** (scream covers `>= 55%` of voiced duration or clip length `<= 2.5 s` with peak scream score above threshold) → `mute_clip` or `attenuate_clip`
   - **Embedded scream segment** (short scream inside a longer cutscene/dialogue clip) → `duck_segments` (smooth cosine crossfade attenuation or muting over only the scream interval, leaving surrounding dialogue intact!)

#### Layer 3: Closed-Caption / Subtitle Scream Cue Filtering
When `remove_human_screams` is enabled, bracketed/parenthetical human scream captions in `.locres` (e.g., `[SCREAMS]`, `[SCREAMING IN PAIN]`, `[SHRIEKS]`, `(trooper screams)`) can optionally be stripped or replaced with a neutral cue (e.g., `[defeated]` or empty string) without touching non-human cues (`[BD-1 BEEPS]`, `[LIGHTSABER IGNITES]`).

---

### 6. Audio Censoring Modes (Profanity & Screams)

All audio edits apply smooth raised-cosine fade-in / fade-out ramps (default `15 ms`) at boundaries to eliminate DC clicks/pops:

| Mode | Use Case | Implementation |
|---|---|---|
| **`silence`** | Profanity or human screams | Smooth fade to `0.0` (exact same sample length preserved so Wwise playback timing & lip-sync never drift) |
| **`attenuate`** | Subtle human scream softening | Smooth gain reduction (default `-30 dB`) |
| **`bleep`** | Classic TV-style profanity censor | Synthesized sine wave (`1000 Hz`, `-14 dBFS`) with cosine fade envelope |
| **`bd1_chirp`** | Star Wars themed profanity censor | Synthesized two-tone frequency-swept BD-1 astromech droid chirp (`1400→2600 Hz` + harmonic) |

---

### 7. Binary Format Compliance

1. **UE4 `.locres`** (`src/jfo_filter/ue4_locres.py`):
   - Supports reading & writing Versions `0` (Legacy), `1` (Compact), `2` (Optimized — UE 4.21 default), and `3` (Optimized CityHash64 UTF-16).
   - Preserves exact entry ordering, string table reference counts, `FTextKey` hashes, and `SourceStringHash`.
2. **UE4 `.pak`** (`src/jfo_filter/ue4_pak.py`):
   - Reads v3, v4, v7, and v8a/v8b archives (uncompressed and Zlib; delegates Oodle-compressed archives automatically to `repak` or `UnrealPak` if present on `PATH` or configured).
   - Writes UE 4.21 compatible v7 (or v4) uncompressed/Zlib `.pak` archives with valid SHA-1 hashes for every entry and the index block, mount point `../../../`, and `_P.pak` patch naming.
3. **Wwise `.bnk` & `.wem`** (`src/jfo_filter/wwise_bnk.py`):
   - Parses chunk-framed SoundBanks (`BKHD`, `DIDX`, `DATA`, `HIRC`, `STID`, etc.).
   - Extracts embedded `.wem` payloads by numeric ShortID.
   - Rebuilds `DIDX` + 16-byte-aligned `DATA` chunks upon replacement while preserving all metadata/hierarchy chunks byte-for-byte.
   - Encodes censored PCM audio into valid Wwise-compatible RIFF/WAVE PCM `.wem` containers natively (or invokes Wwise CLI / Vorbis converter when configured).

---

### 8. Safety, Compatibility & Uninstall

- **Non-destructive**: Base game `.pak` files are opened strictly read-only. All mod output goes into a single file: `SwGame/Content/Paks/~mods/zzz_JFOContentFilter_P.pak`.
- **Reversible**: `jfo-filter uninstall --game-dir <path>` removes the generated `.pak` cleanly.
- **Auditable**: Every build writes `audit_report.json` and `audit_report.html` listing every modified subtitle key (before/after) and every modified/silenced audio ID (reason, confidence score, time intervals).
- **Mod Compatibility**: Compatible with texture, lightsaber, outfit, and gameplay mods unless another mod also replaces the same `Game.locres` or identical Wwise `.bnk` file.
