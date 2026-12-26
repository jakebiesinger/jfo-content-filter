"""End-to-end integration tests for JFOModBuilder and CLI on a synthetic JFO installation."""

import json
import math
from pathlib import Path

from jfo_filter.cli import main as cli_main
from jfo_filter.config import load_config
from jfo_filter.mod_builder import JFOModBuilder
from jfo_filter.ue4_locres import LocResEntry, LocResFile, LocResNamespace, LocResVersion
from jfo_filter.ue4_pak import PakReader, PakWriter
from jfo_filter.wwise_bnk import PcmAudio, WwiseSoundBank, build_minimal_bnk, decode_pcm_wem, encode_pcm_wem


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


def _create_fake_jfo_install(root: Path) -> tuple[Path, Path]:
    paks_dir = root / "SwGame" / "Content" / "Paks"
    paks_dir.mkdir(parents=True, exist_ok=True)

    # Base pakchunk0 with English .locres
    locres = LocResFile(
        version=LocResVersion.OPTIMIZED,
        namespaces=[
            LocResNamespace(
                name="Subtitles",
                name_hash=0x100,
                entries=[
                    LocResEntry("Subtitles", "LINE_1", "What the hell is a Scrapper doing here?", 1, 11),
                    LocResEntry("Subtitles", "LINE_2", "[STORMTROOPER SCREAMS] Damn him!", 2, 12),
                    LocResEntry("Subtitles", "LINE_3", "[BD-1 BEEPS] The holocron is safe.", 3, 13),
                ],
            )
        ],
    )
    pw0 = PakWriter(version=7)
    pw0.add_bytes("SwGame/Content/Localization/Game/en/Game.locres", locres.to_bytes())
    pw0.write(paks_dir / "pakchunk0-WindowsNoEditor.pak")

    # Audio pakchunk1 with human voice bank + non-human BD-1/creature bank
    trooper_bnk = build_minimal_bnk(
        {
            50001: _make_speech_wem(),   # Dialogue line with profanity timestamp in manifest
            50002: _make_scream_wem(),   # Unnamed human trooper death scream (caught by DSP!)
            50003: _make_speech_wem(),   # Clean dialogue line (untouched)
        },
        bank_id=111,
    )
    creature_bnk = build_minimal_bnk(
        {
            60001: _make_scream_wem(),   # Oggdo creature roar (must be ignored by non-human bank exclusion!)
        },
        bank_id=222,
    )
    pw1 = PakWriter(version=7)
    pw1.add_bytes("SwGame/Content/WwiseAudio/Windows/vo_stormtrooper_combat.bnk", trooper_bnk.to_bytes())
    pw1.add_bytes("SwGame/Content/WwiseAudio/Windows/sfx_oggdo_creature.bnk", creature_bnk.to_bytes())
    pw1.write(paks_dir / "pakchunk1-WindowsNoEditor.pak")

    # Audio manifest tagging profanity timestamp on WEM 50001
    manifest_path = root / "audio_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "profanity": {
                    "50001": [{"start_s": 0.2, "end_s": 0.45, "word": "damn"}]
                },
                "human_scream_ids": [],
                "excluded_ids": [],
            }
        ),
        encoding="utf-8",
    )
    return root, manifest_path


def test_full_mod_build_install_and_uninstall(tmp_path: Path):
    game_dir, manifest_path = _create_fake_jfo_install(tmp_path / "Jedi Fallen Order")
    out_dir = tmp_path / "dist"

    cfg = load_config()
    cfg.profanity.preset = "strict"
    cfg.profanity.text_style = "star_wars"
    cfg.profanity.audio_mode = "bd1_chirp"
    cfg.human_screams.enabled = True
    cfg.human_screams.strategy = "mute_clip"
    cfg.tools.audio_manifest_path = str(manifest_path)

    builder = JFOModBuilder(cfg)
    report = builder.build(game_dir, out_dir)

    assert report.paks_scanned == 2
    assert report.locres_files_modified == 1
    assert report.subtitle_entries_modified == 2
    assert report.audio_assets_modified == 2  # 50001 (profanity) + 50002 (DSP human scream); 60001 excluded!
    assert report.output_pak is not None

    # Verify audit reports exist
    assert (out_dir / "audit_report.json").is_file()
    assert (out_dir / "audit_report.html").is_file()

    # Inspect the generated UE4 mod .pak directly
    mod_reader = PakReader(report.output_pak)
    mod_files = mod_reader.list_files()
    assert "SwGame/Content/Localization/Game/en/Game.locres" in mod_files
    assert "SwGame/Content/WwiseAudio/Windows/vo_stormtrooper_combat.bnk" in mod_files
    assert "SwGame/Content/WwiseAudio/Windows/sfx_oggdo_creature.bnk" not in mod_files

    # Verify patched .locres contents
    patched_loc = LocResFile.from_bytes(
        mod_reader.read_file("SwGame/Content/Localization/Game/en/Game.locres")
    )
    assert patched_loc.get("Subtitles", "LINE_1") == "What the kriff is a Scrapper doing here?"
    assert patched_loc.get("Subtitles", "LINE_2") == "Kriff him!"
    assert patched_loc.get("Subtitles", "LINE_3") == "[BD-1 BEEPS] The holocron is safe."

    # Verify patched Wwise .bnk contents
    patched_bnk = WwiseSoundBank.from_bytes(
        mod_reader.read_file("SwGame/Content/WwiseAudio/Windows/vo_stormtrooper_combat.bnk")
    )
    # 50002 (human scream) must now be completely silent
    scream_audio = decode_pcm_wem(patched_bnk.embedded_wems[50002])
    assert max(abs(s) for s in scream_audio.samples) == 0.0

    # Test install & uninstall lifecycle
    installed_path = builder.install(report.output_pak, game_dir)
    assert installed_path.is_file()
    assert installed_path.parent.name == "~mods"

    removed = builder.uninstall(game_dir)
    assert removed == [installed_path]
    assert not installed_path.exists()


def test_cli_build_and_filter_text_commands(tmp_path: Path, capsys):
    game_dir, manifest_path = _create_fake_jfo_install(tmp_path / "JFO_CLI")
    out_dir = tmp_path / "cli_out"

    rc = cli_main(
        [
            "build",
            "--game-dir",
            str(game_dir),
            "--output",
            str(out_dir),
            "--style",
            "asterisks",
            "--remove-human-screams",
            "--manifest",
            str(manifest_path),
            "--install",
        ]
    )
    assert rc == 0
    assert (game_dir / "SwGame" / "Content" / "Paks" / "~mods" / "zzz_JFOContentFilter_P.pak").is_file()

    rc2 = cli_main(
        [
            "filter-text",
            "Damn scrapper! [SCREAMS IN PAIN]",
            "--style",
            "star_wars",
            "--remove-human-screams",
        ]
    )
    assert rc2 == 0
    captured = capsys.readouterr().out
    assert "Kriff scrapper!" in captured
    assert "SCREAMS" not in captured
