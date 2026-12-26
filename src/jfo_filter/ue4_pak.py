"""Unreal Engine 4 `.pak` archive reader, writer, and external tool bridge.

Targets Star Wars Jedi: Fallen Order (Unreal Engine 4.21):
  - Native Python reader supports Pak versions 3, 4, 7, and 8a/8b (uncompressed & Zlib).
  - Native Python writer emits UE 4.21-compatible Pak v7 (or v4) archives with SHA-1
    entry/index hashes, mount point `../../../`, and `_P.pak` patch precedence.
  - External backend automatically falls back to `repak` or `UnrealPak` when a vanilla
    game `.pak` uses proprietary compression (such as Oodle) or AES encryption.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import struct
import subprocess
import tempfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

PAK_MAGIC = 0x5A6F12E1

# Compression method IDs in Pak v1-v7
COMPRESS_NONE = 0x00
COMPRESS_ZLIB = 0x01
COMPRESS_GZIP = 0x02

# Footer candidate sizes (from EOF) in UE4 Pak format
_FOOTER_CANDIDATES = (
    # (footer_size, has_guid, has_encrypted_flag, comp_methods_count)
    (221, True, True, 5),   # v8b
    (189, True, True, 4),   # v8a
    (61, True, True, 0),    # v7
    (45, False, True, 0),   # v4-v6
    (44, False, False, 0),  # v3
)


@dataclass
class CompressionBlock:
    start: int
    end: int


@dataclass
class PakEntry:
    path: str
    offset: int
    compressed_size: int
    uncompressed_size: int
    compression_method: int
    sha1: bytes
    flags: int = 0
    compression_block_size: int = 0
    compression_blocks: list[CompressionBlock] = field(default_factory=list)
    compression_name: str = ""

    @property
    def is_encrypted(self) -> bool:
        return bool(self.flags & 0x01)

    @property
    def is_deleted(self) -> bool:
        return bool(self.flags & 0x02)


@dataclass
class PakInfo:
    version: int
    index_offset: int
    index_size: int
    index_hash: bytes
    encrypted_index: bool = False
    encryption_key_guid: bytes = b"\x00" * 16
    compression_methods: list[str] = field(default_factory=list)
    mount_point: str = "../../../"


def _read_fstring(stream: BinaryIO) -> str:
    raw_len = stream.read(4)
    if len(raw_len) < 4:
        raise ValueError("Unexpected EOF reading Pak FString length")
    (length,) = struct.unpack("<i", raw_len)
    if length == 0:
        return ""
    if length > 0:
        raw = stream.read(length)
        if raw.endswith(b"\x00"):
            raw = raw[:-1]
        return raw.decode("utf-8", errors="replace")
    raw = stream.read((-length) * 2)
    text = raw.decode("utf-16-le", errors="replace")
    return text[:-1] if text.endswith("\x00") else text


def _write_fstring(buf: io.BytesIO, value: str) -> None:
    if value == "":
        buf.write(struct.pack("<i", 0))
        return
    try:
        encoded = value.encode("ascii")
        buf.write(struct.pack("<i", len(encoded) + 1))
        buf.write(encoded)
        buf.write(b"\x00")
    except UnicodeEncodeError:
        encoded = value.encode("utf-16-le")
        buf.write(struct.pack("<i", -((len(encoded) // 2) + 1)))
        buf.write(encoded)
        buf.write(b"\x00\x00")


def _entry_header_size(version: int, compression_method: int, num_blocks: int) -> int:
    # Offset(8) + Size(8) + UncompSize(8) + CompMethod(4) + Hash(20)
    size = 8 + 8 + 8 + 4 + 20
    if version >= 3:
        if compression_method != 0:
            size += 4 + num_blocks * 16
        size += 1 + 4  # Flags(1) + CompressionBlockSize(4)
    return size


def _parse_entry(stream: BinaryIO, version: int, compression_methods: list[str], path: str) -> PakEntry:
    offset, comp_size, uncomp_size, comp_method = struct.unpack("<qqqi", stream.read(28))
    sha1 = stream.read(20)
    blocks: list[CompressionBlock] = []
    flags = 0
    block_size = 0

    if version >= 3:
        if comp_method != 0:
            (num_blocks,) = struct.unpack("<i", stream.read(4))
            for _ in range(num_blocks):
                start, end = struct.unpack("<qq", stream.read(16))
                blocks.append(CompressionBlock(start=start, end=end))
        flags, block_size = struct.unpack("<BI", stream.read(5))

    comp_name = ""
    if comp_method == 0:
        comp_name = "None"
    elif version >= 8 and compression_methods:
        idx = comp_method - 1
        if 0 <= idx < len(compression_methods):
            comp_name = compression_methods[idx]
        else:
            comp_name = f"Unknown({comp_method})"
    else:
        comp_name = {1: "Zlib", 2: "Gzip", 4: "Oodle"}.get(comp_method, f"Method({comp_method})")

    return PakEntry(
        path=path,
        offset=offset,
        compressed_size=comp_size,
        uncompressed_size=uncomp_size,
        compression_method=comp_method,
        sha1=sha1,
        flags=flags,
        compression_block_size=block_size,
        compression_blocks=blocks,
        compression_name=comp_name,
    )


def _serialize_entry(entry: PakEntry, *, inline: bool) -> bytes:
    """Serialize a Pak v4/v7 FPakEntry (for index or inline before file payload)."""
    buf = io.BytesIO()
    offset_val = 0 if inline else entry.offset
    buf.write(
        struct.pack(
            "<qqqi",
            offset_val,
            entry.compressed_size,
            entry.uncompressed_size,
            entry.compression_method,
        )
    )
    buf.write(entry.sha1)
    if entry.compression_method != 0:
        buf.write(struct.pack("<i", len(entry.compression_blocks)))
        for blk in entry.compression_blocks:
            buf.write(struct.pack("<qq", blk.start, blk.end))
    buf.write(struct.pack("<BI", entry.flags, entry.compression_block_size))
    return buf.getvalue()


class PakReader:
    """Read-only inspector & extractor for Unreal Engine 4 `.pak` files."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.info, self.entries = self._load_index()
        self._by_path: dict[str, PakEntry] = {
            self._normalize(e.path): e for e in self.entries
        }

    @staticmethod
    def _normalize(rel_path: str) -> str:
        return rel_path.replace("\\", "/").lstrip("/")

    def _load_index(self) -> tuple[PakInfo, list[PakEntry]]:
        file_size = self.path.stat().st_size
        with self.path.open("rb") as f:
            info = self._read_footer(f, file_size)
            if info.encrypted_index:
                raise PermissionError(
                    f"Pak index is AES-encrypted ({self.path.name}). "
                    "Configure repak or provide an unencrypted pak."
                )
            f.seek(info.index_offset)
            index_bytes = f.read(info.index_size)
            idx_stream = io.BytesIO(index_bytes)
            mount_point = _read_fstring(idx_stream)
            info.mount_point = mount_point
            (entry_count,) = struct.unpack("<i", idx_stream.read(4))
            entries: list[PakEntry] = []
            for _ in range(entry_count):
                filename = _read_fstring(idx_stream)
                entry = _parse_entry(idx_stream, info.version, info.compression_methods, filename)
                entries.append(entry)
            return info, entries

    def _read_footer(self, f: BinaryIO, file_size: int) -> PakInfo:
        for footer_size, has_guid, has_enc_flag, comp_count in _FOOTER_CANDIDATES:
            if file_size < footer_size:
                continue
            f.seek(file_size - footer_size)
            raw = f.read(footer_size)
            pos = 0
            guid = b"\x00" * 16
            enc_idx = False
            if has_guid:
                guid = raw[pos : pos + 16]
                pos += 16
            if has_enc_flag:
                enc_idx = bool(raw[pos])
                pos += 1
            magic, version, idx_off, idx_size = struct.unpack_from("<Iiqq", raw, pos)
            pos += 24
            if magic != PAK_MAGIC:
                continue
            idx_hash = raw[pos : pos + 20]
            pos += 20
            comp_methods: list[str] = []
            for _ in range(comp_count):
                name_raw = raw[pos : pos + 32].split(b"\x00", 1)[0]
                pos += 32
                if name_raw:
                    comp_methods.append(name_raw.decode("ascii", errors="replace"))
            return PakInfo(
                version=version,
                index_offset=idx_off,
                index_size=idx_size,
                index_hash=idx_hash,
                encrypted_index=enc_idx,
                encryption_key_guid=guid,
                compression_methods=comp_methods,
            )
        raise ValueError(f"Not a valid UE4 .pak archive (magic 0x{PAK_MAGIC:08X} not found): {self.path}")

    def list_files(self) -> list[str]:
        return [self._normalize(e.path) for e in self.entries if not e.is_deleted]

    def read_file(self, rel_path: str) -> bytes:
        key = self._normalize(rel_path)
        entry = self._by_path.get(key)
        if entry is None:
            raise KeyError(f"File not found in pak {self.path.name}: {rel_path}")
        if entry.is_encrypted:
            raise PermissionError(f"Entry is AES-encrypted: {rel_path}")

        with self.path.open("rb") as f:
            header_size = _entry_header_size(
                self.info.version, entry.compression_method, len(entry.compression_blocks)
            )
            if entry.compression_method == 0:
                f.seek(entry.offset + header_size)
                return f.read(entry.uncompressed_size)

            if entry.compression_name.lower() not in ("zlib", "gzip"):
                raise NotImplementedError(
                    f"Compression method '{entry.compression_name}' for {rel_path} requires "
                    "external tool `repak` or `UnrealPak`."
                )

            out = bytearray()
            for blk in entry.compression_blocks:
                # In Pak v7+, compression block offsets are relative to entry.offset; in v3-v6 absolute.
                blk_start = (entry.offset + blk.start) if self.info.version >= 7 else blk.start
                blk_len = blk.end - blk.start
                f.seek(blk_start)
                chunk = f.read(blk_len)
                if entry.compression_name.lower() == "zlib":
                    out.extend(zlib.decompress(chunk))
                else:
                    out.extend(zlib.decompress(chunk, 16 + zlib.MAX_WBITS))
            return bytes(out[: entry.uncompressed_size])


class PakWriter:
    """Build Unreal Engine 4.21-compatible `.pak` mod archives (Pak v7)."""

    def __init__(
        self,
        mount_point: str = "../../../",
        version: int = 7,
        compress: bool = False,
        block_size: int = 65536,
    ) -> None:
        if version not in (4, 7):
            raise ValueError("PakWriter supports UE4 Pak version 4 or 7")
        self.mount_point = mount_point
        self.version = version
        self.compress = compress
        self.block_size = block_size
        self._files: dict[str, bytes] = {}

    def add_bytes(self, internal_path: str, data: bytes) -> None:
        norm = internal_path.replace("\\", "/").lstrip("/")
        self._files[norm] = data

    def add_file(self, internal_path: str, source_path: str | Path) -> None:
        self.add_bytes(internal_path, Path(source_path).read_bytes())

    def write(self, output_path: str | Path) -> Path:
        out_path = Path(output_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        entries: list[PakEntry] = []

        with out_path.open("wb") as f:
            for rel_path in sorted(self._files.keys()):
                raw = self._files[rel_path]
                entry_offset = f.tell()

                if self.compress and len(raw) > 256:
                    blocks_data: list[bytes] = []
                    for pos in range(0, len(raw), self.block_size):
                        blocks_data.append(zlib.compress(raw[pos : pos + self.block_size], level=6))

                    header_len = _entry_header_size(self.version, COMPRESS_ZLIB, len(blocks_data))
                    blocks: list[CompressionBlock] = []
                    cursor = header_len if self.version >= 7 else (entry_offset + header_len)
                    compressed_payload = bytearray()
                    for chunk in blocks_data:
                        blocks.append(CompressionBlock(start=cursor, end=cursor + len(chunk)))
                        cursor += len(chunk)
                        compressed_payload.extend(chunk)

                    payload_bytes = bytes(compressed_payload)
                    entry = PakEntry(
                        path=rel_path,
                        offset=entry_offset,
                        compressed_size=len(payload_bytes),
                        uncompressed_size=len(raw),
                        compression_method=COMPRESS_ZLIB,
                        sha1=hashlib.sha1(payload_bytes).digest(),
                        flags=0,
                        compression_block_size=self.block_size,
                        compression_blocks=blocks,
                        compression_name="Zlib",
                    )
                    f.write(_serialize_entry(entry, inline=True))
                    f.write(payload_bytes)
                else:
                    entry = PakEntry(
                        path=rel_path,
                        offset=entry_offset,
                        compressed_size=len(raw),
                        uncompressed_size=len(raw),
                        compression_method=COMPRESS_NONE,
                        sha1=hashlib.sha1(raw).digest(),
                        flags=0,
                        compression_block_size=0,
                        compression_blocks=[],
                        compression_name="None",
                    )
                    f.write(_serialize_entry(entry, inline=True))
                    f.write(raw)

                entries.append(entry)

            # Write index block
            index_offset = f.tell()
            idx_buf = io.BytesIO()
            _write_fstring(idx_buf, self.mount_point)
            idx_buf.write(struct.pack("<i", len(entries)))
            for entry in entries:
                _write_fstring(idx_buf, entry.path)
                idx_buf.write(_serialize_entry(entry, inline=False))
            index_bytes = idx_buf.getvalue()
            index_hash = hashlib.sha1(index_bytes).digest()
            f.write(index_bytes)

            # Write FPakInfo footer
            footer = io.BytesIO()
            if self.version >= 7:
                footer.write(b"\x00" * 16)  # EncryptionKeyGuid
            footer.write(struct.pack("<B", 0))  # bEncryptedIndex = false
            footer.write(struct.pack("<Iiqq", PAK_MAGIC, self.version, index_offset, len(index_bytes)))
            footer.write(index_hash)
            f.write(footer.getvalue())

        return out_path


def find_external_pak_tool(repak_path: str = "", unrealpak_path: str = "") -> tuple[str, str] | None:
    """Locate `repak` or `UnrealPak` if installed for Oodle-compressed vanilla game paks."""
    if repak_path and Path(repak_path).is_file():
        return ("repak", repak_path)
    found = shutil.which("repak")
    if found:
        return ("repak", found)
    if unrealpak_path and Path(unrealpak_path).is_file():
        return ("unrealpak", unrealpak_path)
    found = shutil.which("UnrealPak") or shutil.which("UnrealPak.exe")
    if found:
        return ("unrealpak", found)
    return None


def extract_file_with_fallback(
    pak_path: Path,
    internal_path: str,
    *,
    repak_path: str = "",
    unrealpak_path: str = "",
) -> bytes:
    """Read an entry from a `.pak`, falling back to `repak`/`UnrealPak` for Oodle paks."""
    reader = PakReader(pak_path)
    try:
        return reader.read_file(internal_path)
    except NotImplementedError:
        tool = find_external_pak_tool(repak_path, unrealpak_path)
        if tool is None:
            raise RuntimeError(
                f"'{pak_path.name}' uses Oodle compression for '{internal_path}'. "
                "Install `repak` (https://github.com/trumank/repak) or specify `unrealpak_path` "
                "in your config to extract Oodle-compressed vanilla game paks."
            )
        tool_kind, tool_exe = tool
        with tempfile.TemporaryDirectory(prefix="jfo_extract_") as tmp:
            tmp_dir = Path(tmp)
            if tool_kind == "repak":
                subprocess.run(
                    [tool_exe, "unpack", "--include", internal_path, "-o", str(tmp_dir), str(pak_path)],
                    check=True,
                    capture_output=True,
                )
            else:
                subprocess.run(
                    [tool_exe, str(pak_path), f"-Extract={tmp_dir}", f"-Filter={internal_path}"],
                    check=True,
                    capture_output=True,
                )
            target = tmp_dir / internal_path.lstrip("/")
            if not target.is_file():
                # Some tools strip mount prefix or keep SwGame/
                matches = list(tmp_dir.rglob(Path(internal_path).name))
                if not matches:
                    raise FileNotFoundError(
                        f"External tool '{tool_kind}' did not extract '{internal_path}' from {pak_path.name}"
                    )
                target = matches[0]
            return target.read_bytes()
