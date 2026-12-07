"""Synthetic DSP unit fixtures are software tests, never research evidence."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
import soundfile as sf

from src.features.acoustic import extract_acoustic_features, extract_batch
from src.features.compare_backends import _resolve_audio_path
from src.features.visualize import generate_plots


def _harmonic_speech_segment(
    duration_s: float,
    sr: int,
    f0_hz: float,
    amplitude: float = 0.25,
) -> np.ndarray:
    """Synthesize a voiced harmonic complex with slight vibrato to mimic child speech."""
    t = np.arange(int(round(duration_s * sr)), dtype=np.float64) / sr
    vibrato = 1.0 + 0.01 * np.sin(2.0 * np.pi * 4.5 * t)
    phase = 2.0 * np.pi * f0_hz * np.cumsum(vibrato) / sr
    signal = (
        0.65 * np.sin(phase)
        + 0.25 * np.sin(2.0 * phase)
        + 0.10 * np.sin(3.0 * phase)
    )
    fade = min(int(0.01 * sr), len(signal) // 4)
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade)
        signal[:fade] *= ramp
        signal[-fade:] *= ramp[::-1]
    return amplitude * signal


def test_child_pitch_and_pause_bridging(tmp_path):
    sr = 44100
    rng = np.random.default_rng(42)
    # 1.0s voiced -> 0.35s real pause -> 0.8s voiced -> 0.07s stop closure -> 0.6s voiced
    parts = [
        _harmonic_speech_segment(1.0, sr, 260.0),
        np.zeros(int(0.35 * sr)),
        _harmonic_speech_segment(0.8, sr, 285.0),
        np.zeros(int(0.07 * sr)),
        _harmonic_speech_segment(0.6, sr, 260.0),
    ]
    y = np.concatenate(parts) + rng.normal(0.0, 0.001, size=sum(len(p) for p in parts))
    wav = tmp_path / "child_synth.wav"
    sf.write(wav, y, sr)

    feats = extract_acoustic_features(wav, recording_id="synth:child_1")
    assert feats["extraction_status"] == "ok"
    assert feats["pitch_reliable"] is True
    assert 250.0 <= feats["f0_median_hz"] <= 295.0
    assert feats["internal_pause_count"] == 1
    assert 280.0 <= feats["internal_pause_mean_ms"] <= 430.0
    assert feats["quality_flags"] == "clean"
    assert np.isfinite(feats["mfcc_1_mean"])
    assert np.isfinite(feats["delta_mfcc_1_std"])


def test_dc_offset_and_sub_80hz_rumble_rejection(tmp_path):
    sr = 16000
    t = np.arange(int(1.6 * sr), dtype=np.float64) / sr
    voice = _harmonic_speech_segment(1.6, sr, 270.0, amplitude=0.2)
    rumble = 0.15 * np.sin(2.0 * np.pi * 40.0 * t)
    y = voice + rumble + 0.08
    wav = tmp_path / "rumble.wav"
    sf.write(wav, y, sr)

    feats = extract_acoustic_features(wav, recording_id="synth:rumble")
    assert feats["extraction_status"] == "ok"
    assert feats["dc_offset"] == pytest.approx(0.08, abs=0.01)
    assert feats["pitch_reliable"] is True
    assert 255.0 <= feats["f0_median_hz"] <= 285.0


def test_silent_and_missing_files_fail_closed(tmp_path):
    silent = tmp_path / "silent.wav"
    sf.write(silent, np.zeros(16000), 16000)

    res_silent = extract_acoustic_features(silent, recording_id="synth:silent")
    assert res_silent["extraction_status"] == "failed"
    assert res_silent["quality_flags"] == "error:silent_audio"

    res_missing = extract_acoustic_features(tmp_path / "does_not_exist.wav", recording_id="synth:miss")
    assert res_missing["extraction_status"] == "failed"
    assert res_missing["quality_flags"].startswith("error:")


def test_clipping_and_short_duration_flags(tmp_path):
    sr = 16000
    tone = _harmonic_speech_segment(0.5, sr, 250.0, amplitude=2.5)
    clipped = np.clip(tone, -1.0, 1.0)
    wav = tmp_path / "clipped.wav"
    sf.write(wav, clipped, sr, subtype="FLOAT")

    feats = extract_acoustic_features(wav, recording_id="synth:clip")
    assert feats["extraction_status"] == "ok"
    flags = set(feats["quality_flags"].split(";"))
    assert "high_clipping" in flags
    assert "short_clip_under_1s" in flags


def test_extract_batch_and_path_containment(tmp_path):
    wav = tmp_path / "raw" / "clip.wav"
    wav.parent.mkdir()
    sf.write(wav, _harmonic_speech_segment(1.2, 16000, 260.0), 16000)

    meta_csv = tmp_path / "unified_metadata.csv"
    pd.DataFrame(
        [
            {"recording_id": "rec:1", "audio_path": "raw/clip.wav"},
            {"recording_id": "rec:2", "audio_path": ""},
        ]
    ).to_csv(meta_csv, index=False)

    out_csv = tmp_path / "acoustic_features.csv"
    summary = extract_batch(meta_csv, tmp_path, out_csv)
    assert summary["total_recordings"] == 2
    assert summary["succeeded"] == 1
    assert summary["failed"] == 1

    out_df = pd.read_csv(out_csv)
    assert list(out_df["recording_id"]) == ["rec:1", "rec:2"]

    bad_csv = tmp_path / "escape.csv"
    pd.DataFrame([{"recording_id": "rec:bad", "audio_path": "../outside.wav"}]).to_csv(
        bad_csv, index=False
    )
    with pytest.raises(ValueError, match="escapes"):
        extract_batch(bad_csv, tmp_path, out_csv)


def test_compare_backend_path_containment(tmp_path):
    root = tmp_path / "data"
    root.mkdir()

    with pytest.raises(ValueError, match="escapes data_root"):
        _resolve_audio_path(root, "../outside.wav")
    with pytest.raises(ValueError, match="must be relative"):
        _resolve_audio_path(root, str(tmp_path / "outside.wav"))


def test_generate_plots_creates_two_figures(tmp_path):
    wav = tmp_path / "raw" / "clip.wav"
    wav.parent.mkdir()
    parts = [
        _harmonic_speech_segment(0.8, 16000, 260.0),
        np.zeros(int(0.25 * 16000)),
        _harmonic_speech_segment(0.8, 16000, 275.0),
    ]
    sf.write(wav, np.concatenate(parts), 16000)

    meta_csv = tmp_path / "unified_metadata.csv"
    pd.DataFrame([{"recording_id": "synth:1eb36a51", "audio_path": "raw/clip.wav"}]).to_csv(
        meta_csv, index=False
    )

    out_dir = tmp_path / "figures"
    p1, p2 = generate_plots(meta_csv, tmp_path, out_dir)
    assert p1.exists() and p1.stat().st_size > 1000
    assert p2.exists() and p2.stat().st_size > 1000
