"""Audio filtering pipeline for Wwise `.bnk` SoundBanks and loose `.wem` voice files.

Handles both:
  1. Spoken profanity censoring (via manifest timestamps or external transcription)
  2. Human scream detection & removal (via asset/ID manifest rules AND acoustic DSP)

Supports native PCM `.wem` directly and bridges compressed Wwise Vorbis `.wem` files
through `vgmstream-cli` / `ww2ogg` + `revorb` + `ffmpeg` when available.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jfo_filter.audio_dsp import (
    TimeInterval,
    apply_audio_censor,
    create_silent_audio,
    detect_human_screams,
    read_wav,
    write_wav,
)
from jfo_filter.config import FilterConfig, load_scream_rules
from jfo_filter.wwise_bnk import (
    PcmAudio,
    WwiseSoundBank,
    decode_pcm_wem,
    encode_pcm_wem,
)


@dataclass
class AudioAuditRecord:
    asset_path: str
    wem_id: int | None
    reasons: list[str]
    action: str
    intervals: list[dict[str, Any]] = field(default_factory=list)
    scream_score: float = 0.0


@dataclass
class AudioManifest:
    """User or community-supplied mapping of Wwise `.wem` IDs to profanity timestamps & scream IDs."""

    profanity_intervals: dict[int, list[TimeInterval]] = field(default_factory=dict)
    known_human_scream_ids: set[int] = field(default_factory=set)
    excluded_ids: set[int] = field(default_factory=set)

    @classmethod
    def from_file(cls, path: str | Path) -> "AudioManifest":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        prof: dict[int, list[TimeInterval]] = {}
        for raw_id, items in data.get("profanity", {}).items():
            wid = int(raw_id)
            prof[wid] = [
                TimeInterval(
                    start_s=float(it["start_s"]),
                    end_s=float(it["end_s"]),
                    label=str(it.get("word", "profanity")),
                    confidence=1.0,
                )
                for it in items
            ]
        screams = {int(x) for x in data.get("human_scream_ids", [])}
        excluded = {int(x) for x in data.get("excluded_ids", [])}
        return cls(profanity_intervals=prof, known_human_scream_ids=screams, excluded_ids=excluded)


def build_wsources_xml(wav_paths: list[Path], conversion_preset: str = "Vorbis Quality High") -> str:
    """Build an Audiokinetic Wwise `.wsources` batch XML for `WwiseConsole convert-external-source`."""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ExternalSourcesList SchemaVersion="1" Root="">',
    ]
    for p in wav_paths:
        safe_path = str(p.resolve()).replace("&", "&amp;").replace('"', "&quot;")
        safe_conv = conversion_preset.replace("&", "&amp;").replace('"', "&quot;")
        lines.append(f'  <Source Path="{safe_path}" Conversion="{safe_conv}" />')
    lines.append("</ExternalSourcesList>")
    return "\n".join(lines) + "\n"


def pad_and_merge_intervals(
    intervals: list[TimeInterval],
    *,
    padding_ms: float,
    duration_s: float,
) -> list[TimeInterval]:
    """Expand intervals by `padding_ms` on both ends (clamped to clip duration) and merge overlaps."""
    if not intervals:
        return []
    pad_s = max(0.0, padding_ms) / 1000.0
    expanded = sorted(
        (
            TimeInterval(
                start_s=max(0.0, iv.start_s - pad_s),
                end_s=min(duration_s, iv.end_s + pad_s),
                label=iv.label,
                confidence=iv.confidence,
            )
            for iv in intervals
        ),
        key=lambda x: x.start_s,
    )
    merged: list[TimeInterval] = [expanded[0]]
    for iv in expanded[1:]:
        prev = merged[-1]
        if iv.start_s <= prev.end_s:
            prev.end_s = max(prev.end_s, iv.end_s)
            if iv.label and iv.label not in prev.label:
                prev.label = f"{prev.label},{iv.label}" if prev.label else iv.label
            prev.confidence = max(prev.confidence, iv.confidence)
        else:
            merged.append(iv)
    return merged


class AudioCodecBridge:
    """Decodes `.wem` to `PcmAudio` and re-encodes to Wwise-compatible `.wem`."""

    def __init__(self, config: FilterConfig) -> None:
        self.vgmstream = config.tools.vgmstream_path or shutil.which("vgmstream-cli") or ""
        self.ww2ogg = config.tools.ww2ogg_path or shutil.which("ww2ogg") or ""
        self.revorb = config.tools.revorb_path or shutil.which("revorb") or ""
        self.ffmpeg = config.tools.ffmpeg_path or shutil.which("ffmpeg") or ""
        self.wwise_cli = (
            config.tools.wwise_cli_path
            or shutil.which("WwiseConsole")
            or shutil.which("WwiseConsole.exe")
            or ""
        )
        self.wwise_project = config.tools.wwise_project_path
        self.wwise_conversion_preset = config.tools.wwise_conversion_preset

    def decode_wem(self, wem_bytes: bytes) -> PcmAudio:
        try:
            return decode_pcm_wem(wem_bytes)
        except NotImplementedError:
            pass

        with tempfile.TemporaryDirectory(prefix="jfo_wem_dec_") as tmp:
            tmp_dir = Path(tmp)
            in_wem = tmp_dir / "input.wem"
            out_wav = tmp_dir / "output.wav"
            in_wem.write_bytes(wem_bytes)

            if self.vgmstream:
                subprocess.run(
                    [self.vgmstream, "-o", str(out_wav), str(in_wem)],
                    check=True,
                    capture_output=True,
                )
                return read_wav(out_wav)

            if self.ww2ogg and self.ffmpeg:
                ogg_path = tmp_dir / "input.ogg"
                subprocess.run(
                    [self.ww2ogg, str(in_wem), "-o", str(ogg_path)],
                    check=True,
                    capture_output=True,
                )
                if self.revorb:
                    subprocess.run([self.revorb, str(ogg_path)], check=True, capture_output=True)
                subprocess.run(
                    [self.ffmpeg, "-y", "-i", str(ogg_path), "-acodec", "pcm_s16le", str(out_wav)],
                    check=True,
                    capture_output=True,
                )
                return read_wav(out_wav)

            raise RuntimeError(
                "Compressed Wwise .wem encountered, but neither `vgmstream-cli` nor "
                "`ww2ogg` + `ffmpeg` is available on PATH or configured in [tools]."
            )

    def encode_wem(self, audio: PcmAudio) -> bytes:
        """Encode `PcmAudio` to `.wem`.

        Uses Audiokinetic `WwiseConsole convert-external-source` (Vorbis `.wem`) when
        both `wwise_cli_path` and `wwise_project_path` are configured; otherwise emits
        a zero-dependency Wwise-native 16-bit PCM `.wem`.
        """
        if self.wwise_cli and self.wwise_project and Path(self.wwise_project).is_file():
            with tempfile.TemporaryDirectory(prefix="jfo_wem_enc_") as tmp:
                tmp_dir = Path(tmp)
                in_wav = tmp_dir / "patched.wav"
                wsources = tmp_dir / "convert.wsources"
                out_dir = tmp_dir / "out"
                out_dir.mkdir()

                write_wav(in_wav, audio)
                wsources.write_text(
                    build_wsources_xml([in_wav], self.wwise_conversion_preset),
                    encoding="utf-8",
                )
                subprocess.run(
                    [
                        self.wwise_cli,
                        "convert-external-source",
                        str(self.wwise_project),
                        "--source-file",
                        str(wsources),
                        "--output",
                        str(out_dir),
                        "--platform",
                        "Windows",
                    ],
                    check=True,
                    capture_output=True,
                )
                wems = list(out_dir.rglob("*.wem"))
                if wems:
                    return wems[0].read_bytes()

        # Zero-dependency fallback: Wwise-compatible 16-bit PCM .wem
        return encode_pcm_wem(audio)


class AudioFilterPipeline:
    """Applies profanity censoring and human scream removal to `.wem` and `.bnk` assets."""

    def __init__(
        self,
        config: FilterConfig,
        manifest: AudioManifest | None = None,
        scream_rules: dict[str, Any] | None = None,
    ) -> None:
        self.config = config
        self.manifest = manifest or self._load_manifest_from_config(config)
        self.scream_rules = scream_rules or load_scream_rules(config.configs_dir)
        self.codec = AudioCodecBridge(config)

        self._non_human_exclude = [
            p.lower() for p in self.scream_rules.get("non_human_bank_exclude_patterns", [])
        ]
        self._human_include = [
            p.lower() for p in self.scream_rules.get("human_bank_include_patterns", [])
        ]
        self._scream_name_regexes = [
            re.compile(p) for p in self.scream_rules.get("scream_asset_name_patterns", [])
        ]
        self._acoustic_params = self.scream_rules.get("acoustic_presets", {}).get(
            config.human_screams.sensitivity,
            self.scream_rules.get("acoustic_presets", {}).get("balanced", {}),
        )

    @staticmethod
    def _load_manifest_from_config(config: FilterConfig) -> AudioManifest:
        if config.tools.audio_manifest_path:
            p = Path(config.tools.audio_manifest_path)
            if p.is_file():
                return AudioManifest.from_file(p)
        return AudioManifest()

    def is_eligible_for_human_scream_scan(self, asset_path: str) -> bool:
        """Check whether an audio bank/asset path represents human audio vs non-human SFX/creatures."""
        lower = asset_path.lower().replace("\\", "/")
        if self.config.human_screams.exclude_non_human_banks:
            if any(pat in lower for pat in self._non_human_exclude):
                return False
        # Allow if it matches human voice patterns OR is an unnamed numeric .wem in WwiseAudio
        stem = Path(lower).stem
        if stem.isdigit():
            return True
        if any(pat in lower for pat in self._human_include):
            return True
        return "wwiseaudio" in lower or "soundbank" in lower or "vo" in lower

    def matches_scream_asset_name(self, asset_path: str) -> bool:
        return any(rx.search(asset_path) for rx in self._scream_name_regexes)

    def process_wem_bytes(
        self,
        wem_bytes: bytes,
        *,
        asset_path: str,
        wem_id: int | None = None,
    ) -> tuple[bytes, AudioAuditRecord | None]:
        """Process a single `.wem` payload; returns `(possibly_modified_bytes, audit_record)`."""
        if wem_id is not None and wem_id in self.manifest.excluded_ids:
            return wem_bytes, None

        prof_intervals: list[TimeInterval] = []
        if self.config.profanity.enabled and wem_id is not None:
            prof_intervals = list(self.manifest.profanity_intervals.get(wem_id, []))

        known_scream = False
        if self.config.human_screams.enabled:
            if wem_id is not None and wem_id in self.manifest.known_human_scream_ids:
                known_scream = True
            elif self.matches_scream_asset_name(asset_path) and self.is_eligible_for_human_scream_scan(asset_path):
                known_scream = True

        should_run_acoustic = (
            self.config.human_screams.enabled
            and self.config.human_screams.enable_acoustic_detection
            and not known_scream
            and self.is_eligible_for_human_scream_scan(asset_path)
        )

        if not prof_intervals and not known_scream and not should_run_acoustic:
            return wem_bytes, None

        audio = self.codec.decode_wem(wem_bytes)
        reasons: list[str] = []
        recorded_intervals: list[dict[str, Any]] = []
        action_taken = "none"
        scream_score = 0.0

        # 1. Human Scream Removal
        if known_scream:
            reasons.append("human_scream_manifest_or_name")
            scream_score = 1.0
            if self.config.human_screams.strategy == "attenuate_clip":
                audio = apply_audio_censor(
                    audio,
                    [TimeInterval(0.0, audio.duration_s, "human_scream", 1.0)],
                    mode="attenuate",
                    attenuation_db=self.config.human_screams.attenuation_db,
                    fade_ms=self.config.human_screams.fade_ms,
                )
                action_taken = "attenuate_clip"
            else:
                audio = create_silent_audio(audio.sample_rate, audio.channels, audio.duration_s)
                action_taken = "mute_clip"
            recorded_intervals.append(
                {"start_s": 0.0, "end_s": round(audio.duration_s, 3), "label": "human_scream"}
            )
        elif should_run_acoustic:
            det = detect_human_screams(
                audio,
                self._acoustic_params,
                strategy=self.config.human_screams.strategy,
            )
            scream_score = det.peak_score
            if det.is_scream_clip:
                reasons.append("human_scream_acoustic_dsp")
                action_taken = det.recommended_action
                if det.recommended_action == "mute_clip":
                    audio = create_silent_audio(audio.sample_rate, audio.channels, audio.duration_s)
                elif det.recommended_action == "attenuate_clip":
                    audio = apply_audio_censor(
                        audio,
                        [TimeInterval(0.0, audio.duration_s, "human_scream", det.peak_score)],
                        mode="attenuate",
                        attenuation_db=self.config.human_screams.attenuation_db,
                        fade_ms=self.config.human_screams.fade_ms,
                    )
                else:
                    # Surgical segment muting/attenuation preserving surrounding dialogue
                    audio = apply_audio_censor(
                        audio,
                        det.intervals,
                        mode="silence",
                        fade_ms=self.config.human_screams.fade_ms,
                    )
                for iv in det.intervals:
                    recorded_intervals.append(
                        {
                            "start_s": round(iv.start_s, 3),
                            "end_s": round(iv.end_s, 3),
                            "label": iv.label,
                            "confidence": round(iv.confidence, 3),
                        }
                    )

        # 2. Spoken Profanity Censoring (skip if clip already fully muted)
        if prof_intervals and action_taken != "mute_clip":
            padded_prof = pad_and_merge_intervals(
                prof_intervals,
                padding_ms=self.config.profanity.audio_padding_ms,
                duration_s=audio.duration_s,
            )
            reasons.append("profanity_timestamp")
            audio = apply_audio_censor(
                audio,
                padded_prof,
                mode=self.config.profanity.audio_mode,
                bleep_frequency_hz=self.config.profanity.bleep_frequency_hz,
                bleep_db=self.config.profanity.bleep_db,
                attenuation_db=self.config.human_screams.attenuation_db,
                fade_ms=self.config.profanity.fade_ms,
            )
            action_taken = (
                f"{action_taken}+{self.config.profanity.audio_mode}"
                if action_taken != "none"
                else self.config.profanity.audio_mode
            )
            for iv in padded_prof:
                recorded_intervals.append(
                    {
                        "start_s": round(iv.start_s, 3),
                        "end_s": round(iv.end_s, 3),
                        "label": iv.label or "profanity",
                    }
                )

        if not reasons:
            return wem_bytes, None

        encoded = self.codec.encode_wem(audio)
        audit = AudioAuditRecord(
            asset_path=asset_path,
            wem_id=wem_id,
            reasons=reasons,
            action=action_taken,
            intervals=recorded_intervals,
            scream_score=scream_score,
        )
        return encoded, audit

    def process_bnk_bytes(
        self, bnk_bytes: bytes, *, asset_path: str
    ) -> tuple[bytes, list[AudioAuditRecord]]:
        """Process all embedded `.wem` entries in a Wwise `.bnk` SoundBank."""
        bank = WwiseSoundBank.from_bytes(bnk_bytes)
        audits: list[AudioAuditRecord] = []
        changed = False

        for wem_id in bank.wem_order:
            orig_wem = bank.embedded_wems[wem_id]
            new_wem, record = self.process_wem_bytes(
                orig_wem,
                asset_path=f"{asset_path}#{wem_id}.wem",
                wem_id=wem_id,
            )
            if record is not None:
                bank.replace_wem(wem_id, new_wem)
                audits.append(record)
                changed = True

        if not changed:
            return bnk_bytes, []
        return bank.to_bytes(), audits
