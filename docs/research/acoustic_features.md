# Acoustic Feature Extraction, Backend Comparison, and Limitations

**Author:** Varsha (Audio Processing & Acoustic Features)  
**Scope:** Research-grade child-speech acoustic extraction (`src/features/`). This module supports chronological-age estimation prototyping and **does not** diagnose Developmental Language Disorder (DLD).

---

## 1. Signal Conditioning & Child-Specific DSP Pipeline

Implemented in [`src/features/acoustic.py`](../../src/features/acoustic.py):

1. **Deterministic Decoding & Polyphase Resampling (`_load_and_condition`):**
   - Decodes audio via `soundfile` (`float64`), measures raw `dc_offset`, `peak_dbfs`, `crest_factor_db`, and `clipping_fraction` (`|x| >= 0.999`), and fails closed on empty, non-finite, or silent files.
   - Removes DC offset, resamples to `16,000 Hz` via `scipy.signal.resample_poly`, and applies a **4th-order zero-phase Butterworth high-pass filter (`80 Hz`, `sosfiltfilt`)** to remove sub-vocal hum without phase distortion.
2. **Adaptive Hysteresis VAD & Fluency Pauses (`_compute_vad_and_pauses`):**
   - Computes `25 ms` / `10 ms` frame energy (dBFS) and spectral flatness (`< 0.70` gate rejects broadband hiss).
   - Anchors dual hysteresis thresholds to each recording's `p10` noise floor and `p90` speech level, with a tonal-flatness fallback (`median(flatness) < 0.35`) so tightly trimmed continuous-speech clips (`< 10%` silence frames) are not falsely zeroed out.
   - Bridges non-speech gaps `< 150 ms` (articulatory consonant stop closures such as `/p/, /t/, /k/`) and drops transient bursts `< 80 ms`, isolating genuine **internal pauses** ($\ge 150\text{ ms}$ between speech bursts) from recording-edge silence.
3. **Child-Tuned Pitch & Reliability Gating (`_extract_pitch_features`):**
   - Runs `librosa.pyin` with child-appropriate bounds (`fmin=120 Hz`, `fmax=600 Hz`, `frame_length=1024`, `hop_length=160`) intersected with the VAD speech mask and `voiced_prob >= 0.05`.
   - Requires `>= 15` voiced frames (`150 ms`) and median voicing probability `>= 0.08`; otherwise sets `pitch_reliable = False` and emits `NaN` (never `0.0`) plus `low_pitch_confidence`.
4. **Active-Speech-Masked Spectral & Cepstral Features (`_extract_spectral_mfcc`):**
   - Computes 13 MFCCs (`mean`, `std`), $\Delta$ MFCC dynamics (`std` + mean absolute energy), and spectral centroid/bandwidth/rolloff/flatness/ZCR **strictly over active speech frames** (`>= 10` frames required) so silence does not bias vocal-tract summaries.

---

## 2. Quantitative Comparison: Custom `librosa` vs `openSMILE eGeMAPSv02`

Evaluated across all 20 Zenodo 200495 child recordings (`44.1 kHz` mono, `60.95 s` total) via [`src/features/compare_backends.py`](../../src/features/compare_backends.py) (`docs/research/figures/acoustic_backend_summary.json`):

| Metric | Custom `librosa` Pipeline | `openSMILE eGeMAPSv02` | Engineering Interpretation |
|---|---:|---:|---|
| Output columns / features | `80` (features + quality flags) | `88` (standardized functionals) | Both capture prosody, cepstra, and spectral shape |
| Mean runtime per clip | `182.79 ms` | `69.69 ms` | `openSMILE` C++ core is ~2.6× faster; `librosa` stays fast enough for Streamlit & batch |
| Pitch-reliable clips | `17 / 20` (`3` flagged `NaN`) | Emits `F0` on `20 / 20` | `openSMILE` produced `155.99 Hz` on low-SNR `512f7f80` without a reliability flag |
| $F_0$ Pearson $r$ (`n=17` reliable) | **0.9104** | **0.9104** | Strong cross-backend concordance on reliable child speech |
| $F_0$ MAE / Median bias (`n=17`) | `8.40 Hz` / `+0.84 Hz` | Reference | Near-zero systematic bias (`+0.84 Hz`); child $F_0$ range `218.2–320.4 Hz` |
| Dependency footprint | Pure Python + `librosa==1.0.1` | Requires `pandas>=3.1.2` (`audformat`) | Keeping `librosa` in core `requirements.txt` avoids CI conflicts |

**Recommendation:** Use `src/features/acoustic.py` (`librosa`) as the primary production extractor for Streamlit and ML training because it provides explicit child-range gating, adaptive pause kinematics, and zero `pandas` pin conflicts; retain `openSMILE eGeMAPSv02` as an optional research benchmark.

---

## 3. Empirical Effects of Silence, Noise, and Recording Quality

1. **Sub-vocal rumble masks SNR:** Clip `8ffb1988` measured `8.73 dB` raw SNR (`noise_p10 = -19.02 dB`), which rose to **`19.63 dB`** after DC removal and `80 Hz` high-pass filtering.
2. **Low SNR & weak periodicity corrupt $F_0$:** Clip `512f7f80` remained at `9.43 dB` SNR (`33%` active speech) with heavy background noise (`acoustic_waveform_vad_f0.png`), yielding weak voicing posterior (`0.048`) and triggering `low_snr;low_pitch_confidence`. Clips `f09eff38` and `fbbe524a` were also conservatively gated to `NaN` pitch due to low voicing confidence.
3. **Silence distorts naive MFCC averages:** Masking out non-speech frames shifted `MFCC 1` by **`~12.8`** and `MFCC 2` by **`~4.5`** on average across the 20 clips (`acoustic_mfcc_dynamics.png`).

---

## 4. Limitations & Team Integration Contract

- **No age/DLD inference from Zenodo 200495:** Individual ages and verbatim transcripts are absent in Zenodo 200495; these 20 clips validate signal processing only.
- **Full-session OCSC audio cannot be fed directly:** Raw OCSC WAVs (`100–200 MB`) include investigator/robot speech and multiple tasks; child-only turn segmentation must run before acoustic extraction.
- **Downstream join contract:**
  - **Shrinikhatyan (ML):** Join `acoustic_features.csv` on unique `recording_id`. Respect `extraction_status == "ok"`, `pitch_reliable`, and `quality_flags` when training/imputing.
  - **Arnavi (Streamlit):** Import `from src.features import extract_acoustic_features` and pass a local WAV path; handle `extraction_status == "failed"` and `pitch_reliable == False` in the UI with non-diagnostic wording.
