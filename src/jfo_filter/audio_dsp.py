"""Pure-Python Audio DSP: Profanity Censoring & Acoustic Human Scream Detection/Removal.

Features:
  - Smooth cosine-ramped censoring over arbitrary `(start_s, end_s)` intervals:
      * `silence`   — full mute preserving exact sample duration
      * `attenuate` — smooth gain reduction (e.g. -36 dB)
      * `bleep`     — classic 1 kHz censor tone
      * `bd1_chirp` — synthesized Star Wars BD-1 droid harmonic chirp
  - Psychoacoustic human scream detector (inspired by Arnal et al. 2015):
      * RMS vocal loudness gating
      * Elevated vocal fundamental frequency (F0 in 280-1400 Hz via normalized autocorrelation)
      * Acoustic roughness: 30-150 Hz amplitude modulation power spectrum ratio
      * Vocal scream formant ratio (1.0-4.5 kHz) and Wiener spectral flatness (rejects broadband noise/explosions)
      * Hysteresis segmentation supporting full-clip muting (`mute_clip`) or surgical segment ducking (`duck_segments`)
"""

from __future__ import annotations

import cmath
import math
import struct
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jfo_filter.wwise_bnk import PcmAudio


@dataclass
class TimeInterval:
    start_s: float
    end_s: float
    label: str = ""
    confidence: float = 1.0


@dataclass
class ScreamDetectionResult:
    is_scream_clip: bool
    peak_score: float
    voiced_scream_coverage: float
    intervals: list[TimeInterval] = field(default_factory=list)
    recommended_action: str = "none"  # "none", "mute_clip", "duck_segments", "attenuate_clip"


# --- WAV File I/O ---


def read_wav(path: str | Path) -> PcmAudio:
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    if sample_width != 2:
        raise ValueError(f"Expected 16-bit PCM WAV, got {sample_width * 8}-bit")
    count = len(raw) // 2
    ints = struct.unpack(f"<{count}h", raw)
    return PcmAudio(
        sample_rate=sample_rate,
        channels=channels,
        sample_width=2,
        samples=[v / 32768.0 for v in ints],
    )


def write_wav(path: str | Path, audio: PcmAudio) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = bytearray(len(audio.samples) * 2)
    for i, s in enumerate(audio.samples):
        v = int(round(max(-1.0, min(1.0, s)) * 32767.0))
        v = max(-32768, min(32767, v))
        struct.pack_into("<h", raw, i * 2, v)
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(audio.channels)
        wf.setsampwidth(2)
        wf.setframerate(audio.sample_rate)
        wf.writeframes(bytes(raw))


# --- Pure-Python Radix-2 FFT ---


def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def fft_radix2(signal: list[float]) -> list[complex]:
    """Iterative Cooley-Tukey radix-2 FFT (zero-pads to power of 2)."""
    n = _next_pow2(len(signal))
    x = [complex(v, 0.0) for v in signal] + [0j] * (n - len(signal))

    # Bit-reversal permutation
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            x[i], x[j] = x[j], x[i]

    length = 2
    while length <= n:
        half = length >> 1
        ang = -2.0 * math.pi / length
        wlen = cmath.exp(1j * ang)
        for i in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(half):
                u = x[i + k]
                v = x[i + k + half] * w
                x[i + k] = u + v
                x[i + k + half] = u - v
                w *= wlen
        length <<= 1
    return x


# --- Profanity & Scream Censoring DSP ---


def _db_to_linear(db: float) -> float:
    return 10.0 ** (db / 20.0)


def _cosine_envelope(frame_idx: int, start_frame: int, end_frame: int, fade_frames: int) -> float:
    """Return 1.0 inside the censor region, smoothly ramping 0->1 at edges."""
    if frame_idx < start_frame or frame_idx >= end_frame:
        return 0.0
    if fade_frames <= 1:
        return 1.0
    dist_start = frame_idx - start_frame
    dist_end = (end_frame - 1) - frame_idx
    eff_fade = min(fade_frames, max(1, (end_frame - start_frame) // 2))
    if dist_start < eff_fade:
        return 0.5 * (1.0 - math.cos(math.pi * dist_start / eff_fade))
    if dist_end < eff_fade:
        return 0.5 * (1.0 - math.cos(math.pi * dist_end / eff_fade))
    return 1.0


def _synthesize_replacement_sample(
    t: float,
    rel_pos: float,
    mode: str,
    bleep_freq_hz: float,
    bleep_amp: float,
) -> float:
    if mode == "bleep":
        return bleep_amp * math.sin(2.0 * math.pi * bleep_freq_hz * t)
    if mode == "bd1_chirp":
        # Two-syllable Star Wars astromech / BD-1 inspired harmonic chirp
        # Sweeps smoothly up then down with a bright second harmonic
        phase_mod = math.sin(math.pi * rel_pos)
        freq = 1350.0 + 1150.0 * phase_mod + 280.0 * math.sin(4.0 * math.pi * rel_pos)
        carrier = math.sin(2.0 * math.pi * freq * t)
        harmonic = 0.35 * math.sin(2.0 * math.pi * (freq * 1.5) * t)
        syllable_env = 0.65 + 0.35 * math.cos(2.0 * math.pi * 2.0 * rel_pos)
        return bleep_amp * 0.85 * syllable_env * (carrier + harmonic)
    return 0.0


def apply_audio_censor(
    audio: PcmAudio,
    intervals: list[TimeInterval],
    *,
    mode: str = "silence",
    bleep_frequency_hz: float = 1000.0,
    bleep_db: float = -14.0,
    attenuation_db: float = -36.0,
    fade_ms: float = 15.0,
) -> PcmAudio:
    """Apply censoring (`silence`, `attenuate`, `bleep`, `bd1_chirp`) over time intervals."""
    if not intervals:
        return PcmAudio(
            sample_rate=audio.sample_rate,
            channels=audio.channels,
            sample_width=audio.sample_width,
            samples=list(audio.samples),
        )

    sr = audio.sample_rate
    ch = audio.channels
    n_frames = audio.num_frames
    fade_frames = max(1, int(round(sr * fade_ms / 1000.0)))
    bleep_amp = _db_to_linear(bleep_db)
    atten_gain = _db_to_linear(attenuation_db)

    out = list(audio.samples)

    for iv in intervals:
        start_f = max(0, int(round(iv.start_s * sr)))
        end_f = min(n_frames, int(round(iv.end_s * sr)))
        if end_f <= start_f:
            continue
        span = max(1, end_f - start_f)

        for frame in range(start_f, end_f):
            env = _cosine_envelope(frame, start_f, end_f, fade_frames)
            t = frame / float(sr)
            rel_pos = (frame - start_f) / float(span)

            if mode == "attenuate":
                gain = 1.0 - env * (1.0 - atten_gain)
                for c in range(ch):
                    out[frame * ch + c] *= gain
            elif mode == "silence":
                gain = 1.0 - env
                for c in range(ch):
                    out[frame * ch + c] *= gain
            else:
                # bleep / bd1_chirp crossfade
                synth = _synthesize_replacement_sample(
                    t, rel_pos, mode, bleep_frequency_hz, bleep_amp
                )
                for c in range(ch):
                    idx = frame * ch + c
                    out[idx] = out[idx] * (1.0 - env) + synth * env

    return PcmAudio(
        sample_rate=audio.sample_rate,
        channels=audio.channels,
        sample_width=audio.sample_width,
        samples=out,
    )


def create_silent_audio(sample_rate: int, channels: int, duration_s: float) -> PcmAudio:
    """Generate a silent `PcmAudio` buffer of exact duration."""
    n_frames = max(1, int(round(sample_rate * duration_s)))
    return PcmAudio(
        sample_rate=sample_rate,
        channels=channels,
        sample_width=2,
        samples=[0.0] * (n_frames * channels),
    )


# --- Acoustic Human Scream Detector ---


def _downsample_mono(mono: list[float], orig_sr: int, target_sr: int = 16000) -> tuple[list[float], int]:
    if orig_sr <= target_sr:
        return mono, orig_sr
    step = max(1, int(round(orig_sr / float(target_sr))))
    # Simple boxcar anti-aliasing average before decimation
    decimated: list[float] = []
    n = len(mono)
    for i in range(0, n - step + 1, step):
        decimated.append(sum(mono[i : i + step]) / step)
    return decimated, orig_sr // step


def _estimate_pitch_and_periodicity(
    frame: list[float], sr: int, min_hz: float = 80.0, max_hz: float = 1500.0
) -> tuple[float, float]:
    """Normalized autocorrelation pitch estimator returning `(f0_hz, periodicity_strength)`."""
    n = len(frame)
    energy = sum(x * x for x in frame)
    if energy < 1e-9:
        return 0.0, 0.0

    min_lag = max(2, int(sr / max_hz))
    max_lag = min(n // 2, int(sr / min_hz))
    if max_lag <= min_lag:
        return 0.0, 0.0

    best_lag = min_lag
    best_corr = -1.0
    for lag in range(min_lag, max_lag + 1):
        num = 0.0
        e1 = 0.0
        e2 = 0.0
        limit = n - lag
        for i in range(limit):
            a = frame[i]
            b = frame[i + lag]
            num += a * b
            e1 += a * a
            e2 += b * b
        denom = math.sqrt(e1 * e2)
        corr = (num / denom) if denom > 1e-12 else 0.0
        if corr > best_corr:
            best_corr = corr
            best_lag = lag

    f0 = sr / float(best_lag) if best_lag > 0 else 0.0
    return f0, max(0.0, best_corr)


def _compute_roughness_ratio(frame: list[float], sr: int) -> float:
    """Estimate acoustic roughness: 30-150 Hz amplitude modulation energy ratio.

    Scientifically (Arnal et al. 2015), human screams strongly populate the 30-150 Hz
    modulation power spectrum (MPS) band due to nonlinear vocal fold vibration, whereas
    normal speech sits around 3-8 Hz and steady tones have near-zero modulation.
    """
    # Downsample full-wave-rectified envelope to ~1000 Hz so 30-150 Hz is cleanly resolved
    env_step = max(1, sr // 1000)
    env_sr = sr / float(env_step)
    env: list[float] = []
    for i in range(0, len(frame) - env_step + 1, env_step):
        env.append(sum(abs(x) for x in frame[i : i + env_step]) / env_step)

    if len(env) < 16:
        return 0.0

    mean_env = sum(env) / len(env)
    if mean_env < 1e-7:
        return 0.0
    centered = [(v - mean_env) / mean_env for v in env]
    n_fft = _next_pow2(max(64, len(centered)))
    spec = fft_radix2(centered + [0.0] * (n_fft - len(centered)))

    rough_power = 0.0
    total_power = 0.0
    half = n_fft // 2
    for k in range(1, half):
        freq = k * env_sr / n_fft
        p = (spec[k].real ** 2) + (spec[k].imag ** 2)
        if freq <= 300.0:
            total_power += p
        if 30.0 <= freq <= 150.0:
            rough_power += p

    # Also scale by envelope modulation depth so unmodulated sine waves score ~0
    mod_rms = math.sqrt(sum(c * c for c in centered) / len(centered))
    depth_gate = min(1.0, mod_rms / 0.18)
    if total_power < 1e-12:
        return 0.0
    return (rough_power / total_power) * depth_gate


def _compute_spectral_features(frame: list[float], sr: int) -> tuple[float, float]:
    """Return `(high_freq_vocal_ratio_1k_4.5k, wiener_spectral_flatness)`."""
    n = len(frame)
    # Apply Hann window
    windowed = [
        frame[i] * 0.5 * (1.0 - math.cos(2.0 * math.pi * i / max(1, n - 1)))
        for i in range(n)
    ]
    spec = fft_radix2(windowed)
    n_fft = len(spec)
    half = n_fft // 2

    total_energy = 0.0
    high_vocal_energy = 0.0
    log_sum = 0.0
    arith_sum = 0.0
    valid_bins = 0

    for k in range(1, half):
        freq = k * sr / float(n_fft)
        mag2 = (spec[k].real ** 2) + (spec[k].imag ** 2) + 1e-18
        total_energy += mag2
        if 1000.0 <= freq <= 4500.0:
            high_vocal_energy += mag2
        if 200.0 <= freq <= 6000.0:
            log_sum += math.log(mag2)
            arith_sum += mag2
            valid_bins += 1

    hf_ratio = (high_vocal_energy / total_energy) if total_energy > 1e-12 else 0.0
    if valid_bins > 0 and arith_sum > 1e-12:
        geo_mean = math.exp(log_sum / valid_bins)
        arith_mean = arith_sum / valid_bins
        flatness = min(1.0, geo_mean / arith_mean)
    else:
        flatness = 1.0
    return hf_ratio, flatness


def detect_human_screams(
    audio: PcmAudio,
    params: dict[str, Any],
    *,
    strategy: str = "mute_clip",
) -> ScreamDetectionResult:
    """Analyze a `PcmAudio` buffer for human screams using psychoacoustic DSP features."""
    mono_full = audio.to_mono()
    if not mono_full:
        return ScreamDetectionResult(False, 0.0, 0.0, [], "none")

    mono, sr = _downsample_mono(mono_full, audio.sample_rate, target_sr=16000)
    frame_len = max(256, int(round(sr * 0.050)))  # 50 ms frame
    hop_len = max(128, int(round(sr * 0.025)))    # 25 ms hop

    min_rms_db = float(params.get("min_rms_db", -24.0))
    min_pitch_hz = float(params.get("min_pitch_hz", 280.0))
    max_pitch_hz = float(params.get("max_pitch_hz", 1400.0))
    min_roughness = float(params.get("min_roughness_ratio", 0.10))
    min_hf_ratio = float(params.get("min_high_freq_ratio", 0.24))
    max_flatness = float(params.get("max_spectral_flatness", 0.52))
    score_thresh = float(params.get("frame_score_threshold", 0.56))
    min_dur_s = float(params.get("min_scream_duration_s", 0.20))
    clip_mute_cov = float(params.get("clip_mute_coverage", 0.50))
    pad_s = float(params.get("pad_ms", 60.0)) / 1000.0

    voiced_frames = 0
    scream_frames = 0
    peak_score = 0.0
    frame_results: list[tuple[float, float, float, bool]] = []  # (start_s, end_s, score, is_scream)

    if len(mono) < frame_len:
        mono = mono + [0.0] * (frame_len - len(mono))

    for pos in range(0, len(mono) - frame_len + 1, hop_len):
        frame = mono[pos : pos + frame_len]
        rms = math.sqrt(sum(x * x for x in frame) / len(frame))
        rms_db = 20.0 * math.log10(max(rms, 1e-9))

        start_s = pos / float(sr)
        end_s = (pos + frame_len) / float(sr)

        if rms_db < min_rms_db:
            frame_results.append((start_s, end_s, 0.0, False))
            continue

        voiced_frames += 1

        f0, periodicity = _estimate_pitch_and_periodicity(frame, sr)
        hf_ratio, flatness = _compute_spectral_features(frame, sr)
        roughness = _compute_roughness_ratio(frame, sr)

        # Reject broadband noise / explosions (too flat & non-periodic)
        if flatness > max_flatness and periodicity < 0.35:
            frame_results.append((start_s, end_s, 0.0, False))
            continue

        # Individual normalized feature scores in [0, 1]
        loudness_score = min(1.0, max(0.0, (rms_db - min_rms_db) / 18.0))

        if min_pitch_hz <= f0 <= max_pitch_hz and periodicity >= 0.25:
            pitch_score = min(1.0, 0.5 + 0.5 * periodicity)
        else:
            pitch_score = 0.0

        roughness_score = min(1.0, roughness / max(min_roughness * 2.0, 1e-6))
        hf_score = min(1.0, hf_ratio / max(min_hf_ratio * 2.0, 1e-6))
        tonality_score = min(1.0, max(0.0, (max_flatness - flatness) / max(max_flatness, 1e-6)))

        # Require both elevated vocal pitch AND either roughness or high-frequency vocal energy
        if pitch_score == 0.0:
            score = 0.0
        else:
            score = (
                0.28 * pitch_score
                + 0.30 * roughness_score
                + 0.22 * hf_score
                + 0.12 * loudness_score
                + 0.08 * tonality_score
            )
            # Gate out pure calm sine tones (zero roughness)
            if roughness < min_roughness * 0.45:
                score *= 0.45

        peak_score = max(peak_score, score)
        is_scream = score >= score_thresh
        if is_scream:
            scream_frames += 1
        frame_results.append((start_s, end_s, score, is_scream))

    # Merge contiguous scream frames into intervals
    raw_intervals: list[TimeInterval] = []
    cur_start: float | None = None
    cur_end: float = 0.0
    cur_max_score: float = 0.0

    for start_s, end_s, score, is_scream in frame_results:
        if is_scream:
            if cur_start is None:
                cur_start = start_s
                cur_end = end_s
                cur_max_score = score
            elif start_s <= cur_end + 0.08:
                cur_end = end_s
                cur_max_score = max(cur_max_score, score)
            else:
                if (cur_end - cur_start) >= min_dur_s:
                    raw_intervals.append(
                        TimeInterval(cur_start, cur_end, "human_scream", cur_max_score)
                    )
                cur_start = start_s
                cur_end = end_s
                cur_max_score = score
        elif cur_start is not None and start_s > cur_end + 0.08:
            if (cur_end - cur_start) >= min_dur_s:
                raw_intervals.append(
                    TimeInterval(cur_start, cur_end, "human_scream", cur_max_score)
                )
            cur_start = None

    if cur_start is not None and (cur_end - cur_start) >= min_dur_s:
        raw_intervals.append(TimeInterval(cur_start, cur_end, "human_scream", cur_max_score))

    # Pad and merge overlapping intervals
    total_dur = audio.duration_s
    padded: list[TimeInterval] = []
    for iv in raw_intervals:
        s = max(0.0, iv.start_s - pad_s)
        e = min(total_dur, iv.end_s + pad_s)
        if padded and s <= padded[-1].end_s:
            padded[-1].end_s = max(padded[-1].end_s, e)
            padded[-1].confidence = max(padded[-1].confidence, iv.confidence)
        else:
            padded.append(TimeInterval(s, e, "human_scream", iv.confidence))

    coverage = (scream_frames / float(voiced_frames)) if voiced_frames > 0 else 0.0
    is_scream_clip = len(padded) > 0

    if not is_scream_clip:
        action = "none"
    elif strategy == "duck_segments":
        action = "duck_segments"
    elif strategy == "attenuate_clip":
        action = "attenuate_clip"
    else:
        # "mute_clip": mute entire clip if mostly scream, otherwise surgically duck intervals
        if coverage >= clip_mute_cov or (total_dur <= 2.5 and coverage >= 0.30):
            action = "mute_clip"
        else:
            action = "duck_segments"

    return ScreamDetectionResult(
        is_scream_clip=is_scream_clip,
        peak_score=round(peak_score, 4),
        voiced_scream_coverage=round(coverage, 4),
        intervals=padded,
        recommended_action=action,
    )
