"""Child-speech acoustic feature extraction with adaptive VAD and quality gating.

Designed for research-grade prototyping (non-diagnostic):
- Deterministic decoding via soundfile + polyphase resampling to 16 kHz.
- Zero-phase 80 Hz high-pass filtering after DC removal.
- Per-clip adaptive dual-threshold hysteresis VAD + 150 ms closure bridging
  to separate articulatory stop closures from cognitive/hesitation pauses.
- Child-tuned pYIN pitch estimation (120-600 Hz) gated by active speech and
  voicing probability, returning NaN (never 0) when pitch is unreliable.
- Active-speech-masked MFCCs (1-13), delta-MFCC dynamics, and spectral shape.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any

import librosa
import numpy as np
import pandas as pd
from scipy.signal import butter, resample_poly, sosfiltfilt
import soundfile as sf

TARGET_SAMPLE_RATE = 16000
HIGHPASS_CUTOFF_HZ = 80.0
FRAME_LENGTH_MS = 25.0
HOP_LENGTH_MS = 10.0
PYIN_FRAME_LENGTH = 1024
PYIN_FMIN_HZ = 120.0
PYIN_FMAX_HZ = 600.0
MIN_SPEECH_BURST_MS = 80.0
MIN_PAUSE_MS = 150.0
MIN_ACTIVE_FRAMES_FOR_SPECTRAL = 10
MIN_VOICED_FRAMES_FOR_PITCH = 15
MIN_VOICED_PROB_THRESHOLD = 0.05
MIN_MEDIAN_VOICED_PROB = 0.08
CLIPPING_AMPLITUDE = 0.999
N_MFCC = 13


def _load_and_condition(
    audio_path: Path,
    target_sr: int = TARGET_SAMPLE_RATE,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Decode audio deterministically, measure raw quality, resample, and high-pass."""
    raw, sr = sf.read(audio_path, dtype="float64", always_2d=True)
    if raw.size == 0 or not np.isfinite(raw).all():
        raise ValueError("empty_or_nonfinite_audio")

    mono = raw.mean(axis=1)
    dc_offset = float(np.mean(mono))
    centered = mono - dc_offset
    peak = float(np.max(np.abs(centered)))
    if peak == 0.0:
        raise ValueError("silent_audio")

    rms_total = float(np.sqrt(np.mean(centered**2)))
    raw_metrics = {
        "raw_sample_rate": int(sr),
        "raw_channels": int(raw.shape[1]),
        "duration_seconds": float(len(mono) / sr),
        "dc_offset": dc_offset,
        "peak_dbfs": float(20.0 * np.log10(peak + 1e-12)),
        "crest_factor_db": float(20.0 * np.log10((peak + 1e-12) / (rms_total + 1e-12))),
        "clipping_fraction": float(np.mean(np.abs(mono) >= CLIPPING_AMPLITUDE)),
    }

    if sr != target_sr:
        divisor = math.gcd(int(sr), target_sr)
        resampled = resample_poly(centered, target_sr // divisor, int(sr) // divisor)
    else:
        resampled = centered

    sos = butter(4, HIGHPASS_CUTOFF_HZ, btype="highpass", fs=target_sr, output="sos")
    conditioned = sosfiltfilt(sos, resampled).astype(np.float32)
    if not np.isfinite(conditioned).all() or float(np.max(np.abs(conditioned))) == 0.0:
        raise ValueError("silent_after_highpass")

    return conditioned, raw_metrics


def _runs_from_mask(mask: np.ndarray) -> list[tuple[int, int, bool]]:
    """Convert a 1D boolean array into (start_idx, end_idx_exclusive, value) runs."""
    if len(mask) == 0:
        return []
    changes = np.flatnonzero(mask[1:] != mask[:-1]) + 1
    starts = np.concatenate(([0], changes))
    ends = np.concatenate((changes, [len(mask)]))
    return [(int(s), int(e), bool(mask[s])) for s, e in zip(starts, ends)]


def _compute_vad_and_pauses(
    y: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Run adaptive dual-threshold hysteresis VAD and extract pause kinematics."""
    frame_length = int(round(FRAME_LENGTH_MS * sr / 1000.0))
    hop_length = int(round(HOP_LENGTH_MS * sr / 1000.0))
    frame_dur_s = hop_length / sr

    rms = librosa.feature.rms(y=y, frame_length=frame_length, hop_length=hop_length)[0]
    flatness = librosa.feature.spectral_flatness(
        y=y, n_fft=512, hop_length=hop_length, win_length=frame_length
    )[0]
    n_frames = min(len(rms), len(flatness))
    rms = rms[:n_frames]
    flatness = flatness[:n_frames]

    rms_db = 20.0 * np.log10(rms + 1e-12)
    noise_floor_db = float(np.percentile(rms_db, 10))
    speech_level_db = float(np.percentile(rms_db, 90))
    snr_raw_db = float(max(0.0, speech_level_db - noise_floor_db))

    # If a clip contains continuous speech with <10% silence frames, p10 tracks speech
    # rather than background noise. Distinguish tonal continuous speech via flatness.
    continuous_tonal_speech = (
        snr_raw_db < 4.0 and speech_level_db > -45.0 and float(np.median(flatness)) < 0.35
    )
    if continuous_tonal_speech:
        high_thresh_db = speech_level_db - 18.0
        low_thresh_db = speech_level_db - 22.0
        snr_proxy_db: float = float("nan")
    else:
        snr_proxy_db = snr_raw_db
        high_thresh_db = noise_floor_db + max(6.0, 0.35 * snr_proxy_db)
        low_thresh_db = noise_floor_db + max(3.0, 0.18 * snr_proxy_db)

    # Hysteresis state machine: enter speech at high threshold + non-noise flatness,
    # stay active while energy remains above the lower continuation threshold.
    raw_mask = np.zeros(n_frames, dtype=bool)
    in_speech = False
    for idx in range(n_frames):
        if in_speech:
            if rms_db[idx] >= low_thresh_db:
                raw_mask[idx] = True
            else:
                in_speech = False
        else:
            if rms_db[idx] >= high_thresh_db and flatness[idx] < 0.70:
                in_speech = True
                raw_mask[idx] = True

    # 1. Bridge brief silent gaps (< 150 ms) that represent consonant stop closures.
    min_pause_frames = int(math.ceil(MIN_PAUSE_MS / HOP_LENGTH_MS))
    bridged = raw_mask.copy()
    runs = _runs_from_mask(bridged)
    for run_idx, (start, end, is_speech) in enumerate(runs):
        has_speech_neighbors = 0 < run_idx < len(runs) - 1
        if not is_speech and has_speech_neighbors and (end - start) < min_pause_frames:
            bridged[start:end] = True

    # 2. Remove isolated transient clicks/pops (< 80 ms) from the speech mask.
    min_burst_frames = int(math.ceil(MIN_SPEECH_BURST_MS / HOP_LENGTH_MS))
    cleaned = bridged.copy()
    for start, end, is_speech in _runs_from_mask(cleaned):
        if is_speech and (end - start) < min_burst_frames:
            cleaned[start:end] = False

    final_runs = _runs_from_mask(cleaned)
    speech_bursts = [(s, e) for s, e, val in final_runs if val]

    internal_pauses_ms: list[float] = []
    if len(speech_bursts) >= 2:
        for (_, prev_end), (next_start, _) in zip(speech_bursts[:-1], speech_bursts[1:]):
            gap_ms = (next_start - prev_end) * HOP_LENGTH_MS
            if gap_ms >= MIN_PAUSE_MS:
                internal_pauses_ms.append(float(gap_ms))

    speech_frames = int(cleaned.sum())
    total_frames = max(1, n_frames)
    speech_duration_s = float(speech_frames * frame_dur_s)
    total_analyzed_s = float(total_frames * frame_dur_s)
    burst_durations_ms = [(e - s) * HOP_LENGTH_MS for s, e in speech_bursts]

    vad_metrics = {
        "noise_floor_dbfs": noise_floor_db,
        "speech_level_dbfs": speech_level_db,
        "snr_proxy_db": snr_proxy_db,
        "active_speech_ratio": float(speech_frames / total_frames),
        "speech_duration_s": speech_duration_s,
        "non_speech_duration_s": float(max(0.0, total_analyzed_s - speech_duration_s)),
        "speech_burst_count": len(speech_bursts),
        "speech_burst_mean_ms": float(np.mean(burst_durations_ms)) if burst_durations_ms else 0.0,
        "internal_pause_count": len(internal_pauses_ms),
        "internal_pause_total_s": float(sum(internal_pauses_ms) / 1000.0),
        "internal_pause_mean_ms": float(np.mean(internal_pauses_ms))
        if internal_pauses_ms
        else 0.0,
        "internal_pause_max_ms": float(np.max(internal_pauses_ms)) if internal_pauses_ms else 0.0,
    }
    return cleaned, vad_metrics


def _extract_pitch_features(
    y: np.ndarray,
    speech_mask: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
) -> dict[str, Any]:
    """Estimate child-range F0 (120-600 Hz) via pYIN on active speech frames."""
    hop_length = int(round(HOP_LENGTH_MS * sr / 1000.0))
    f0, voiced_flag, voiced_prob = librosa.pyin(
        y,
        fmin=PYIN_FMIN_HZ,
        fmax=PYIN_FMAX_HZ,
        sr=sr,
        frame_length=PYIN_FRAME_LENGTH,
        hop_length=hop_length,
    )

    n = min(len(f0), len(speech_mask))
    f0 = f0[:n]
    voiced_flag = voiced_flag[:n]
    voiced_prob = voiced_prob[:n]
    active = speech_mask[:n]

    active_voiced = voiced_flag & active & np.isfinite(f0) & (voiced_prob >= MIN_VOICED_PROB_THRESHOLD)
    voiced_probs_active = voiced_prob[voiced_flag & active]
    median_vp = float(np.median(voiced_probs_active)) if voiced_probs_active.size else 0.0

    reliable = (
        int(active_voiced.sum()) >= MIN_VOICED_FRAMES_FOR_PITCH
        and median_vp >= MIN_MEDIAN_VOICED_PROB
    )
    active_count = max(1, int(active.sum()))

    base = {
        "voiced_frame_count": int(active_voiced.sum()),
        "voiced_fraction_of_speech": float(active_voiced.sum() / active_count),
        "voiced_prob_median": median_vp,
        "pitch_reliable": bool(reliable),
    }
    if not reliable:
        base.update(
            {
                "f0_mean_hz": np.nan,
                "f0_median_hz": np.nan,
                "f0_std_hz": np.nan,
                "f0_iqr_hz": np.nan,
                "f0_p10_hz": np.nan,
                "f0_p90_hz": np.nan,
                "f0_range_semitones": np.nan,
            }
        )
        return base

    f0_vals = f0[active_voiced]
    p10, p25, p75, p90 = np.percentile(f0_vals, [10, 25, 75, 90])
    base.update(
        {
            "f0_mean_hz": float(np.mean(f0_vals)),
            "f0_median_hz": float(np.median(f0_vals)),
            "f0_std_hz": float(np.std(f0_vals, ddof=0)),
            "f0_iqr_hz": float(p75 - p25),
            "f0_p10_hz": float(p10),
            "f0_p90_hz": float(p90),
            "f0_range_semitones": float(12.0 * np.log2(max(p90, 1e-6) / max(p10, 1e-6))),
        }
    )
    return base


def _extract_spectral_mfcc(
    y: np.ndarray,
    speech_mask: np.ndarray,
    sr: int = TARGET_SAMPLE_RATE,
) -> tuple[dict[str, Any], bool]:
    """Extract MFCC (1-13), delta-MFCC dynamics, and spectral shape on speech frames."""
    frame_length = int(round(FRAME_LENGTH_MS * sr / 1000.0))
    hop_length = int(round(HOP_LENGTH_MS * sr / 1000.0))

    stft_mag = np.abs(
        librosa.stft(y, n_fft=512, hop_length=hop_length, win_length=frame_length)
    )
    mel_power = librosa.feature.melspectrogram(
        S=stft_mag**2, sr=sr, n_mels=40, fmin=HIGHPASS_CUTOFF_HZ, fmax=7600.0
    )
    mfcc = librosa.feature.mfcc(S=librosa.power_to_db(mel_power, ref=np.max), n_mfcc=N_MFCC)
    delta_mfcc = librosa.feature.delta(mfcc, width=5, mode="nearest")

    centroid = librosa.feature.spectral_centroid(S=stft_mag, sr=sr)[0]
    bandwidth = librosa.feature.spectral_bandwidth(S=stft_mag, sr=sr)[0]
    rolloff = librosa.feature.spectral_rolloff(S=stft_mag, sr=sr, roll_percent=0.85)[0]
    flatness = librosa.feature.spectral_flatness(S=stft_mag)[0]
    zcr = librosa.feature.zero_crossing_rate(
        y, frame_length=frame_length, hop_length=hop_length
    )[0]

    n = min(mfcc.shape[1], len(speech_mask), len(centroid), len(zcr))
    mask = speech_mask[:n]
    used_active_mask = int(mask.sum()) >= MIN_ACTIVE_FRAMES_FOR_SPECTRAL
    idx = mask if used_active_mask else np.ones(n, dtype=bool)

    features: dict[str, Any] = {
        "spectral_centroid_mean_hz": float(np.mean(centroid[:n][idx])),
        "spectral_centroid_std_hz": float(np.std(centroid[:n][idx])),
        "spectral_bandwidth_mean_hz": float(np.mean(bandwidth[:n][idx])),
        "spectral_rolloff_mean_hz": float(np.mean(rolloff[:n][idx])),
        "spectral_flatness_mean": float(np.mean(flatness[:n][idx])),
        "zcr_mean": float(np.mean(zcr[:n][idx])),
        "delta_mfcc_mean_abs_energy": float(np.mean(np.abs(delta_mfcc[:, :n][:, idx]))),
    }

    for coeff_idx in range(N_MFCC):
        vals = mfcc[coeff_idx, :n][idx]
        d_vals = delta_mfcc[coeff_idx, :n][idx]
        num = coeff_idx + 1
        features[f"mfcc_{num}_mean"] = float(np.mean(vals))
        features[f"mfcc_{num}_std"] = float(np.std(vals))
        features[f"delta_mfcc_{num}_std"] = float(np.std(d_vals))

    return features, used_active_mask


def extract_acoustic_features(
    audio_path: str | Path,
    recording_id: str | None = None,
    target_sr: int = TARGET_SAMPLE_RATE,
) -> dict[str, Any]:
    """Extract standardized child-speech acoustic features from one audio file.

    Returns a flat dictionary keyed by `recording_id` with explicit
    `extraction_status` and `quality_flags` instead of raising on bad audio.
    """
    path = Path(audio_path)
    rid = recording_id or path.stem
    record: dict[str, Any] = {
        "recording_id": rid,
        "extraction_status": "ok",
        "quality_flags": "",
        "target_sample_rate": int(target_sr),
    }

    try:
        y, raw_metrics = _load_and_condition(path, target_sr=target_sr)
        record.update(raw_metrics)

        speech_mask, vad_metrics = _compute_vad_and_pauses(y, sr=target_sr)
        record.update(vad_metrics)

        pitch_metrics = _extract_pitch_features(y, speech_mask, sr=target_sr)
        record.update(pitch_metrics)

        spectral_metrics, used_active = _extract_spectral_mfcc(y, speech_mask, sr=target_sr)
        record.update(spectral_metrics)

        flags: list[str] = []
        if raw_metrics["clipping_fraction"] > 0.005:
            flags.append("high_clipping")
        if np.isfinite(vad_metrics["snr_proxy_db"]) and vad_metrics["snr_proxy_db"] < 10.0:
            flags.append("low_snr")
        if not used_active:
            flags.append("insufficient_active_speech_fallback")
        if not pitch_metrics["pitch_reliable"]:
            flags.append("low_pitch_confidence")
        if raw_metrics["duration_seconds"] < 1.0:
            flags.append("short_clip_under_1s")
        record["quality_flags"] = ";".join(flags) if flags else "clean"

    except (OSError, ValueError, RuntimeError) as exc:
        record["extraction_status"] = "failed"
        record["quality_flags"] = f"error:{exc}"

    return record


def extract_batch(
    metadata_csv: str | Path,
    data_root: str | Path,
    output_csv: str | Path,
    target_sr: int = TARGET_SAMPLE_RATE,
) -> dict[str, Any]:
    """Run acoustic extraction over a metadata manifest and write acoustic_features.csv."""
    root = Path(data_root).resolve()
    meta = pd.read_csv(metadata_csv)
    if not {"recording_id", "audio_path"} <= set(meta.columns):
        raise ValueError("Metadata CSV must contain 'recording_id' and 'audio_path'")

    rows: list[dict[str, Any]] = []
    for _, item in meta.iterrows():
        rel = item["audio_path"]
        if pd.isna(rel) or not str(rel).strip():
            rows.append(
                {
                    "recording_id": item["recording_id"],
                    "extraction_status": "failed",
                    "quality_flags": "error:missing_audio_path",
                    "target_sample_rate": int(target_sr),
                }
            )
            continue

        rel_path = Path(str(rel))
        if rel_path.is_absolute():
            raise ValueError("audio_path entries must be relative to data_root")
        audio_file = (root / rel_path).resolve()
        if not audio_file.is_relative_to(root):
            raise ValueError("audio_path escapes data_root")

        rows.append(
            extract_acoustic_features(
                audio_file,
                recording_id=str(item["recording_id"]),
                target_sr=target_sr,
            )
        )

    out_df = pd.DataFrame(rows)
    out_path = Path(output_csv)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_df.to_csv(out_path, index=False)

    return {
        "total_recordings": len(out_df),
        "succeeded": int((out_df["extraction_status"] == "ok").sum()),
        "failed": int((out_df["extraction_status"] != "ok").sum()),
        "pitch_reliable_count": int(out_df.get("pitch_reliable", pd.Series(dtype=bool)).fillna(False).sum()),
        "output_csv": str(out_path),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--sample-rate", type=int, default=TARGET_SAMPLE_RATE)
    args = parser.parse_args()

    summary = extract_batch(
        metadata_csv=args.metadata,
        data_root=args.data_root,
        output_csv=args.output,
        target_sr=args.sample_rate,
    )
    print(summary)


if __name__ == "__main__":
    main()
