"""Generate publication-grade acoustic diagnostics: waveform/VAD/F0 and MFCC plots."""

from __future__ import annotations

import argparse
from pathlib import Path

import librosa
import librosa.display
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from src.features.acoustic import (
    FRAME_LENGTH_MS,
    HIGHPASS_CUTOFF_HZ,
    HOP_LENGTH_MS,
    MIN_PAUSE_MS,
    MIN_VOICED_PROB_THRESHOLD,
    N_MFCC,
    PYIN_FMAX_HZ,
    PYIN_FMIN_HZ,
    TARGET_SAMPLE_RATE,
    _compute_vad_and_pauses,
    _load_and_condition,
    _runs_from_mask,
)


def _analyze_clip_frames(audio_path: Path) -> dict[str, object]:
    """Compute frame-aligned conditioned signal, VAD mask, pYIN F0, and MFCCs."""
    y, raw = _load_and_condition(audio_path, target_sr=TARGET_SAMPLE_RATE)
    speech_mask, vad = _compute_vad_and_pauses(y, sr=TARGET_SAMPLE_RATE)

    hop_length = int(round(HOP_LENGTH_MS * TARGET_SAMPLE_RATE / 1000.0))
    frame_length = int(round(FRAME_LENGTH_MS * TARGET_SAMPLE_RATE / 1000.0))

    rms = librosa.feature.rms(y=y, frame_length=frame_length, hop_length=hop_length)[0]
    rms_db = 20.0 * np.log10(rms + 1e-12)

    f0, voiced_flag, voiced_prob = librosa.pyin(
        y,
        fmin=PYIN_FMIN_HZ,
        fmax=PYIN_FMAX_HZ,
        sr=TARGET_SAMPLE_RATE,
        frame_length=1024,
        hop_length=hop_length,
    )
    stft_mag = np.abs(
        librosa.stft(y, n_fft=512, hop_length=hop_length, win_length=frame_length)
    )
    mel_power = librosa.feature.melspectrogram(
        S=stft_mag**2,
        sr=TARGET_SAMPLE_RATE,
        n_mels=40,
        fmin=HIGHPASS_CUTOFF_HZ,
        fmax=7600.0,
    )
    mfcc = librosa.feature.mfcc(S=librosa.power_to_db(mel_power, ref=np.max), n_mfcc=N_MFCC)

    n = min(len(speech_mask), len(rms_db), len(f0), mfcc.shape[1])
    speech_mask = speech_mask[:n]
    rms_db = rms_db[:n]
    f0_clean = np.where(
        voiced_flag[:n]
        & speech_mask
        & np.isfinite(f0[:n])
        & (voiced_prob[:n] >= MIN_VOICED_PROB_THRESHOLD),
        f0[:n],
        np.nan,
    )

    return {
        "y": y,
        "sr": TARGET_SAMPLE_RATE,
        "raw": raw,
        "vad": vad,
        "speech_mask": speech_mask,
        "rms_db": rms_db,
        "f0": f0_clean,
        "mfcc": mfcc[:, :n],
        "frame_times": np.arange(n) * (hop_length / TARGET_SAMPLE_RATE),
    }


def _plot_clip_waveform_and_contours(
    ax_wave: plt.Axes,
    ax_contour: plt.Axes,
    analysis: dict[str, object],
    title: str,
) -> None:
    """Plot conditioned waveform with VAD/pause spans and frame RMS + pYIN F0."""
    y = analysis["y"]
    sr = analysis["sr"]
    mask = analysis["speech_mask"]
    times = analysis["frame_times"]
    vad = analysis["vad"]
    hop_s = HOP_LENGTH_MS / 1000.0

    wave_t = np.arange(len(y)) / sr
    ax_wave.plot(wave_t, y, color="#1f2937", linewidth=0.6, alpha=0.85)

    runs = _runs_from_mask(mask)
    speech_runs = [(s, e) for s, e, val in runs if val]
    labeled_speech = False
    for s, e in speech_runs:
        ax_wave.axvspan(
            s * hop_s,
            e * hop_s,
            color="#167c80",
            alpha=0.18,
            label="Active speech (VAD)" if not labeled_speech else None,
        )
        labeled_speech = True

    labeled_pause = False
    for (_, prev_end), (next_start, _) in zip(speech_runs[:-1], speech_runs[1:]):
        if (next_start - prev_end) * HOP_LENGTH_MS >= MIN_PAUSE_MS:
            ax_wave.axvspan(
                prev_end * hop_s,
                next_start * hop_s,
                color="#cb8233",
                alpha=0.30,
                label="Internal pause (>=150 ms)" if not labeled_pause else None,
            )
            labeled_pause = True

    snr_val = vad["snr_proxy_db"]
    snr_text = f"{snr_val:.1f} dB" if np.isfinite(snr_val) else "continuous"
    ax_wave.set(
        title=f"{title} (SNR={snr_text}, pauses={vad['internal_pause_count']})",
        ylabel="Amplitude",
        xlim=(0, wave_t[-1]),
    )
    ax_wave.legend(loc="upper right", fontsize=8, frameon=True)

    ax_contour.plot(times, analysis["rms_db"], color="#2563a6", linewidth=1.1, label="RMS (dBFS)")
    ax_contour.axhline(
        vad["noise_floor_dbfs"],
        color="#6b7280",
        linestyle="--",
        linewidth=0.9,
        label=f"Noise floor p10 ({vad['noise_floor_dbfs']:.1f} dB)",
    )
    ax_contour.set(xlabel="Time (s)", ylabel="Energy (dBFS)", xlim=(0, wave_t[-1]))
    ax_contour.set_ylim(-60, 0)

    ax_f0 = ax_contour.twinx()
    ax_f0.spines["top"].set_visible(False)
    f0 = analysis["f0"]
    if np.isfinite(f0).any():
        ax_f0.plot(times, f0, "o", markersize=2.5, color="#b91c1c", label="Child F0 (pYIN)")
    ax_f0.set_ylabel("F0 (Hz)", color="#b91c1c")
    ax_f0.set_ylim(100, 450)
    ax_contour.legend(loc="lower left", fontsize=8, frameon=True)


def generate_plots(
    metadata_csv: Path,
    data_root: Path,
    output_dir: Path,
    clean_prefix: str = "1eb36a51",
    noisy_prefix: str = "512f7f80",
) -> tuple[Path, Path]:
    """Generate waveform/VAD/F0 and MFCC diagnostic plots into output_dir."""
    plt.rcParams.update(
        {"font.size": 10, "axes.spines.top": False, "axes.spines.right": False}
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    meta = pd.read_csv(metadata_csv)

    def _find_clip(prefix: str) -> tuple[str, Path]:
        match = meta[meta["recording_id"].astype(str).str.contains(prefix, regex=False)]
        if match.empty:
            match = meta.iloc[[0]]
        row = match.iloc[0]
        return str(row["recording_id"]), (data_root / str(row["audio_path"])).resolve()

    clean_id, clean_path = _find_clip(clean_prefix)
    noisy_id, noisy_path = _find_clip(noisy_prefix)

    clean_info = _analyze_clip_frames(clean_path)
    noisy_info = _analyze_clip_frames(noisy_path)

    # Plot 1: Waveform + Adaptive VAD + Child F0 (Clean vs Low-SNR comparison)
    fig1, axes1 = plt.subplots(2, 2, figsize=(13, 6.8), sharex="col")
    _plot_clip_waveform_and_contours(
        axes1[0, 0],
        axes1[1, 0],
        clean_info,
        f"Clean speech ({clean_id.split(':')[-1][:8]})",
    )
    _plot_clip_waveform_and_contours(
        axes1[0, 1],
        axes1[1, 1],
        noisy_info,
        f"Flagged low-SNR clip ({noisy_id.split(':')[-1][:8]})",
    )
    fig1.suptitle(
        "Conditioned Child Speech Waveform, Adaptive Hysteresis VAD, and pYIN F0 (120-600 Hz)",
        fontsize=12,
        fontweight="bold",
    )
    fig1.tight_layout()
    plot1_path = output_dir / "acoustic_waveform_vad_f0.png"
    fig1.savefig(plot1_path, dpi=160)
    plt.close(fig1)

    # Plot 2: MFCC Spectrogram + Active-Speech Masking Effect across all recordings
    fig2, axes2 = plt.subplots(1, 2, figsize=(13, 4.8))
    mfcc_clean = clean_info["mfcc"]
    img = librosa.display.specshow(
        mfcc_clean,
        x_axis="time",
        sr=TARGET_SAMPLE_RATE,
        hop_length=int(round(HOP_LENGTH_MS * TARGET_SAMPLE_RATE / 1000.0)),
        ax=axes2[0],
        cmap="coolwarm",
    )
    fig2.colorbar(img, ax=axes2[0], format="%+2.0f")
    axes2[0].set(
        title=f"MFCC 1-13 Trajectory ({clean_id.split(':')[-1][:8]})",
        ylabel="MFCC Coefficient Index",
        xlabel="Time (s)",
    )
    axes2[0].set_yticks(np.arange(0, N_MFCC, 2))
    axes2[0].set_yticklabels([str(i + 1) for i in range(0, N_MFCC, 2)])

    # Overlay speech-active indicator bar at top of MFCC spectrogram
    t_frames = clean_info["frame_times"]
    mask_clean = clean_info["speech_mask"]
    axes2[0].fill_between(
        t_frames,
        N_MFCC - 0.8,
        N_MFCC - 0.3,
        where=mask_clean,
        color="#167c80",
        alpha=0.85,
        label="Active speech frames",
    )
    axes2[0].legend(loc="lower right", fontsize=8, frameon=True)

    # Right panel: Quantify |MFCC_active - MFCC_full| shift across the cohort
    shifts = []
    for _, row in meta.iterrows():
        rel = row["audio_path"]
        if pd.isna(rel) or not str(rel).strip():
            continue
        info = _analyze_clip_frames((data_root / str(rel)).resolve())
        m = info["mfcc"]
        idx = info["speech_mask"]
        if int(idx.sum()) >= 10:
            diff = np.abs(np.mean(m[:, idx], axis=1) - np.mean(m, axis=1))
            shifts.append(diff)

    mean_shift = np.mean(shifts, axis=0) if shifts else np.zeros(N_MFCC)
    coeff_nums = np.arange(1, N_MFCC + 1)
    axes2[1].bar(coeff_nums, mean_shift, color="#2563a6", edgecolor="white")
    axes2[1].set(
        title=f"Active-Speech Masking Effect Across {len(shifts)} Clips",
        xlabel="MFCC Coefficient",
        ylabel="Mean |MFCC_active - MFCC_full|",
        xticks=coeff_nums,
    )
    fig2.suptitle(
        "Cepstral Analysis: Why Speech-Active Masking Prevents Silence Bias in MFCC Summaries",
        fontsize=12,
        fontweight="bold",
    )
    fig2.tight_layout()
    plot2_path = output_dir / "acoustic_mfcc_dynamics.png"
    fig2.savefig(plot2_path, dpi=160)
    plt.close(fig2)

    return plot1_path, plot2_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    p1, p2 = generate_plots(args.metadata, args.data_root, args.output_dir)
    print({"waveform_plot": str(p1), "mfcc_plot": str(p2)})


if __name__ == "__main__":
    main()
