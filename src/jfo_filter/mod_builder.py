"""End-to-end Mod Builder for Star Wars Jedi: Fallen Order (`SwGame`, UE 4.21).

Scans the game's `SwGame/Content/Paks` directory, resolves patched `.locres`, `.bnk`,
and `.wem` assets in UE4 mount precedence order, applies profanity filtering and
human scream removal, emits HTML/JSON audit reports, and writes a drop-in UE4 mod
archive (`zzz_JFOContentFilter_P.pak`) ready for `SwGame/Content/Paks/~mods/`.
"""

from __future__ import annotations

import html
import json
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from jfo_filter.audio_pipeline import AudioAuditRecord, AudioFilterPipeline, AudioManifest
from jfo_filter.config import FilterConfig
from jfo_filter.text_filter import SubtitleTextFilter
from jfo_filter.ue4_locres import LocResFile
from jfo_filter.ue4_pak import PakReader, PakWriter, extract_file_with_fallback


@dataclass
class TextAuditRecord:
    locres_path: str
    namespace: str
    key: str
    before: str
    after: str
    categories: list[str]


@dataclass
class BuildReport:
    game_dir: str
    output_pak: str | None
    dry_run: bool
    paks_scanned: int = 0
    locres_files_processed: int = 0
    locres_files_modified: int = 0
    subtitle_entries_scanned: int = 0
    subtitle_entries_modified: int = 0
    audio_assets_scanned: int = 0
    audio_assets_modified: int = 0
    text_changes: list[TextAuditRecord] = field(default_factory=list)
    audio_changes: list[AudioAuditRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "game_dir": self.game_dir,
            "output_pak": self.output_pak,
            "dry_run": self.dry_run,
            "summary": {
                "paks_scanned": self.paks_scanned,
                "locres_files_processed": self.locres_files_processed,
                "locres_files_modified": self.locres_files_modified,
                "subtitle_entries_scanned": self.subtitle_entries_scanned,
                "subtitle_entries_modified": self.subtitle_entries_modified,
                "audio_assets_scanned": self.audio_assets_scanned,
                "audio_assets_modified": self.audio_assets_modified,
                "warnings_count": len(self.warnings),
            },
            "text_changes": [asdict(r) for r in self.text_changes],
            "audio_changes": [asdict(r) for r in self.audio_changes],
            "warnings": list(self.warnings),
        }


def resolve_paks_dir(game_dir: str | Path) -> Path:
    """Resolve `SwGame/Content/Paks` from either game root or Paks directory directly."""
    p = Path(game_dir)
    if (p / "SwGame" / "Content" / "Paks").is_dir():
        return p / "SwGame" / "Content" / "Paks"
    if (p / "Content" / "Paks").is_dir():
        return p / "Content" / "Paks"
    if p.name.lower() == "paks" and p.is_dir():
        return p
    if p.is_dir() and any(p.glob("*.pak")):
        return p
    raise FileNotFoundError(
        f"Could not find Jedi: Fallen Order Paks directory under: {game_dir}. "
        "Expected '<Jedi Fallen Order>/SwGame/Content/Paks'."
    )


def _pak_sort_key(pak_path: Path) -> tuple[int, str]:
    """Order vanilla base paks before `_P.pak` patch paks (matching UE4 mount priority)."""
    name = pak_path.name.lower()
    is_patch = 1 if name.endswith("_p.pak") else 0
    return (is_patch, name)


def _matches_locale(internal_path: str, locales: list[str]) -> bool:
    if not locales or "*" in locales:
        return True
    parts = [part.lower() for part in internal_path.replace("\\", "/").split("/")]
    wanted = {loc.lower() for loc in locales}
    return any(part in wanted for part in parts)


def _extract_wem_id_from_path(path: str) -> int | None:
    stem = Path(path).stem
    return int(stem) if stem.isdigit() else None


class JFOModBuilder:
    """Builds and installs the Star Wars Jedi: Fallen Order content filter `.pak` mod."""

    def __init__(
        self,
        config: FilterConfig,
        *,
        manifest: AudioManifest | None = None,
    ) -> None:
        self.config = config
        self.config.validate()
        self.text_filter = SubtitleTextFilter(config)
        self.audio_pipeline = AudioFilterPipeline(config, manifest=manifest)

    def discover_base_paks(self, paks_dir: Path) -> list[Path]:
        """Return all vanilla `.pak` archives in UE4 mount order, skipping `~mods`."""
        own_name = f"{self.config.general.mod_name}.pak".lower()
        paks = [
            p
            for p in paks_dir.glob("*.pak")
            if p.is_file() and p.name.lower() != own_name
        ]
        paks.sort(key=_pak_sort_key)
        return paks

    def build(
        self,
        game_dir: str | Path,
        output_dir: str | Path,
        *,
        dry_run: bool = False,
        include_audio: bool = True,
        compress_pak: bool = False,
    ) -> BuildReport:
        paks_dir = resolve_paks_dir(game_dir)
        base_paks = self.discover_base_paks(paks_dir)

        vfs: dict[str, Path] = {}
        init_warnings: list[str] = []
        for pak_path in base_paks:
            try:
                reader = PakReader(pak_path)
                for rel in reader.list_files():
                    vfs[rel] = pak_path
            except Exception as exc:
                init_warnings.append(f"Skipped unreadable pak {pak_path.name}: {exc}")

        def _read_from_pak(internal_path: str) -> bytes:
            return extract_file_with_fallback(
                vfs[internal_path],
                internal_path,
                repak_path=self.config.tools.repak_path,
                unrealpak_path=self.config.tools.unrealpak_path,
            )

        return self._build_from_vfs(
            source_label=str(Path(game_dir).resolve()),
            all_paths=list(vfs.keys()),
            read_asset=_read_from_pak,
            output_dir=output_dir,
            paks_scanned=len(base_paks),
            init_warnings=init_warnings,
            dry_run=dry_run,
            include_audio=include_audio,
            compress_pak=compress_pak,
        )

    def build_from_unpacked(
        self,
        unpacked_dir: str | Path,
        output_dir: str | Path,
        *,
        dry_run: bool = False,
        include_audio: bool = True,
        compress_pak: bool = False,
    ) -> BuildReport:
        """Build the mod `.pak` from an already-unpacked directory (e.g. from FModel or repak)."""
        root = Path(unpacked_dir).resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Unpacked directory not found: {unpacked_dir}")

        files_map: dict[str, Path] = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                files_map[rel] = p

        return self._build_from_vfs(
            source_label=str(root),
            all_paths=list(files_map.keys()),
            read_asset=lambda rel: files_map[rel].read_bytes(),
            output_dir=output_dir,
            paks_scanned=0,
            init_warnings=[],
            dry_run=dry_run,
            include_audio=include_audio,
            compress_pak=compress_pak,
        )

    def _build_from_vfs(
        self,
        *,
        source_label: str,
        all_paths: list[str],
        read_asset,
        output_dir: str | Path,
        paks_scanned: int,
        init_warnings: list[str],
        dry_run: bool,
        include_audio: bool,
        compress_pak: bool,
    ) -> BuildReport:
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        mod_pak_path = out_dir / f"{self.config.general.mod_name}.pak"
        report = BuildReport(
            game_dir=source_label,
            output_pak=None if dry_run else str(mod_pak_path.resolve()),
            dry_run=dry_run,
            paks_scanned=paks_scanned,
            warnings=list(init_warnings),
        )

        pak_writer = PakWriter(mount_point="../../../", version=7, compress=compress_pak)
        modified_count = 0

        # --- Phase 1: Text / Subtitles (.locres) ---
        if self.config.profanity.enabled or (
            self.config.human_screams.enabled and self.config.human_screams.filter_subtitles
        ):
            locres_paths = sorted(
                p
                for p in all_paths
                if p.lower().endswith(".locres") and _matches_locale(p, self.config.general.locales)
            )
            for internal_path in locres_paths:
                report.locres_files_processed += 1
                try:
                    raw = read_asset(internal_path)
                    locres = LocResFile.from_bytes(raw)
                except Exception as exc:
                    report.warnings.append(f"Failed to read {internal_path}: {exc}")
                    continue

                file_changed = False
                for entry in locres.iter_entries():
                    report.subtitle_entries_scanned += 1
                    res = self.text_filter.filter_text(entry.text)
                    if res.modified:
                        entry.text = res.filtered
                        file_changed = True
                        report.subtitle_entries_modified += 1
                        report.text_changes.append(
                            TextAuditRecord(
                                locres_path=internal_path,
                                namespace=entry.namespace,
                                key=entry.key,
                                before=res.original,
                                after=res.filtered,
                                categories=sorted({c.category for c in res.changes}),
                            )
                        )

                if file_changed:
                    report.locres_files_modified += 1
                    modified_count += 1
                    if not dry_run:
                        pak_writer.add_bytes(internal_path, locres.to_bytes())

        # --- Phase 2: Audio (Wwise .bnk & .wem) ---
        if include_audio and (self.config.profanity.enabled or self.config.human_screams.enabled):
            audio_paths = sorted(p for p in all_paths if p.lower().endswith((".bnk", ".wem")))
            for internal_path in audio_paths:
                lower = internal_path.lower()
                # Quick skip for non-human banks when only scream detection would apply
                if (
                    lower.endswith(".bnk")
                    and not self.audio_pipeline.is_eligible_for_human_scream_scan(internal_path)
                    and not self.audio_pipeline.manifest.profanity_intervals
                ):
                    continue

                report.audio_assets_scanned += 1
                try:
                    raw = read_asset(internal_path)
                except Exception as exc:
                    report.warnings.append(f"Failed to extract audio {internal_path}: {exc}")
                    continue

                try:
                    if lower.endswith(".bnk"):
                        new_bytes, audits = self.audio_pipeline.process_bnk_bytes(
                            raw, asset_path=internal_path
                        )
                        if audits:
                            report.audio_assets_modified += len(audits)
                            report.audio_changes.extend(audits)
                            modified_count += 1
                            if not dry_run:
                                pak_writer.add_bytes(internal_path, new_bytes)
                    else:
                        wem_id = _extract_wem_id_from_path(internal_path)
                        new_bytes, audit = self.audio_pipeline.process_wem_bytes(
                            raw, asset_path=internal_path, wem_id=wem_id
                        )
                        if audit is not None:
                            report.audio_assets_modified += 1
                            report.audio_changes.append(audit)
                            modified_count += 1
                            if not dry_run:
                                pak_writer.add_bytes(internal_path, new_bytes)
                except Exception as exc:
                    report.warnings.append(f"Audio processing skipped for {internal_path}: {exc}")

        if not dry_run and modified_count > 0:
            pak_writer.write(mod_pak_path)
        elif not dry_run and modified_count == 0:
            report.output_pak = None
            report.warnings.append("No matching profanity or human screams found; no .pak written.")

        if self.config.general.generate_json_report:
            (out_dir / "audit_report.json").write_text(
                json.dumps(report.to_dict(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        if self.config.general.generate_html_report:
            (out_dir / "audit_report.html").write_text(
                render_html_report(report),
                encoding="utf-8",
            )

        return report

    def install(self, built_pak: str | Path, game_dir: str | Path) -> Path:
        """Install the built `_P.pak` into `SwGame/Content/Paks/~mods/`."""
        paks_dir = resolve_paks_dir(game_dir)
        mods_dir = paks_dir / "~mods"
        mods_dir.mkdir(parents=True, exist_ok=True)
        src = Path(built_pak)
        dest = mods_dir / src.name
        shutil.copy2(src, dest)
        return dest

    def uninstall(self, game_dir: str | Path) -> list[Path]:
        """Remove installed mod `.pak` from `~mods/` (and `Paks/` if placed directly)."""
        paks_dir = resolve_paks_dir(game_dir)
        filename = f"{self.config.general.mod_name}.pak"
        removed: list[Path] = []
        for candidate in (paks_dir / "~mods" / filename, paks_dir / filename):
            if candidate.is_file():
                candidate.unlink()
                removed.append(candidate)
        return removed


def render_html_report(report: BuildReport) -> str:
    """Render a clean, self-contained HTML audit report of all text & audio edits."""
    text_rows = []
    for rec in report.text_changes:
        cats = ", ".join(rec.categories)
        text_rows.append(
            "<tr>"
            f"<td><code>{html.escape(rec.namespace)}::{html.escape(rec.key)}</code></td>"
            f"<td><span class='badge'>{html.escape(cats)}</span></td>"
            f"<td class='before'>{html.escape(rec.before)}</td>"
            f"<td class='after'>{html.escape(rec.after)}</td>"
            "</tr>"
        )

    audio_rows = []
    for rec in report.audio_changes:
        reasons = ", ".join(rec.reasons)
        ivs = ", ".join(
            f"{iv['start_s']}s-{iv['end_s']}s ({iv.get('label', '')})" for iv in rec.intervals
        )
        audio_rows.append(
            "<tr>"
            f"<td><code>{html.escape(rec.asset_path)}</code></td>"
            f"<td>{html.escape(reasons)}</td>"
            f"<td><span class='badge'>{html.escape(rec.action)}</span></td>"
            f"<td>{rec.scream_score:.2f}</td>"
            f"<td>{html.escape(ivs)}</td>"
            "</tr>"
        )

    warn_items = "".join(f"<li>{html.escape(w)}</li>" for w in report.warnings)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Jedi: Fallen Order Content Filter — Audit Report</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #e2e8f0; margin: 2rem; }}
  h1, h2 {{ color: #38bdf8; }}
  .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 1rem; margin: 1.5rem 0; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 1rem; }}
  .card .num {{ font-size: 1.8rem; font-weight: 700; color: #f8fafc; }}
  .card .lbl {{ font-size: 0.85rem; color: #94a3b8; }}
  table {{ width: 100%; border-collapse: collapse; margin: 1rem 0 2rem; background: #1e293b; border-radius: 8px; overflow: hidden; }}
  th, td {{ text-align: left; padding: 0.65rem 0.85rem; border-bottom: 1px solid #334155; vertical-align: top; }}
  th {{ background: #0b1220; color: #94a3b8; font-weight: 600; }}
  .before {{ color: #fca5a5; }}
  .after {{ color: #86efac; }}
  .badge {{ background: #0369a1; color: #e0f2fe; padding: 0.15rem 0.5rem; border-radius: 999px; font-size: 0.8rem; }}
  code {{ font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.85rem; }}
</style>
</head>
<body>
  <h1>Star Wars Jedi: Fallen Order — Content Filter Audit Report</h1>
  <p><strong>Game Dir:</strong> <code>{html.escape(report.game_dir)}</code><br/>
     <strong>Output Pak:</strong> <code>{html.escape(report.output_pak or 'N/A (dry-run or no edits)')}</code></p>
  <div class="stats">
    <div class="card"><div class="num">{report.paks_scanned}</div><div class="lbl">Paks Scanned</div></div>
    <div class="card"><div class="num">{report.subtitle_entries_modified} / {report.subtitle_entries_scanned}</div><div class="lbl">Subtitles Modified</div></div>
    <div class="card"><div class="num">{report.audio_assets_modified} / {report.audio_assets_scanned}</div><div class="lbl">Audio Clips Modified</div></div>
    <div class="card"><div class="num">{len(report.warnings)}</div><div class="lbl">Warnings</div></div>
  </div>
  <h2>Subtitle &amp; Text Changes ({len(report.text_changes)})</h2>
  <table>
    <thead><tr><th>Key</th><th>Category</th><th>Before</th><th>After</th></tr></thead>
    <tbody>{''.join(text_rows) or '<tr><td colspan="4">No text changes.</td></tr>'}</tbody>
  </table>
  <h2>Audio &amp; Human Scream Changes ({len(report.audio_changes)})</h2>
  <table>
    <thead><tr><th>Asset</th><th>Reason</th><th>Action</th><th>Scream Score</th><th>Intervals</th></tr></thead>
    <tbody>{''.join(audio_rows) or '<tr><td colspan="5">No audio changes.</td></tr>'}</tbody>
  </table>
  {f'<h2>Warnings</h2><ul>{warn_items}</ul>' if warn_items else ''}
</body>
</html>
"""
