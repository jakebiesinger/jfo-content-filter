"""Command-line interface for the Jedi: Fallen Order Profanity & Human Scream Filter Mod."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from jfo_filter.audio_dsp import (
    TimeInterval,
    apply_audio_censor,
    create_silent_audio,
    detect_human_screams,
    read_wav,
    write_wav,
)
from jfo_filter.audio_scanner import AudioManifestScanner
from jfo_filter.config import load_config, load_scream_rules
from jfo_filter.mod_builder import JFOModBuilder, resolve_paks_dir
from jfo_filter.text_filter import SubtitleTextFilter
from jfo_filter.ue4_locres import LocResFile
from jfo_filter.ue4_pak import PakReader


def _apply_cli_overrides(cfg, args: argparse.Namespace) -> None:
    if getattr(args, "preset", None):
        cfg.profanity.preset = args.preset
    if getattr(args, "style", None):
        cfg.profanity.text_style = args.style
    if getattr(args, "audio_mode", None):
        cfg.profanity.audio_mode = args.audio_mode
    if getattr(args, "audio_padding_ms", None) is not None:
        cfg.profanity.audio_padding_ms = args.audio_padding_ms
    if getattr(args, "no_profanity", False):
        cfg.profanity.enabled = False
    if getattr(args, "remove_human_screams", None) is not None:
        cfg.human_screams.enabled = args.remove_human_screams
    if getattr(args, "scream_strategy", None):
        cfg.human_screams.strategy = args.scream_strategy
    if getattr(args, "scream_sensitivity", None):
        cfg.human_screams.sensitivity = args.scream_sensitivity
    if getattr(args, "manifest", None):
        cfg.tools.audio_manifest_path = str(args.manifest)
    if getattr(args, "wwise_project", None):
        cfg.tools.wwise_project_path = str(args.wwise_project)
    cfg.validate()


def _add_filter_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, default=None, help="Path to TOML config file")
    parser.add_argument("--preset", choices=["mild", "strict", "custom"], help="Profanity preset")
    parser.add_argument(
        "--style",
        choices=["asterisks", "grawlix", "star_wars", "redact", "remove"],
        help="Subtitle replacement style",
    )
    parser.add_argument(
        "--audio-mode",
        choices=["silence", "bleep", "bd1_chirp", "attenuate"],
        help="Audio censor mode for profanity",
    )
    parser.add_argument(
        "--audio-padding-ms",
        type=float,
        default=None,
        help="Pre/post padding in ms around spoken profanity word windows (default: 35)",
    )
    parser.add_argument("--no-profanity", action="store_true", help="Disable profanity filtering")
    scream_grp = parser.add_mutually_exclusive_group()
    scream_grp.add_argument(
        "--remove-human-screams",
        dest="remove_human_screams",
        action="store_true",
        default=None,
        help="Enable human scream removal (audio + closed captions)",
    )
    scream_grp.add_argument(
        "--keep-human-screams",
        dest="remove_human_screams",
        action="store_false",
        default=None,
        help="Disable human scream removal",
    )
    parser.add_argument(
        "--scream-strategy",
        choices=["mute_clip", "duck_segments", "attenuate_clip"],
        help="How detected human screams are removed from audio",
    )
    parser.add_argument(
        "--scream-sensitivity",
        choices=["conservative", "balanced", "aggressive"],
        help="Sensitivity of the acoustic human scream detector",
    )
    parser.add_argument("--manifest", type=Path, default=None, help="Path to audio manifest JSON")
    parser.add_argument(
        "--wwise-project",
        type=Path,
        default=None,
        help="Optional Wwise .wproj path for WwiseConsole Vorbis .wem re-encoding",
    )


def cmd_build(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _apply_cli_overrides(cfg, args)
    builder = JFOModBuilder(cfg)
    if args.unpacked:
        report = builder.build_from_unpacked(
            args.unpacked,
            args.output,
            dry_run=args.dry_run,
            include_audio=not args.text_only,
            compress_pak=args.compress,
        )
    else:
        report = builder.build(
            args.game_dir,
            args.output,
            dry_run=args.dry_run,
            include_audio=not args.text_only,
            compress_pak=args.compress,
        )
    if report.paks_scanned:
        print(f"Scanned {report.paks_scanned} pak(s).")
    print(
        f"Subtitles: {report.subtitle_entries_modified}/{report.subtitle_entries_scanned} entries modified "
        f"across {report.locres_files_modified} .locres file(s)."
    )
    print(f"Audio: {report.audio_assets_modified}/{report.audio_assets_scanned} clips modified.")
    if report.output_pak:
        print(f"Built mod pak: {report.output_pak}")
        if args.install:
            if not args.game_dir:
                raise SystemExit("--install requires --game-dir to locate SwGame/Content/Paks/~mods/")
            dest = builder.install(report.output_pak, args.game_dir)
            print(f"Installed mod to: {dest}")
    if report.warnings:
        print(f"Warnings ({len(report.warnings)}):")
        for w in report.warnings[:10]:
            print(f"  - {w}")
    return 0


def cmd_scan_audio(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _apply_cli_overrides(cfg, args)
    scanner = AudioManifestScanner(
        cfg,
        whisper_model=args.whisper_model,
        enable_transcription=not args.no_transcribe,
    )
    if args.unpacked:
        summary = scanner.scan_unpacked_dir(args.unpacked, args.manifest_out)
    else:
        paks_dir = resolve_paks_dir(args.game_dir)
        summary = scanner.scan_paks_dir(paks_dir, args.manifest_out)
    print(
        f"Scanned {summary.clips_scanned} audio clip(s): "
        f"{summary.profanity_clips_found} profanity, {summary.scream_clips_found} human scream(s)."
    )
    print(f"Wrote editable audio manifest to: {summary.manifest_path}")
    if summary.warnings:
        print(f"Warnings ({len(summary.warnings)}):")
        for w in summary.warnings[:10]:
            print(f"  - {w}")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    builder = JFOModBuilder(cfg)
    dest = builder.install(args.pak, args.game_dir)
    print(f"Installed mod pak to: {dest}")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    builder = JFOModBuilder(cfg)
    removed = builder.uninstall(args.game_dir)
    if removed:
        for p in removed:
            print(f"Removed: {p}")
    else:
        print("No installed content filter mod pak found.")
    return 0


def cmd_filter_text(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _apply_cli_overrides(cfg, args)
    flt = SubtitleTextFilter(cfg)
    res = flt.filter_text(args.text)
    if args.json:
        print(
            json.dumps(
                {
                    "original": res.original,
                    "filtered": res.filtered,
                    "modified": res.modified,
                    "changes": [
                        {"category": c.category, "original": c.original, "replacement": c.replacement}
                        for c in res.changes
                    ],
                },
                indent=2,
            )
        )
    else:
        print(res.filtered)
    return 0


def cmd_detect_screams(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _apply_cli_overrides(cfg, args)
    rules = load_scream_rules(cfg.configs_dir)
    params = rules["acoustic_presets"][cfg.human_screams.sensitivity]

    audio = read_wav(args.wav)
    det = detect_human_screams(audio, params, strategy=cfg.human_screams.strategy)
    payload = {
        "file": str(args.wav),
        "duration_s": round(audio.duration_s, 3),
        "is_scream_clip": det.is_scream_clip,
        "peak_score": det.peak_score,
        "voiced_scream_coverage": det.voiced_scream_coverage,
        "recommended_action": det.recommended_action,
        "intervals": [
            {
                "start_s": round(iv.start_s, 3),
                "end_s": round(iv.end_s, 3),
                "confidence": round(iv.confidence, 3),
            }
            for iv in det.intervals
        ],
    }
    print(json.dumps(payload, indent=2))

    if args.output and det.is_scream_clip:
        if det.recommended_action == "mute_clip":
            cleaned = create_silent_audio(audio.sample_rate, audio.channels, audio.duration_s)
        elif det.recommended_action == "attenuate_clip":
            cleaned = apply_audio_censor(
                audio,
                [TimeInterval(0.0, audio.duration_s, "human_scream")],
                mode="attenuate",
                attenuation_db=cfg.human_screams.attenuation_db,
                fade_ms=cfg.human_screams.fade_ms,
            )
        else:
            cleaned = apply_audio_censor(
                audio,
                det.intervals,
                mode="silence",
                fade_ms=cfg.human_screams.fade_ms,
            )
        write_wav(args.output, cleaned)
        print(f"Wrote scream-removed WAV to: {args.output}")
    return 0


def cmd_inspect_pak(args: argparse.Namespace) -> int:
    reader = PakReader(args.pak)
    files = reader.list_files()
    print(
        f"Pak: {args.pak} | Version: {reader.info.version} | "
        f"Mount: {reader.info.mount_point} | Entries: {len(files)}"
    )
    limit = args.limit
    for f in files[:limit]:
        print(f"  {f}")
    if len(files) > limit:
        print(f"  ... ({len(files) - limit} more)")
    return 0


def cmd_inspect_locres(args: argparse.Namespace) -> int:
    locres = LocResFile.from_file(args.locres)
    print(
        f"LocRes: {args.locres} | Version: {locres.version.name} ({int(locres.version)}) | "
        f"Namespaces: {len(locres.namespaces)} | Entries: {locres.entry_count()}"
    )
    shown = 0
    for entry in locres.iter_entries():
        if args.grep and args.grep.lower() not in entry.text.lower():
            continue
        print(f"  [{entry.namespace}::{entry.key}] {entry.text}")
        shown += 1
        if shown >= args.limit:
            break
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jfo-filter",
        description="Profanity filter & human scream removal mod builder for Star Wars Jedi: Fallen Order.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # build
    p_build = sub.add_parser("build", help="Scan JFO game paks (or unpacked dir) and build the mod .pak")
    src_grp = p_build.add_mutually_exclusive_group(required=True)
    src_grp.add_argument("--game-dir", type=Path, help="Path to Jedi Fallen Order directory")
    src_grp.add_argument("--unpacked", type=Path, help="Path to unpacked SwGame/ directory (from FModel/repak)")
    p_build.add_argument("--output", type=Path, default=Path("dist"), help="Output directory for mod & reports")
    p_build.add_argument("--dry-run", action="store_true", help="Audit only without writing a .pak")
    p_build.add_argument("--text-only", action="store_true", help="Filter subtitles/text only (skip audio)")
    p_build.add_argument("--compress", action="store_true", help="Use Zlib compression in output .pak")
    p_build.add_argument("--install", action="store_true", help="Automatically copy built .pak to ~mods/")
    _add_filter_flags(p_build)
    p_build.set_defaults(func=cmd_build)

    # scan-audio
    p_scan = sub.add_parser(
        "scan-audio",
        help="Scan Wwise voice clips (Whisper + acoustic scream DSP) and emit an editable audio_manifest.json",
    )
    scan_src = p_scan.add_mutually_exclusive_group(required=True)
    scan_src.add_argument("--game-dir", type=Path, help="Path to Jedi Fallen Order directory")
    scan_src.add_argument("--unpacked", type=Path, help="Path to unpacked SwGame/ directory")
    p_scan.add_argument(
        "--manifest-out",
        type=Path,
        default=Path("dist/audio_manifest.json"),
        help="Output path for generated editable audio manifest JSON",
    )
    p_scan.add_argument("--whisper-model", default="base.en", help="Local Whisper model (default: base.en)")
    p_scan.add_argument("--no-transcribe", action="store_true", help="Skip Whisper STT; scan screams only")
    _add_filter_flags(p_scan)
    p_scan.set_defaults(func=cmd_scan_audio)

    # install
    p_inst = sub.add_parser("install", help="Install a built mod .pak into SwGame/Content/Paks/~mods/")
    p_inst.add_argument("--pak", type=Path, required=True, help="Path to built _P.pak")
    p_inst.add_argument("--game-dir", type=Path, required=True, help="Path to Jedi Fallen Order directory")
    p_inst.add_argument("--config", type=Path, default=None)
    p_inst.set_defaults(func=cmd_install)

    # uninstall
    p_uninst = sub.add_parser("uninstall", help="Remove the installed content filter mod .pak")
    p_uninst.add_argument("--game-dir", type=Path, required=True, help="Path to Jedi Fallen Order directory")
    p_uninst.add_argument("--config", type=Path, default=None)
    p_uninst.set_defaults(func=cmd_uninstall)

    # filter-text
    p_txt = sub.add_parser("filter-text", help="Test profanity & scream-caption filtering on a string")
    p_txt.add_argument("text", help="Input subtitle string to filter")
    p_txt.add_argument("--json", action="store_true", help="Output detailed JSON result")
    _add_filter_flags(p_txt)
    p_txt.set_defaults(func=cmd_filter_text)

    # detect-screams
    p_scr = sub.add_parser("detect-screams", help="Detect (and optionally remove) human screams in a WAV file")
    p_scr.add_argument("wav", type=Path, help="Input 16-bit PCM WAV file")
    p_scr.add_argument("--output", type=Path, default=None, help="Optional path to write scream-removed WAV")
    _add_filter_flags(p_scr)
    p_scr.set_defaults(func=cmd_detect_screams)

    # inspect-pak
    p_ipak = sub.add_parser("inspect-pak", help="Inspect entries in a UE4 .pak archive")
    p_ipak.add_argument("pak", type=Path)
    p_ipak.add_argument("--limit", type=int, default=50)
    p_ipak.set_defaults(func=cmd_inspect_pak)

    # inspect-locres
    p_iloc = sub.add_parser("inspect-locres", help="Inspect strings inside a UE4 .locres file")
    p_iloc.add_argument("locres", type=Path)
    p_iloc.add_argument("--grep", type=str, default=None)
    p_iloc.add_argument("--limit", type=int, default=50)
    p_iloc.set_defaults(func=cmd_inspect_locres)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
