"""Tests for Wwise `.bnk` SoundBank parsing/rebuilding and native PCM `.wem` codec."""

import math
import struct

from jfo_filter.wwise_bnk import (
    BnkChunk,
    PcmAudio,
    WwiseSoundBank,
    build_minimal_bnk,
    decode_pcm_wem,
    encode_pcm_wem,
)


def _tone(freq_hz: float, dur_s: float = 0.2, sr: int = 16000) -> PcmAudio:
    n = int(sr * dur_s)
    samples = [0.5 * math.sin(2.0 * math.pi * freq_hz * i / sr) for i in range(n)]
    return PcmAudio(sample_rate=sr, channels=1, sample_width=2, samples=samples)


def test_pcm_wem_round_trip():
    src = _tone(440.0, dur_s=0.1, sr=24000)
    wem = encode_pcm_wem(src)
    assert wem[:4] == b"RIFF"
    assert wem[8:12] == b"WAVE"

    dec = decode_pcm_wem(wem)
    assert dec.sample_rate == 24000
    assert dec.channels == 1
    assert dec.num_frames == src.num_frames
    # 16-bit quantization tolerance
    max_err = max(abs(a - b) for a, b in zip(src.samples, dec.samples))
    assert max_err < 1e-3


def test_bnk_extract_replace_and_alignment():
    wem1 = encode_pcm_wem(_tone(300.0, 0.1))
    wem2 = encode_pcm_wem(_tone(600.0, 0.15))
    hirc_payload = b"\x01\x00\x00\x00" + b"HIRC_DATA_VERBATIM"

    bank = build_minimal_bnk(
        {1001: wem1, 1002: wem2},
        bank_version=134,
        bank_id=987654,
        extra_chunks=[BnkChunk(tag=b"HIRC", data=hirc_payload)],
    )
    assert bank.bank_version == 134
    assert bank.bank_id == 987654
    assert bank.embedded_wems[1001] == wem1
    assert bank.embedded_wems[1002] == wem2

    # Replace wem1 with a differently sized wem (must shift wem2 offset & keep 16-byte alignment)
    replacement = encode_pcm_wem(_tone(0.0, 0.25))
    bank.replace_wem(1001, replacement)
    rebuilt_bytes = bank.to_bytes()

    reloaded = WwiseSoundBank.from_bytes(rebuilt_bytes)
    assert reloaded.embedded_wems[1001] == replacement
    assert reloaded.embedded_wems[1002] == wem2

    # Verify HIRC preserved verbatim
    hirc_chunks = [c for c in reloaded.chunks if c.tag == b"HIRC"]
    assert len(hirc_chunks) == 1
    assert hirc_chunks[0].data == hirc_payload

    # Verify DIDX second entry offset is 16-byte aligned
    didx = [c for c in reloaded.chunks if c.tag == b"DIDX"][0].data
    _id2, offset2, size2 = struct.unpack_from("<III", didx, 12)
    assert offset2 % 16 == 0
    assert size2 == len(wem2)
