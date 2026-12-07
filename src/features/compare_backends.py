"""Quantitative benchmark comparing custom librosa DSP vs openSMILE eGeMAPSv02."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import time
from typing import Any

import numpy as np
import pandas as pd

from src.features.acoustic import TARGET_SAMPLE_RATE, _load_and_condition, extract_acoustic_features


def _resolve_audio_path(data_root: Path, audio_path: str) -> Path:
    """Resolve a metadata path only when it stays within the configured data root."""
    root = data_root.resolve()
    relative_path = Path(audio_path)
    if relative_path.is_absolute():
        raise ValueError("audio_path entries must be relative to data_root")
    resolved_path = (root / relative_path).resolve()
    if not resolved_path.is_relative_to(root):
        raise ValueError("audio_path escapes data_root")
    return resolved_path


def compare_backends(
    metadata_csv: Path,
    data_root: Path,
    output_csv: Path,
    summary_json: Path,
) -> dict[str, Any]:
    """Run librosa vs openSMILE eGeMAPSv02 on all recordings and quantify agreement."""
    try:
        import opensmile
    except ImportError as exc:
        raise ImportError(
            "opensmile is required only for backend benchmarking (`pip install opensmile`)."
        ) from exc

    smile = opensmile.Smile(
        feature_set=opensmile.FeatureSet.eGeMAPSv02,
        feature_level=opensmile.FeatureLevel.Functionals,
    )
    meta = pd.read_csv(metadata_csv)
    if meta.empty:
        raise ValueError("Metadata CSV is empty")
    rows: list[dict[str, Any]] = []

    for _, item in meta.iterrows():
        audio_path = _resolve_audio_path(data_root, str(item["audio_path"]))
        rid = str(item["recording_id"])

        t0 = time.perf_counter()
        lib_feats = extract_acoustic_features(audio_path, recording_id=rid)
        lib_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        y_cond, _ = _load_and_condition(audio_path, target_sr=TARGET_SAMPLE_RATE)
        eg = smile.process_signal(y_cond, TARGET_SAMPLE_RATE)
        os_ms = (time.perf_counter() - t1) * 1000.0

        f0_semi = float(eg["F0semitoneFrom27.5Hz_sma3nz_amean"].iloc[0])
        eg_f0_hz = float(27.5 * (2.0 ** (f0_semi / 12.0))) if f0_semi > 0 else float("nan")
        eg_mfcc1 = float(eg["mfcc1_sma3_amean"].iloc[0])

        rows.append(
            {
                "recording_id": rid,
                "pitch_reliable": bool(lib_feats["pitch_reliable"]),
                "quality_flags": lib_feats["quality_flags"],
                "librosa_f0_median_hz": lib_feats["f0_median_hz"],
                "egemaps_f0_mean_hz": eg_f0_hz,
                "f0_abs_diff_hz": abs(float(lib_feats["f0_median_hz"]) - eg_f0_hz)
                if lib_feats["pitch_reliable"] and np.isfinite(eg_f0_hz)
                else np.nan,
                "librosa_mfcc1_mean": lib_feats["mfcc_1_mean"],
                "egemaps_mfcc1_mean": eg_mfcc1,
                "librosa_runtime_ms": round(lib_ms, 2),
                "opensmile_runtime_ms": round(os_ms, 2),
            }
        )

    out_df = pd.DataFrame(rows)
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    out_df.to_csv(output_csv, index=False)

    rel = out_df[out_df["pitch_reliable"] & out_df["egemaps_f0_mean_hz"].notna()]
    f0_r = (
        float(rel["librosa_f0_median_hz"].corr(rel["egemaps_f0_mean_hz"]))
        if len(rel) >= 2
        else float("nan")
    )
    f0_mae = float(rel["f0_abs_diff_hz"].mean()) if len(rel) else float("nan")
    f0_bias = (
        float((rel["librosa_f0_median_hz"] - rel["egemaps_f0_mean_hz"]).median())
        if len(rel)
        else float("nan")
    )

    summary = {
        "n_recordings": len(out_df),
        "n_pitch_reliable_librosa": int(out_df["pitch_reliable"].sum()),
        "n_unreliable_flagged_by_librosa": int((~out_df["pitch_reliable"]).sum()),
        "egemaps_nonzero_f0_on_unreliable": int(
            out_df.loc[~out_df["pitch_reliable"], "egemaps_f0_mean_hz"].notna().sum()
        ),
        "f0_pearson_r_on_reliable": round(f0_r, 4) if np.isfinite(f0_r) else None,
        "f0_mae_hz_on_reliable": round(f0_mae, 2) if np.isfinite(f0_mae) else None,
        "f0_median_signed_diff_hz": round(f0_bias, 2) if np.isfinite(f0_bias) else None,
        "librosa_mean_ms_per_clip": round(float(out_df["librosa_runtime_ms"].mean()), 2),
        "opensmile_mean_ms_per_clip": round(float(out_df["opensmile_runtime_ms"].mean()), 2),
        "librosa_feature_count": len(extract_acoustic_features(
            _resolve_audio_path(data_root, str(meta.iloc[0]["audio_path"])),
            recording_id=str(meta.iloc[0]["recording_id"]),
        )),
        "egemaps_feature_count": int(eg.shape[1]),
    }
    summary_json.parent.mkdir(parents=True, exist_ok=True)
    summary_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", required=True, type=Path)
    parser.add_argument("--data-root", required=True, type=Path)
    parser.add_argument("--output-csv", required=True, type=Path)
    parser.add_argument("--summary-json", required=True, type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            compare_backends(args.metadata, args.data_root, args.output_csv, args.summary_json),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
