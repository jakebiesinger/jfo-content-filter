"""Tests for AudioManifestScanner, Whisper JSON parsing, interval padding, Wwise XML, and --unpacked builds."""

import json
import math
from pathlib import Path

from jfo_filter.audio_dsp import TimeInterval
from jfo_filter.audio_pipeline import AudioManifest, build_wsources_xml, pad_and_merge_intervals
from jfo_filter.audio_scanner import AudioManifestScanner, WordTimestamp, parse_whisper_json
from jfo_filter.cli import main as cli_main
from jfo_filter.config import load_config
from jfo_filter.mod_builder import JFOModBuilder
from jfo_filter.ue4_locres import LocResEntry, LocResFile, LocResNamespace, LocResVersion
from jfo_filter.ue4_pak import PakReader
from jfo_filter.wwise_bnk import PcmAudio, build_minimal_bnk, encode_pcm_wem


def _make_scream_wem(sr: int = 16000, dur_s: float = 0.7) -> bytes:
    n = int(sr * dur_s)
    samples = []
    for i in range(n):
        t = i / float(sr)
        f0 = 620.0 + 50.0 * math.sin(2.0 * math.pi * 1.5 * t)
        rough = 1.0 + 0.55 * math.sin(2.0 * math.pi * 75.0 * t)
        sig = (
            0.35 * math.sin(2.0 * math.pi * f0 * t)
            + 0.45 * math.sin(2.0 * math.pi * 2.0 * f0 * t)
            + 0.40 * math.sin(2.0 * math.pi * 3.0 * f0 * t)
            + 0.28 * math.sin(2.0 * math.pi * 4.0 * f0 * t)
        )
        samples.append(max(-0.95, min(0.95, 0.32 * rough * sig)))
    return encode_pcm_wem(PcmAudio(sr, 1, 2, samples))


def _make_speech_wem(sr: int = 16000, dur_s: float = 0.8) -> bytes:
    n = int(sr * dur_s)
    samples = [
        0.25 * (0.6 + 0.4 * math.sin(2.0 * math.pi * 4.0 * i / sr)) * math.sin(2.0 * math.pi * 140.0 * i / sr)
        for i in range(n)
    ]
    return encode_pcm_wem(PcmAudio(sr, 1, 2, samples))


def test_parse_whisper_json():
    payload = {
        "text": "Damn that scrapper!",
        "segments": [
            {
                "start": 0.0,
                "end": 1.2,
                "words": [
                    {"word": " Damn", "start": 0.05, "end": 0.30},
                    {"word": " that", "start": 0.32, "end": 0.50},
                    {"word": " scrapper!", "start": 0.52, "end": 1.05},
                ],
            }
        ],
    }
    text, words = parse_whisper_json(payload)
    assert text == "Damn that scrapper!"
    assert len(words) == 3
    assert words[0] == WordTimestamp(word="Damn", start_s=0.05, end_s=0.30)


def test_pad_and_merge_intervals_clamps_and_merges():
    ivs = [
        TimeInterval(0.02, 0.20, "damn"),
        TimeInterval(0.24, 0.45, "hell"),
        TimeInterval(0.90, 0.99, "crap"),
    ]
    padded = pad_and_merge_intervals(ivs, padding_ms=35.0, duration_s=1.0)
    assert len(padded) == 2
    # First two overlap after 35ms padding (0.20+0.035=0.235 >= 0.24-0.035=0.205)
    assert padded[0].start_s == 0.0
    assert abs(padded[0].end_s - 0.485) < 1e-6
    assert "damn" in padded[0].label and "hell" in padded[0].label
    # Third clamped to clip duration 1.0
    assert abs(padded[1].start_s - 0.865) < 1e-6
    assert padded[1].end_s == 1.0


def test_build_wsources_xml(tmp_path: Path):
    wav = tmp_path / "voice_01.wav"
    wav.write_bytes(b"RIFF")
    xml = build_wsources_xml([wav], conversion_preset="Vorbis Quality High")
    assert 'ExternalSourcesList SchemaVersion="1"' in xml
    assert "voice_01.wav" in xml
    assert 'Conversion="Vorbis Quality High"' in xml


def test_audio_scanner_and_unpacked_build_end_to_end(tmp_path: Path):
    unpacked = tmp_path / "unpacked"
    loc_dir = unpacked / "SwGame" / "Content" / "Localization" / "Game" / "en"
    vo_dir = unpacked / "SwGame" / "Content" / "WwiseAudio" / "Windows"
    loc_dir.mkdir(parents=True)
    vo_dir.mkdir(parents=True)

    # Write a .locres file
    locres = LocResFile(
        version=LocResVersion.OPTIMIZED,
        namespaces=[
            LocResNamespace(
                name="Subtitles",
                name_hash=1,
                entries=[
                    LocResEntry("Subtitles", "K1", "Take shelter! Damn that storm!", 10, 20),
                ],
            )
        ],
    )
    locres.write_file(loc_dir / "Game.locres")

    # Write a .bnk containing 1 profane speech clip + 1 human scream clip
    bnk = build_minimal_bnk(
        {
            70001: _make_speech_wem(),
            70002: _make_scream_wem(),
        },
        bank_id=777,
    )
    bnk.write_file(vo_dir / "vo_imperial_trooper.bnk")

    cfg = load_config()
    cfg.profanity.preset = "strict"
    cfg.profanity.text_style = "star_wars"
    cfg.human_screams.enabled = True

    # Mock Whisper transcriber returning word timestamps for WEM 70001 only
    def fake_transcriber(_audio: PcmAudio, asset_path: str):
        if "70001" in asset_path:
            return (
                "Damn that scrapper",
                [
                    WordTimestamp("Damn", 0.15, 0.35),
                    WordTimestamp("that", 0.36, 0.48),
                    WordTimestamp("scrapper", 0.50, 0.75),
                ],
            )
        return ("", [])

    manifest_path = tmp_path / "audio_manifest.json"
    scanner = AudioManifestScanner(cfg, transcriber=fake_transcriber)
    summary = scanner.scan_unpacked_dir(unpacked, manifest_path)

    assert summary.clips_scanned == 2
    assert summary.profanity_clips_found == 1
    assert summary.scream_clips_found == 1

    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "70001" in manifest_data["profanity"]
    assert manifest_data["profanity"]["70001"][0]["word"] == "Damn"
    assert 70002 in manifest_data["human_scream_ids"]

    # Feed generated manifest directly into build_from_unpacked()
    cfg.tools.audio_manifest_path = str(manifest_path)
    out_dir = tmp_path / "dist"
    builder = JFOModBuilder(cfg, manifest=AudioManifest.from_file(manifest_path))
    report = builder.build_from_unpacked(unpacked, out_dir)

    assert report.subtitle_entries_modified == 1
    assert report.audio_assets_modified == 2
    assert report.output_pak is not None

    reader = PakReader(report.output_pak)
    patched_loc = LocResFile.from_bytes(
        reader.read_file("SwGame/Content/Localization/Game/en/Game.locres")
    )
    # "shelter" preserved via allowlist, "Damn" replaced with "Kriff"
    assert patched_loc.get("Subtitles", "K1") == "Take shelter! Kriff that storm!"

    # Also test CLI `scan-audio --unpacked --no-transcribe` + `build --unpacked`
    cli_manifest = tmp_path / "cli_manifest.json"
    rc_scan = cli_main(
        [
            "scan-audio",
            "--unpacked",
            str(unpacked),
            "--manifest-out",
            str(cli_manifest),
            "--no-transcribe",
            "--remove-human-screams",
        ]
    )
    assert rc_scan == 0
    assert 70002 in json.loads(cli_manifest.read_text(encoding="utf-8"))["human_scream_ids"]

    rc_build = cli_main(
        [
            "build",
            "--unpacked",
            str(unpacked),
            "--output",
            str(tmp_path / "cli_dist"),
            "--manifest",
            str(cli_manifest),
            "--audio-padding-ms",
            "40",
        ]
    )
    assert rc_build == 0
