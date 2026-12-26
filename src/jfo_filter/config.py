"""Configuration loader and typed dataclasses for the JFO content filter mod."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def get_project_root() -> Path:
    """Return the repository root containing `configs/`."""
    here = Path(__file__).resolve()
    for parent in (here.parent.parent.parent, here.parent.parent, Path.cwd()):
        if (parent / "configs").is_dir():
            return parent
    return Path.cwd()


def get_default_configs_dir() -> Path:
    return get_project_root() / "configs"


@dataclass
class GeneralConfig:
    mod_name: str = "zzz_JFOContentFilter_P"
    locales: list[str] = field(default_factory=lambda: ["en", "en-US"])
    generate_html_report: bool = True
    generate_json_report: bool = True


@dataclass
class ProfanityConfig:
    enabled: bool = True
    preset: str = "strict"  # "mild", "strict", "custom"
    text_style: str = "star_wars"  # "asterisks", "grawlix", "star_wars", "redact", "remove"
    preserve_first_letter: bool = True
    audio_mode: str = "bd1_chirp"  # "silence", "bleep", "bd1_chirp", "attenuate"
    bleep_frequency_hz: float = 1000.0
    bleep_db: float = -14.0
    audio_padding_ms: float = 35.0
    fade_ms: float = 15.0
    extra_words: list[str] = field(default_factory=list)
    extra_allowlist: list[str] = field(default_factory=list)


@dataclass
class HumanScreamConfig:
    enabled: bool = True
    strategy: str = "mute_clip"  # "mute_clip", "duck_segments", "attenuate_clip"
    attenuation_db: float = -36.0
    fade_ms: float = 20.0
    filter_subtitles: bool = True
    subtitle_replacement: str = ""
    enable_acoustic_detection: bool = True
    sensitivity: str = "balanced"  # "conservative", "balanced", "aggressive"
    exclude_non_human_banks: bool = True


@dataclass
class ToolsConfig:
    repak_path: str = ""
    unrealpak_path: str = ""
    vgmstream_path: str = ""
    ww2ogg_path: str = ""
    revorb_path: str = ""
    ffmpeg_path: str = ""
    whisper_path: str = ""
    wwise_cli_path: str = ""
    wwise_project_path: str = ""
    wwise_conversion_preset: str = "Vorbis Quality High"
    audio_manifest_path: str = ""


@dataclass
class FilterConfig:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    profanity: ProfanityConfig = field(default_factory=ProfanityConfig)
    human_screams: HumanScreamConfig = field(default_factory=HumanScreamConfig)
    tools: ToolsConfig = field(default_factory=ToolsConfig)
    configs_dir: Path = field(default_factory=get_default_configs_dir)

    def validate(self) -> None:
        if self.profanity.preset not in ("mild", "strict", "custom"):
            raise ValueError(f"Unsupported profanity preset: {self.profanity.preset}")
        if self.profanity.text_style not in (
            "asterisks",
            "grawlix",
            "star_wars",
            "redact",
            "remove",
        ):
            raise ValueError(f"Unsupported text_style: {self.profanity.text_style}")
        if self.profanity.audio_mode not in ("silence", "bleep", "bd1_chirp", "attenuate"):
            raise ValueError(f"Unsupported audio_mode: {self.profanity.audio_mode}")
        if self.human_screams.strategy not in ("mute_clip", "duck_segments", "attenuate_clip"):
            raise ValueError(f"Unsupported scream strategy: {self.human_screams.strategy}")
        if self.human_screams.sensitivity not in ("conservative", "balanced", "aggressive"):
            raise ValueError(f"Unsupported scream sensitivity: {self.human_screams.sensitivity}")
        if not self.general.mod_name.endswith("_P"):
            # UE4 patch paks require _P suffix to override base assets reliably.
            self.general.mod_name = f"{self.general.mod_name}_P"


def _apply_section(target: Any, raw: dict[str, Any]) -> None:
    for key, value in raw.items():
        if hasattr(target, key):
            setattr(target, key, value)


def load_config(config_path: str | Path | None = None) -> FilterConfig:
    """Load TOML configuration from path (or default_config.toml if omitted)."""
    cfg = FilterConfig()
    if config_path is None:
        candidate = cfg.configs_dir / "default_config.toml"
        if candidate.is_file():
            config_path = candidate
    if config_path is not None:
        path = Path(config_path)
        with path.open("rb") as f:
            data = tomllib.load(f)
        if "general" in data:
            _apply_section(cfg.general, data["general"])
        if "profanity" in data:
            _apply_section(cfg.profanity, data["profanity"])
        if "human_screams" in data:
            _apply_section(cfg.human_screams, data["human_screams"])
        if "tools" in data:
            _apply_section(cfg.tools, data["tools"])
        if (path.parent / "profanity_words.json").is_file():
            cfg.configs_dir = path.parent
    cfg.validate()
    return cfg


def load_profanity_dictionary(configs_dir: Path | None = None) -> dict[str, Any]:
    path = (configs_dir or get_default_configs_dir()) / "profanity_words.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_scream_rules(configs_dir: Path | None = None) -> dict[str, Any]:
    path = (configs_dir or get_default_configs_dir()) / "scream_rules.json"
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)
