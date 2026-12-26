"""Unreal Engine 4 `.locres` binary reader and writer.

Supports all UE4 FTextLocalizationResource versions used across UE 4.14 - 4.27
(including Star Wars Jedi: Fallen Order on UE 4.21):
  - Version 0: Legacy (no magic header)
  - Version 1: Compact (magic + localized string table without refcounts)
  - Version 2: Optimized (UE 4.21 default: magic + string table with refcounts + FTextKey hashes)
  - Version 3: Optimized_CityHash64_UTF16 (identical layout to v2 with CityHash64 key hashes)

Preserves original namespace/key FTextKey hashes and SourceStringHash values on round-trip
so UE 4.21 loads patched localization files with zero hash mismatches.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Iterator

LOCRES_MAGIC = bytes.fromhex("0e147475674a03fc4a15909dc3377f1b")


class LocResVersion(IntEnum):
    LEGACY = 0
    COMPACT = 1
    OPTIMIZED = 2
    OPTIMIZED_CITYHASH64_UTF16 = 3


def ue4_crc32_str(value: str) -> int:
    """Compute Unreal Engine's FCrc::StrCrc32 (case-sensitive UTF-8/ANSI approximation).

    Used only when synthesizing brand-new keys; existing keys always preserve their
    exact original hash from the source `.locres`.
    """
    import zlib

    return zlib.crc32(value.encode("utf-8")) & 0xFFFFFFFF


@dataclass
class LocResEntry:
    namespace: str
    key: str
    text: str
    source_string_hash: int = 0
    key_hash: int = 0


@dataclass
class LocResNamespace:
    name: str
    name_hash: int = 0
    entries: list[LocResEntry] = field(default_factory=list)


@dataclass
class LocResFile:
    version: LocResVersion = LocResVersion.OPTIMIZED
    namespaces: list[LocResNamespace] = field(default_factory=list)

    def iter_entries(self) -> Iterator[LocResEntry]:
        for ns in self.namespaces:
            yield from ns.entries

    def entry_count(self) -> int:
        return sum(len(ns.entries) for ns in self.namespaces)

    def get(self, namespace: str, key: str) -> str | None:
        for ns in self.namespaces:
            if ns.name == namespace:
                for entry in ns.entries:
                    if entry.key == key:
                        return entry.text
        return None

    def set(self, namespace: str, key: str, text: str, source_hash: int | None = None) -> None:
        for ns in self.namespaces:
            if ns.name == namespace:
                for entry in ns.entries:
                    if entry.key == key:
                        entry.text = text
                        if source_hash is not None:
                            entry.source_string_hash = source_hash
                        return
                ns.entries.append(
                    LocResEntry(
                        namespace=namespace,
                        key=key,
                        text=text,
                        source_string_hash=source_hash if source_hash is not None else ue4_crc32_str(text),
                        key_hash=ue4_crc32_str(key),
                    )
                )
                return
        new_ns = LocResNamespace(name=namespace, name_hash=ue4_crc32_str(namespace))
        new_ns.entries.append(
            LocResEntry(
                namespace=namespace,
                key=key,
                text=text,
                source_string_hash=source_hash if source_hash is not None else ue4_crc32_str(text),
                key_hash=ue4_crc32_str(key),
            )
        )
        self.namespaces.append(new_ns)

    @classmethod
    def from_bytes(cls, data: bytes) -> "LocResFile":
        return parse_locres(data)

    @classmethod
    def from_file(cls, path: str | Path) -> "LocResFile":
        return parse_locres(Path(path).read_bytes())

    def to_bytes(self) -> bytes:
        return serialize_locres(self)

    def write_file(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.to_bytes())


def _read_fstring(stream: io.BytesIO) -> str:
    raw_len = stream.read(4)
    if len(raw_len) < 4:
        raise ValueError("Unexpected EOF reading FString length")
    (length,) = struct.unpack("<i", raw_len)
    if length == 0:
        return ""
    if length > 0:
        raw = stream.read(length)
        if len(raw) < length:
            raise ValueError("Unexpected EOF reading ANSI/UTF-8 FString")
        if raw.endswith(b"\x00"):
            raw = raw[:-1]
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")
    else:
        char_count = -length
        raw = stream.read(char_count * 2)
        if len(raw) < char_count * 2:
            raise ValueError("Unexpected EOF reading UTF-16LE FString")
        text = raw.decode("utf-16-le")
        if text.endswith("\x00"):
            text = text[:-1]
        return text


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
        char_count = (len(encoded) // 2) + 1
        buf.write(struct.pack("<i", -char_count))
        buf.write(encoded)
        buf.write(b"\x00\x00")


def _read_text_key(stream: io.BytesIO, version: LocResVersion) -> tuple[int, str]:
    str_hash = 0
    if version >= LocResVersion.OPTIMIZED:
        (str_hash,) = struct.unpack("<I", stream.read(4))
    text = _read_fstring(stream)
    return str_hash, text


def _write_text_key(buf: io.BytesIO, version: LocResVersion, str_hash: int, text: str) -> None:
    if version >= LocResVersion.OPTIMIZED:
        buf.write(struct.pack("<I", str_hash & 0xFFFFFFFF))
    _write_fstring(buf, text)


def parse_locres(data: bytes) -> LocResFile:
    """Parse a UE4 `.locres` binary buffer into a `LocResFile`."""
    stream = io.BytesIO(data)
    head = stream.read(16)
    if head == LOCRES_MAGIC:
        (ver_byte,) = struct.unpack("<B", stream.read(1))
        try:
            version = LocResVersion(ver_byte)
        except ValueError as exc:
            raise ValueError(f"Unsupported .locres version: {ver_byte}") from exc
    else:
        version = LocResVersion.LEGACY
        stream.seek(0)

    localized_strings: list[str] = []
    if version >= LocResVersion.COMPACT:
        (string_array_offset,) = struct.unpack("<q", stream.read(8))
        saved_pos = stream.tell()
        if string_array_offset < 0 or string_array_offset > len(data):
            raise ValueError(f"Invalid string array offset: {string_array_offset}")
        stream.seek(string_array_offset)
        (str_count,) = struct.unpack("<I", stream.read(4))
        for _ in range(str_count):
            s = _read_fstring(stream)
            if version >= LocResVersion.OPTIMIZED:
                # Consume refcount (int32)
                stream.read(4)
            localized_strings.append(s)
        stream.seek(saved_pos)

    if version >= LocResVersion.OPTIMIZED:
        (_entries_count,) = struct.unpack("<I", stream.read(4))

    (namespace_count,) = struct.unpack("<I", stream.read(4))
    namespaces: list[LocResNamespace] = []

    for _ in range(namespace_count):
        ns_hash, ns_name = _read_text_key(stream, version)
        (key_count,) = struct.unpack("<I", stream.read(4))
        ns_obj = LocResNamespace(name=ns_name, name_hash=ns_hash)
        for _ in range(key_count):
            key_hash, key_name = _read_text_key(stream, version)
            (source_hash,) = struct.unpack("<I", stream.read(4))
            if version >= LocResVersion.COMPACT:
                (str_index,) = struct.unpack("<i", stream.read(4))
                if str_index < 0 or str_index >= len(localized_strings):
                    raise ValueError(
                        f"String index {str_index} out of range (table size {len(localized_strings)})"
                    )
                text = localized_strings[str_index]
            else:
                text = _read_fstring(stream)
            ns_obj.entries.append(
                LocResEntry(
                    namespace=ns_name,
                    key=key_name,
                    text=text,
                    source_string_hash=source_hash,
                    key_hash=key_hash,
                )
            )
        namespaces.append(ns_obj)

    return LocResFile(version=version, namespaces=namespaces)


def serialize_locres(locres: LocResFile) -> bytes:
    """Serialize a `LocResFile` back into a valid UE4 `.locres` binary."""
    version = locres.version
    out = io.BytesIO()

    if version == LocResVersion.LEGACY:
        out.write(struct.pack("<I", len(locres.namespaces)))
        for ns in locres.namespaces:
            _write_fstring(out, ns.name)
            out.write(struct.pack("<I", len(ns.entries)))
            for entry in ns.entries:
                _write_fstring(out, entry.key)
                out.write(struct.pack("<I", entry.source_string_hash & 0xFFFFFFFF))
                _write_fstring(out, entry.text)
        return out.getvalue()

    # Build deduplicated string table and refcounts
    string_to_idx: dict[str, int] = {}
    string_list: list[str] = []
    refcounts: list[int] = []
    total_entries = 0

    for ns in locres.namespaces:
        for entry in ns.entries:
            total_entries += 1
            idx = string_to_idx.get(entry.text)
            if idx is None:
                idx = len(string_list)
                string_to_idx[entry.text] = idx
                string_list.append(entry.text)
                refcounts.append(1)
            else:
                refcounts[idx] += 1

    # Header
    out.write(LOCRES_MAGIC)
    out.write(struct.pack("<B", int(version)))
    offset_placeholder_pos = out.tell()
    out.write(struct.pack("<q", 0))  # LocalizedStringArrayOffset placeholder

    if version >= LocResVersion.OPTIMIZED:
        out.write(struct.pack("<I", total_entries))

    out.write(struct.pack("<I", len(locres.namespaces)))
    for ns in locres.namespaces:
        _write_text_key(out, version, ns.name_hash, ns.name)
        out.write(struct.pack("<I", len(ns.entries)))
        for entry in ns.entries:
            _write_text_key(out, version, entry.key_hash, entry.key)
            out.write(struct.pack("<I", entry.source_string_hash & 0xFFFFFFFF))
            out.write(struct.pack("<i", string_to_idx[entry.text]))

    # Localized string array at end
    string_array_offset = out.tell()
    out.write(struct.pack("<I", len(string_list)))
    for text, refcount in zip(string_list, refcounts):
        _write_fstring(out, text)
        if version >= LocResVersion.OPTIMIZED:
            out.write(struct.pack("<i", refcount))

    # Patch offset in header
    out.seek(offset_placeholder_pos)
    out.write(struct.pack("<q", string_array_offset))
    return out.getvalue()
