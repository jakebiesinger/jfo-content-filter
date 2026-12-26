"""Offline audio scanner that generates an editable `audio_manifest.json`.

Walks either an unpacked `SwGame/` directory or vanilla `.pak` archives, extracts
loose `.wem` files and `.bnk`-embedded `.wem` streams, and:
  1. Optionally transcribes each voice clip using local `whisper --word_timestamps True`
     (or a custom pluggable transcriber) to detect spoken profanity word windows.
  2. Optionally runs the psychoacoustic human scream detector (`detect_human_screams`)
     and asset-name rules to record human scream Wwise IDs and intervals.

The resulting JSON manifest can be reviewed or hand-edited before running
`jfo-filter build --manifest audio_manifest.json`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from jfo_filter.audio_dsp import detect_human_screams, write_wav
from jfo_filter.audio_pipeline import AudioFilterPipeline
from jfo_filter.config import FilterConfig
from jfo_filter.text_filter import SubtitleTextFilter
from jfo_filter.ue4_pak import PakReader, extract_file_with_fallback
from jfo_filter.wwise_bnk import PcmAudio, WwiseSoundBank


@dataclass
class WordTimestamp:
    word: str
    start_s: float
    end_s: float


TranscriberFn = Callable[[PcmAudio, str], tuple[str, list[WordTimestamp]]]


def parse_whisper_json(payload: dict[str, Any]) -> tuple[str, list[WordTimestamp]]:
    """Parse OpenAI Whisper CLI JSON output (`--word_timestamps True`) into words."""
    full_text = str(payload.get("text", "")).strip()
    words: list[WordTimestamp] = []
    for seg in payload.get("segments", []):
        for w in seg.get("words", []):
            raw_word = str(w.get("word", "")).strip()
            if not raw_word:
                continue
            words.append(
                WordTimestamp(
                    word=raw_word,
                    start_s=float(w.get("start", seg.get("start", 0.0))),
                    end_s=float(w.get("end", seg.get("end", 0.0))),
                )
            )
    return full_text, words


def make_whisper_cli_transcriber(
    whisper_exe: str,
    *,
    model: str = "base.en",
    language: str = "en",
) -> TranscriberFn:
    """Create a `TranscriberFn` backed by the local `whisper` CLI."""

    def _transcribe(audio: PcmAudio, _asset_path: str) -> tuple[str, list[WordTimestamp]]:
        with tempfile.TemporaryDirectory(prefix="jfo_whisper_") as tmp:
            tmp_dir = Path(tmp)
            wav_path = tmp_dir / "clip.wav"
            write_wav(wav_path, audio)
            subprocess.run(
                [
                    whisper_exe,
                    str(wav_path),
                    "--model",
                    model,
                    "--language",
                    language,
                    "--word_timestamps",
                    "True",
                    "--output_format",
                    "json",
                    "--output_dir",
                    str(tmp_dir),
                ],
                check=True,
                capture_output=True,
            )
            json_path = tmp_dir / "clip.json"
            data = json.loads(json_path.read_text(encoding="utf-8"))
            return parse_whisper_json(data)

    return _transcribe


@dataclass
class AudioScanSummary:
    clips_scanned: int = 0
    profanity_clips_found: int = 0
    scream_clips_found: int = 0
    manifest_path: str = ""
    warnings: list[str] = field(default_factory=list)


class AudioManifestScanner:
    """Scans `.wem` / `.bnk` assets and emits an editable `audio_manifest.json`."""

    def __init__(
        self,
        config: FilterConfig,
        *,
        transcriber: TranscriberFn | None = None,
        whisper_model: str = "base.en",
        enable_transcription: bool = True,
    ) -> None:
        self.config = config
        self.text_filter = SubtitleTextFilter(config)
        self.pipeline = AudioFilterPipeline(config)
        self.enable_transcription = enable_transcription

        if transcriber is not None:
            self.transcriber: TranscriberFn | None = transcriber
        elif enable_transcription and config.profanity.enabled:
            whisper_exe = config.tools.whisper_path or shutil.which("whisper") or ""
            self.transcriber = (
                make_whisper_cli_transcriber(whisper_exe, model=whisper_model)
                if whisper_exe
                else None
            )
        else:
            self.transcriber = None

    def _match_profane_words(self, words: list[WordTimestamp]) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        for wt in words:
            res = self.text_filter.filter_text(wt.word)
            if any(c.category == "profanity" for c in res.changes):
                hits.append(
                    {
                        "word": wt.word.strip(".,!?;:\"'()[]"),
                        "start_s": round(wt.start_s, 3),
                        "end_s": round(wt.end_s, 3),
                    }
                )
        return hits

    def _scan_single_wem(
        self,
        wem_bytes: bytes,
        *,
        wem_id: int | None,
        asset_path: str,
        profanity_map: dict[str, list[dict[str, Any]]],
        scream_ids: set[int],
        details: list[dict[str, Any]],
        summary: AudioScanSummary,
    ) -> None:
        summary.clips_scanned += 1
        try:
            audio = self.pipeline.codec.decode_wem(wem_bytes)
        except Exception as exc:
            summary.warnings.append(f"Skipped {asset_path}: {exc}")
            return

        prof_hits: list[dict[str, Any]] = []
        transcript = ""
        if self.transcriber is not None and self.config.profanity.enabled:
            try:
                transcript, words = self.transcriber(audio, asset_path)
                prof_hits = self._match_profane_words(words)
            except Exception as exc:
                summary.warnings.append(f"Transcription failed for {asset_path}: {exc}")

        scream_detected = False
        scream_score = 0.0
        scream_intervals: list[dict[str, Any]] = []
        if self.config.human_screams.enabled and self.pipeline.is_eligible_for_human_scream_scan(asset_path):
            if self.pipeline.matches_scream_asset_name(asset_path):
                scream_detected = True
                scream_score = 1.0
                scream_intervals = [
                    {"start_s": 0.0, "end_s": round(audio.duration_s, 3), "confidence": 1.0}
                ]
            elif self.config.human_screams.enable_acoustic_detection:
                det = detect_human_screams(
                    audio,
                    self.pipeline._acoustic_params,
                    strategy=self.config.human_screams.strategy,
                )
                scream_score = det.peak_score
                if det.is_scream_clip:
                    scream_detected = True
                    scream_intervals = [
                        {
                            "start_s": round(iv.start_s, 3),
                            "end_s": round(iv.end_s, 3),
                            "confidence": round(iv.confidence, 3),
                        }
                        for iv in det.intervals
                    ]

        if prof_hits and wem_id is not None:
            profanity_map[str(wem_id)] = prof_hits
            summary.profanity_clips_found += 1
        if scream_detected and wem_id is not None:
            scream_ids.add(wem_id)
            summary.scream_clips_found += 1

        if prof_hits or scream_detected:
            details.append(
                {
                    "wem_id": wem_id,
                    "asset_path": asset_path,
                    "duration_s": round(audio.duration_s, 3),
                    "transcript": transcript,
                    "profanity_hits": prof_hits,
                    "human_scream_detected": scream_detected,
                    "scream_score": round(scream_score, 4),
                    "scream_intervals": scream_intervals,
                }
            )

    def scan_unpacked_dir(
        self,
        unpacked_dir: str | Path,
        manifest_out: str | Path,
    ) -> AudioScanSummary:
        """Scan loose `.bnk` and `.wem` files in an unpacked game directory."""
        root = Path(unpacked_dir)
        summary = AudioScanSummary(manifest_path=str(Path(manifest_out).resolve()))
        if self.enable_transcription and self.config.profanity.enabled and self.transcriber is None:
            summary.warnings.append(
                "Local `whisper` CLI not found; profanity speech-to-text scanning was skipped "
                "(human scream acoustic scanning still ran)."
            )

        profanity_map: dict[str, list[dict[str, Any]]] = {}
        scream_ids: set[int] = set()
        details: list[dict[str, Any]] = []

        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            lower = rel.lower()
            if lower.endswith(".bnk"):
                if not self.pipeline.is_eligible_for_human_scream_scan(rel) and self.transcriber is None:
                    continue
                try:
                    bank = WwiseSoundBank.from_file(path)
                except Exception as exc:
                    summary.warnings.append(f"Unreadable .bnk {rel}: {exc}")
                    continue
                for wid in bank.wem_order:
                    self._scan_single_wem(
                        bank.embedded_wems[wid],
                        wem_id=wid,
                        asset_path=f"{rel}#{wid}.wem",
                        profanity_map=profanity_map,
                        scream_ids=scream_ids,
                        details=details,
                        summary=summary,
                    )
            elif lower.endswith(".wem"):
                wid = int(path.stem) if path.stem.isdigit() else None
                self._scan_single_wem(
                    path.read_bytes(),
                    wem_id=wid,
                    asset_path=rel,
                    profanity_map=profanity_map,
                    scream_ids=scream_ids,
                    details=details,
                    summary=summary,
                )

        self._write_manifest(manifest_out, profanity_map, scream_ids, details)
        return summary

    def scan_paks_dir(
        self,
        paks_dir: Path,
        manifest_out: str | Path,
    ) -> AudioScanSummary:
        """Scan `.bnk` and `.wem` files directly from vanilla `.pak` archives."""
        summary = AudioScanSummary(manifest_path=str(Path(manifest_out).resolve()))
        if self.enable_transcription and self.config.profanity.enabled and self.transcriber is None:
            summary.warnings.append(
                "Local `whisper` CLI not found; profanity speech-to-text scanning was skipped "
                "(human scream acoustic scanning still ran)."
            )

        own_name = f"{self.config.general.mod_name}.pak".lower()
        paks = sorted(
            (p for p in paks_dir.glob("*.pak") if p.is_file() and p.name.lower() != own_name),
            key=lambda p: (1 if p.name.lower().endswith("_p.pak") else 0, p.name.lower()),
        )
        vfs: dict[str, Path] = {}
        for pak in paks:
            try:
                for rel in PakReader(pak).list_files():
                    if rel.lower().endswith((".bnk", ".wem")):
                        vfs[rel] = pak
            except Exception as exc:
                summary.warnings.append(f"Skipped unreadable pak {pak.name}: {exc}")

        profanity_map: dict[str, list[dict[str, Any]]] = {}
        scream_ids: set[int] = set()
        details: list[dict[str, Any]] = []

        for rel in sorted(vfs):
            lower = rel.lower()
            if lower.endswith(".bnk") and not self.pipeline.is_eligible_for_human_scream_scan(rel) and self.transcriber is None:
                continue
            try:
                raw = extract_file_with_fallback(
                    vfs[rel],
                    rel,
                    repak_path=self.config.tools.repak_path,
                    unrealpak_path=self.config.tools.unrealpak_path,
                )
            except Exception as exc:
                summary.warnings.append(f"Failed to extract {rel}: {exc}")
                continue

            if lower.endswith(".bnk"):
                try:
                    bank = WwiseSoundBank.from_bytes(raw)
                except Exception as exc:
                    summary.warnings.append(f"Unreadable .bnk {rel}: {exc}")
                    continue
                for wid in bank.wem_order:
                    self._scan_single_wem(
                        bank.embedded_wems[wid],
                        wem_id=wid,
                        asset_path=f"{rel}#{wid}.wem",
                        profanity_map=profanity_map,
                        scream_ids=scream_ids,
                        details=details,
                        summary=summary,
                    )
            else:
                stem = Path(rel).stem
                wid = int(stem) if stem.isdigit() else None
                self._scan_single_wem(
                    raw,
                    wem_id=wid,
                    asset_path=rel,
                    profanity_map=profanity_map,
                    scream_ids=scream_ids,
                    details=details,
                    summary=summary,
                )

        self._write_manifest(manifest_out, profanity_map, scream_ids, details)
        return summary

    @staticmethod
    def _write_manifest(
        manifest_out: str | Path,
        profanity_map: dict[str, list[dict[str, Any]]],
        scream_ids: set[int],
        details: list[dict[str, Any]],
    ) -> None:
        out = Path(manifest_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": "1.0.0",
            "profanity": profanity_map,
            "human_scream_ids": sorted(scream_ids),
            "excluded_ids": [],
            "scan_details": details,
        }
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
