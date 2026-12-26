"""Tests for Audio DSP censoring (silence/attenuate/bleep/BD-1 chirp) and acoustic human scream detector."""

import math
import random

from jfo_filter.audio_dsp import (
    TimeInterval,
    apply_audio_censor,
    detect_human_screams,
)
from jfo_filter.config import load_scream_rules
from jfo_filter.wwise_bnk import PcmAudio


def _rms(samples: list[float]) -> float:
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def _synthesize_human_scream(dur_s: float = 0.8, sr: int = 16000) -> PcmAudio:
    """Synthesize a psychoacoustically realistic human scream:
    high vocal F0 (~620 Hz), strong harmonics in 1-4 kHz formant region,
    and 75 Hz nonlinear vocal roughness amplitude modulation.
    """
    n = int(sr * dur_s)
    samples: list[float] = []
    for i in range(n):
        t = i / float(sr)
        # Pitch glide typical of an agonized scream (580 -> 680 Hz)
        f0 = 600.0 + 70.0 * math.sin(2.0 * math.pi * 1.5 * t)
        # Roughness AM in 30-150 Hz band (Arnal et al. 2015)
        rough_mod = 1.0 + 0.55 * math.sin(2.0 * math.pi * 75.0 * t) + 0.25 * math.sin(2.0 * math.pi * 115.0 * t)
        # Vocal harmonics emphasizing 1.2 - 3.6 kHz scream formants
        sig = (
            0.35 * math.sin(2.0 * math.pi * f0 * t)
            + 0.45 * math.sin(2.0 * math.pi * (2.0 * f0) * t)
            + 0.40 * math.sin(2.0 * math.pi * (3.0 * f0) * t)
            + 0.30 * math.sin(2.0 * math.pi * (4.0 * f0) * t)
            + 0.18 * math.sin(2.0 * math.pi * (5.0 * f0) * t)
        )
        samples.append(max(-0.95, min(0.95, 0.32 * rough_mod * sig)))
    return PcmAudio(sample_rate=sr, channels=1, sample_width=2, samples=samples)


def _synthesize_normal_speech(dur_s: float = 1.0, sr: int = 16000) -> PcmAudio:
    """Synthesize calm conversational voice: low F0 (~135 Hz) with 4 Hz syllabic envelope."""
    n = int(sr * dur_s)
    samples: list[float] = []
    for i in range(n):
        t = i / float(sr)
        syllable = 0.55 + 0.45 * math.sin(2.0 * math.pi * 4.0 * t)
        f0 = 135.0 + 12.0 * math.sin(2.0 * math.pi * 1.2 * t)
        sig = (
            0.65 * math.sin(2.0 * math.pi * f0 * t)
            + 0.30 * math.sin(2.0 * math.pi * 2.0 * f0 * t)
            + 0.12 * math.sin(2.0 * math.pi * 3.0 * f0 * t)
        )
        samples.append(0.28 * syllable * sig)
    return PcmAudio(sample_rate=sr, channels=1, sample_width=2, samples=samples)


def _synthesize_white_noise_explosion(dur_s: float = 0.8, sr: int = 16000) -> PcmAudio:
    rng = random.Random(42)
    n = int(sr * dur_s)
    samples = [rng.uniform(-0.5, 0.5) for _ in range(n)]
    return PcmAudio(sample_rate=sr, channels=1, sample_width=2, samples=samples)


def test_audio_censor_modes_preserve_length_and_censor_interval():
    sr = 16000
    speech = _synthesize_normal_speech(dur_s=1.0, sr=sr)
    iv = [TimeInterval(0.3, 0.6, "profanity")]

    # Silence mode zeroes the center of the interval while leaving outside intact
    silenced = apply_audio_censor(speech, iv, mode="silence", fade_ms=10.0)
    assert silenced.num_frames == speech.num_frames
    assert _rms(silenced.samples[int(0.35 * sr) : int(0.55 * sr)]) < 1e-4
    assert _rms(silenced.samples[: int(0.25 * sr)]) == _rms(speech.samples[: int(0.25 * sr)])

    # Attenuate mode reduces volume significantly
    atten = apply_audio_censor(speech, iv, mode="attenuate", attenuation_db=-30.0, fade_ms=10.0)
    orig_mid_rms = _rms(speech.samples[int(0.35 * sr) : int(0.55 * sr)])
    atten_mid_rms = _rms(atten.samples[int(0.35 * sr) : int(0.55 * sr)])
    assert atten_mid_rms < orig_mid_rms * 0.08

    # Bleep & BD-1 chirp inject audible replacement tones
    for mode in ("bleep", "bd1_chirp"):
        censored = apply_audio_censor(speech, iv, mode=mode, bleep_db=-14.0, fade_ms=10.0)
        assert censored.num_frames == speech.num_frames
        mid_rms = _rms(censored.samples[int(0.35 * sr) : int(0.55 * sr)])
        assert mid_rms > 0.05


def test_acoustic_detector_distinguishes_human_scream_from_speech_and_noise():
    rules = load_scream_rules()
    params = rules["acoustic_presets"]["balanced"]

    scream = _synthesize_human_scream(dur_s=0.8)
    speech = _synthesize_normal_speech(dur_s=1.0)
    explosion = _synthesize_white_noise_explosion(dur_s=0.8)

    res_scream = detect_human_screams(scream, params, strategy="mute_clip")
    assert res_scream.is_scream_clip, f"Expected scream detected, got {res_scream}"
    assert res_scream.recommended_action == "mute_clip"
    assert res_scream.peak_score >= params["frame_score_threshold"]

    res_speech = detect_human_screams(speech, params, strategy="mute_clip")
    assert not res_speech.is_scream_clip, f"False positive on normal speech: {res_speech}"

    res_noise = detect_human_screams(explosion, params, strategy="mute_clip")
    assert not res_noise.is_scream_clip, f"False positive on broadband noise: {res_noise}"


def test_acoustic_detector_ducks_embedded_scream_inside_longer_dialogue():
    rules = load_scream_rules()
    params = rules["acoustic_presets"]["balanced"]
    sr = 16000

    # 1.2s calm speech + 0.6s scream + 1.2s calm speech = 3.0s clip
    part1 = _synthesize_normal_speech(1.2, sr).samples
    part2 = _synthesize_human_scream(0.6, sr).samples
    part3 = _synthesize_normal_speech(1.2, sr).samples
    combined = PcmAudio(sample_rate=sr, channels=1, sample_width=2, samples=part1 + part2 + part3)

    res = detect_human_screams(combined, params, strategy="mute_clip")
    assert res.is_scream_clip
    # Because scream is only ~20% of a 3.0s dialogue clip, strategy chooses surgical duck_segments!
    assert res.recommended_action == "duck_segments"
    assert len(res.intervals) == 1
    assert 1.0 <= res.intervals[0].start_s <= 1.3
    assert 1.7 <= res.intervals[0].end_s <= 2.0
