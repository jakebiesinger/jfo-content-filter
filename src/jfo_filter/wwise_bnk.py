"""Audiokinetic Wwise `.bnk` SoundBank parser/rebuilder and PCM `.wem` container codec.

Supports:
  - Parsing Wwise SoundBank chunks (`BKHD`, `DIDX`, `DATA`, `HIRC`, `STID`, etc.)
  - Extracting embedded `.wem` media entries by numeric Wwise ShortID
  - Replacing one or more `.wem` payloads inside a `.bnk` while maintaining 16-byte
    DATA chunk alignment and updating `DIDX` offsets/sizes (and preserving all other
    chunks verbatim)
  - Reading & writing uncompressed PCM RIFF/WAVE `.wem` containers natively in pure Python
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass, field
from pathlib import Path

WWISE_DATA_ALIGNMENT = 16


@dataclass
class BnkChunk:
    tag: bytes  # 4-byte ASCII tag, e.g. b"BKHD", b"DIDX", b"DATA", b"HIRC"
    data: bytes


@dataclass
class DidxEntry:
    wem_id: int
    offset: int
    size: int


@dataclass
class WwiseSoundBank:
    chunks: list[BnkChunk] = field(default_factory=list)
    bank_version: int = 0
    bank_id: int = 0
    embedded_wems: dict[int, bytes] = field(default_factory=dict)
    wem_order: list[int] = field(default_factory=list)

    @classmethod
    def from_bytes(cls, data: bytes) -> "WwiseSoundBank":
        return parse_bnk(data)

    @classmethod
    def from_file(cls, path: str | Path) -> "WwiseSoundBank":
        return parse_bnk(Path(path).read_bytes())

    def replace_wem(self, wem_id: int, new_wem_bytes: bytes) -> None:
        if wem_id not in self.embedded_wems:
            raise KeyError(f"WEM ID {wem_id} not found in SoundBank {self.bank_id}")
        self.embedded_wems[wem_id] = new_wem_bytes

    def to_bytes(self) -> bytes:
        return serialize_bnk(self)

    def write_file(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.to_bytes())


def parse_bnk(data: bytes) -> WwiseSoundBank:
    """Parse a Wwise `.bnk` SoundBank binary buffer."""
    if len(data) < 8 or data[:4] != b"BKHD":
        raise ValueError("Not a valid Wwise .bnk SoundBank (missing BKHD header)")

    stream = io.BytesIO(data)
    chunks: list[BnkChunk] = []
    didx_entries: list[DidxEntry] = []
    data_payload = b""
    bank_version = 0
    bank_id = 0

    while stream.tell() + 8 <= len(data):
        tag = stream.read(4)
        (chunk_size,) = struct.unpack("<I", stream.read(4))
        chunk_data = stream.read(chunk_size)
        if len(chunk_data) < chunk_size:
            raise ValueError(f"Truncated Wwise .bnk chunk {tag!r}: expected {chunk_size} bytes")
        chunks.append(BnkChunk(tag=tag, data=chunk_data))

        if tag == b"BKHD" and len(chunk_data) >= 8:
            bank_version, bank_id = struct.unpack_from("<II", chunk_data, 0)
        elif tag == b"DIDX":
            if len(chunk_data) % 12 != 0:
                raise ValueError(f"Invalid DIDX chunk size: {len(chunk_data)}")
            for pos in range(0, len(chunk_data), 12):
                wem_id, offset, size = struct.unpack_from("<III", chunk_data, pos)
                didx_entries.append(DidxEntry(wem_id=wem_id, offset=offset, size=size))
        elif tag == b"DATA":
            data_payload = chunk_data

    embedded_wems: dict[int, bytes] = {}
    wem_order: list[int] = []
    for entry in didx_entries:
        end = entry.offset + entry.size
        if end > len(data_payload):
            raise ValueError(
                f"DIDX entry {entry.wem_id} exceeds DATA chunk bounds ({end} > {len(data_payload)})"
            )
        embedded_wems[entry.wem_id] = data_payload[entry.offset : end]
        wem_order.append(entry.wem_id)

    return WwiseSoundBank(
        chunks=chunks,
        bank_version=bank_version,
        bank_id=bank_id,
        embedded_wems=embedded_wems,
        wem_order=wem_order,
    )


def serialize_bnk(bank: WwiseSoundBank) -> bytes:
    """Serialize a `WwiseSoundBank` with rebuilt 16-byte-aligned DIDX & DATA chunks."""
    new_didx = io.BytesIO()
    new_data = bytearray()

    for idx, wem_id in enumerate(bank.wem_order):
        wem_bytes = bank.embedded_wems[wem_id]
        offset = len(new_data)
        new_didx.write(struct.pack("<III", wem_id, offset, len(wem_bytes)))
        new_data.extend(wem_bytes)
        # Pad between entries to 16-byte boundary (Wwise standard alignment)
        if idx + 1 < len(bank.wem_order):
            rem = len(new_data) % WWISE_DATA_ALIGNMENT
            if rem != 0:
                new_data.extend(b"\x00" * (WWISE_DATA_ALIGNMENT - rem))

    didx_bytes = new_didx.getvalue()
    data_bytes = bytes(new_data)

    out = io.BytesIO()
    for chunk in bank.chunks:
        if chunk.tag == b"DIDX":
            out.write(b"DIDX")
            out.write(struct.pack("<I", len(didx_bytes)))
            out.write(didx_bytes)
        elif chunk.tag == b"DATA":
            out.write(b"DATA")
            out.write(struct.pack("<I", len(data_bytes)))
            out.write(data_bytes)
        else:
            out.write(chunk.tag)
            out.write(struct.pack("<I", len(chunk.data)))
            out.write(chunk.data)

    return out.getvalue()


def build_minimal_bnk(
    wems: dict[int, bytes],
    *,
    bank_version: int = 134,
    bank_id: int = 123456789,
    extra_chunks: list[BnkChunk] | None = None,
) -> WwiseSoundBank:
    """Construct a valid Wwise `.bnk` SoundBank from a map of `{wem_id: wem_bytes}`."""
    bkhd_data = struct.pack("<IIII", bank_version, bank_id, 0, 0)
    chunks = [
        BnkChunk(tag=b"BKHD", data=bkhd_data),
        BnkChunk(tag=b"DIDX", data=b""),
        BnkChunk(tag=b"DATA", data=b""),
    ]
    if extra_chunks:
        chunks.extend(extra_chunks)
    bank = WwiseSoundBank(
        chunks=chunks,
        bank_version=bank_version,
        bank_id=bank_id,
        embedded_wems=dict(wems),
        wem_order=list(wems.keys()),
    )
    # Re-parse serialized bytes so chunk payloads match
    return parse_bnk(bank.to_bytes())


# --- Native Wwise PCM .wem container helpers ---


@dataclass
class PcmAudio:
    sample_rate: int
    channels: int
    sample_width: int  # bytes per sample (typically 2 for int16)
    samples: list[float]  # Interleaved normalized float samples in [-1.0, 1.0]

    @property
    def num_frames(self) -> int:
        return len(self.samples) // max(1, self.channels)

    @property
    def duration_s(self) -> float:
        return self.num_frames / float(self.sample_rate) if self.sample_rate else 0.0

    def to_mono(self) -> list[float]:
        if self.channels == 1:
            return list(self.samples)
        frames = self.num_frames
        ch = self.channels
        mono: list[float] = []
        for i in range(frames):
            base = i * ch
            mono.append(sum(self.samples[base : base + ch]) / ch)
        return mono


def encode_pcm_wem(audio: PcmAudio) -> bytes:
    """Encode `PcmAudio` as a Wwise-compatible RIFF/WAVE 16-bit PCM `.wem` container.

    Audiokinetic Wwise natively plays uncompressed 16-bit PCM RIFF `.wem` files
    (format tag `0xFFFE` / WAVE_FORMAT_EXTENSIBLE or `0x0001` PCM) without requiring
    proprietary Wwise Vorbis re-encoding.
    """
    sample_width = 2
    channels = audio.channels
    sample_rate = audio.sample_rate
    block_align = channels * sample_width
    byte_rate = sample_rate * block_align

    pcm_buf = bytearray(len(audio.samples) * 2)
    for idx, sample in enumerate(audio.samples):
        clamped = max(-1.0, min(1.0, sample))
        val = int(round(clamped * 32767.0))
        val = max(-32768, min(32767, val))
        struct.pack_into("<h", pcm_buf, idx * 2, val)

    # Wwise PCM fmt chunk (24 bytes with cbSize=6 and channel mask — standard Wwise PCM .wem layout)
    channel_mask = 0x0004 if channels == 1 else 0x0003
    fmt_chunk = struct.pack(
        "<HHIIHHHHHI",
        0xFFFE,         # WAVE_FORMAT_EXTENSIBLE (Wwise PCM)
        channels,
        sample_rate,
        byte_rate,
        block_align,
        16,             # bits per sample
        6,              # cbSize (Wwise compact extensible header)
        0,              # reserved / valid bits
        channel_mask & 0xFFFF,
        0,
    )[:24]

    data_bytes = bytes(pcm_buf)
    riff_payload_size = 4 + (8 + len(fmt_chunk)) + (8 + len(data_bytes))

    out = io.BytesIO()
    out.write(b"RIFF")
    out.write(struct.pack("<I", riff_payload_size))
    out.write(b"WAVE")
    out.write(b"fmt ")
    out.write(struct.pack("<I", len(fmt_chunk)))
    out.write(fmt_chunk)
    out.write(b"data")
    out.write(struct.pack("<I", len(data_bytes)))
    out.write(data_bytes)
    return out.getvalue()


def decode_pcm_wem(data: bytes) -> PcmAudio:
    """Decode an uncompressed PCM RIFF/WAVE `.wem` or `.wav` buffer natively.

    Raises `NotImplementedError` if the `.wem` uses a compressed Wwise codec
    (such as Wwise Vorbis `0xFFFF` or ADPCM), signaling the pipeline to use
    `vgmstream-cli` / `ww2ogg` + `ffmpeg`.
    """
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("Not a valid RIFF/WAVE .wem container")

    pos = 12
    fmt_tag = None
    channels = 1
    sample_rate = 48000
    bits_per_sample = 16
    raw_audio = b""

    while pos + 8 <= len(data):
        tag = data[pos : pos + 4]
        (size,) = struct.unpack_from("<I", data, pos + 4)
        body_start = pos + 8
        body_end = body_start + size
        if body_end > len(data):
            break
        body = data[body_start:body_end]
        if tag == b"fmt " and len(body) >= 16:
            fmt_tag, channels, sample_rate, _byte_rate, _align, bits_per_sample = struct.unpack_from(
                "<HHIIHH", body, 0
            )
        elif tag == b"data":
            raw_audio = body
        pos = body_end + (size % 2)

    if fmt_tag is None:
        raise ValueError("Missing fmt chunk in .wem/.wav file")
    if fmt_tag not in (0x0001, 0xFFFE):
        raise NotImplementedError(
            f"Compressed Wwise .wem codec (format tag 0x{fmt_tag:04X}) requires "
            "`vgmstream-cli` or `ww2ogg` for decoding."
        )
    if bits_per_sample != 16:
        raise NotImplementedError(f"Unsupported PCM bit depth: {bits_per_sample}")

    count = len(raw_audio) // 2
    ints = struct.unpack(f"<{count}h", raw_audio[: count * 2])
    samples = [v / 32768.0 for v in ints]
    return PcmAudio(
        sample_rate=sample_rate,
        channels=channels,
        sample_width=2,
        samples=samples,
    )
