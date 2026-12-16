"""
BioSens preprocessing pipeline (MLBSA Milestone 2)
==================================================

Turns every raw recording in data/raw/ into cleaned signals, per-block features and a
quality report – with the SAME steps and parameters for every recording.

    python preprocessing.py                 # all recordings in data/raw/
    python preprocessing.py --only P02      # only recordings whose name starts with P02

Input  (data/raw/):
    <name>.bin          ESP32 recording, BSP3 format
    <name>_game.csv     game log (optional) – gives the task names and the task performance

Output (data/processed/):
    features_all.csv        one row per recording × block  (the table for the ML part)
    quality_report.csv      one row per recording          (hardware + signal quality)
    performance_all.csv     task accuracy / reaction time per recording × task
    <name>/clean_signals.csv, <name>/rr_intervals.csv, <name>/qc.png

Pipeline per recording (steps 1–4 are imported from acquisition.py)
    1. load_bsp3            read samples + board events from the .bin file
    2. hardware_report      sampling rate, jitter, lost samples, ADC clipping
    3. blocks_from_events   6 × 120 s blocks from the board's own event codes
    4. read_game_log        task names + performance (two log formats supported)
    5. process_ecg          band-pass + notch → R-peaks → signal quality
    6. clean_rr             drop implausible / ectopic RR intervals
    7. process_gsr          ADC → skin conductance (µS) → tonic / phasic → SCR peaks
    8. artifact_mask        ADC clipping + manual marks (e.g. a cough)
    9. block_features       HR, HRV, SCL, SCR per block
   10. normalise            change relative to the first rest block (within person)
"""
from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import neurokit2 as nk
import numpy as np
import pandas as pd
from scipy import signal

from acquisition import (ADC_MAX, FS, blocks_from_events, check_sync, clipped, hardware_report,
                         label_blocks, load_bsp3, read_game_log)

# =============================================================================== CONFIG
# Every recording is processed with exactly these values. Change them here, never per person.
# FS, ADC_MAX and the clipping margin describe the board: they are defined in acquisition.py.
CLIP_MIN_RUN_S = 0.02       # clipped stretches shorter than this are ignored: an R-peak top that
                            # touches 4095 for a few ms still gives the right beat time
CLIP_PAD_S = 0.5            # exclude this much signal around a longer clipped stretch
TRIM_S = 5                  # skip the first seconds of each block (transition)

ECG_BAND = (0.5, 40.0)      # Hz, standard monitoring band
ECG_FILTER_ORDER = 4
POWERLINE_HZ = 50           # Germany
NOTCH_Q = 30
RR_MIN_MS, RR_MAX_MS = 300, 2000   # physiologically possible RR range (200–30 bpm)
RR_MAX_JUMP = 0.20          # drop an RR interval that differs > 20 % from its local median
RR_MEDIAN_WINDOW = 11       # beats used for that local median
MIN_RR_PER_BLOCK = 30       # fewer clean intervals → HRV of that block is not reported
ECG_MIN_KEPT_PCT = 80       # below this share of plausible RR intervals the whole ECG is marked
                            # unusable (no clear QRS, e.g. poor electrode contact): nk.ecg_quality
                            # alone can still look high on pure noise

GSR_CAL = 2048              # Grove GSR calibration point for a 12-bit ADC (ask Mahdi!)
                            # SCL / SCR features are in µS, or in inverted ADC counts when the
                            # formula is not valid for a recording (column gsr_unit says which)

# Time ranges to exclude by hand: recording name → [(start_s, end_s, reason)]
MANUAL_MARKS: dict[str, list[tuple[float, float, str]]] = {
    # "P03_triple_2026-12-12": [(250, 256, "cough")],   # fill in once we know the time
}
# ======================================================================================




# ----------------------------------------------------------------------- 5. ECG
def process_ecg(ecg_raw: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, bool]:
    """Filter, detect R-peaks, rate signal quality.

    Band-pass 0.5–40 Hz removes baseline wander (breathing, movement) and high-frequency
    noise; the notch removes 50 Hz mains. filtfilt runs the filter forwards and backwards
    (zero phase), so the R-peaks are not shifted in time.
    """
    sos = signal.butter(ECG_FILTER_ORDER, ECG_BAND, btype="bandpass", fs=FS, output="sos")
    clean = signal.sosfiltfilt(sos, ecg_raw)
    b, a = signal.iirnotch(POWERLINE_HZ, NOTCH_Q, fs=FS)
    clean = signal.filtfilt(b, a, clean)

    # if the electrodes are swapped the R-peaks point down → flip (same rule for everyone)
    inverted = abs(np.percentile(clean, 0.5)) > abs(np.percentile(clean, 99.5))
    if inverted:
        clean = -clean

    _, info = nk.ecg_peaks(clean, sampling_rate=FS, correct_artifacts=True)
    rpeaks = np.asarray(info["ECG_R_Peaks"], dtype=int)
    quality = np.asarray(nk.ecg_quality(clean, rpeaks=rpeaks, sampling_rate=FS))
    return clean, rpeaks, quality, bool(inverted)


# ----------------------------------------------------------------------- 6. RR
def clean_rr(rpeaks: np.ndarray, t: np.ndarray, bad: np.ndarray) -> pd.DataFrame:
    """RR intervals with a 'kept' flag.

    Dropped: outside 300–2000 ms, > 20 % away from the local median (missed / extra beat),
    or touching an excluded stretch of signal. Dropping is safer than interpolating:
    one wrong interval inflates RMSSD for the whole window.
    """
    rr_ms = np.diff(rpeaks) / FS * 1000
    med = pd.Series(rr_ms).rolling(RR_MEDIAN_WINDOW, center=True, min_periods=1).median().to_numpy()
    ok = (rr_ms > RR_MIN_MS) & (rr_ms < RR_MAX_MS) & (np.abs(rr_ms - med) < RR_MAX_JUMP * med)
    ok &= ~bad[rpeaks[1:]] & ~bad[rpeaks[:-1]]
    return pd.DataFrame({"t_s": t[rpeaks[1:]], "rr_ms": rr_ms, "kept": ok})


# ----------------------------------------------------------------------- 7. GSR
def process_gsr(gsr_raw: np.ndarray) -> dict:
    """ADC → skin conductance (µS) → tonic (SCL) + phasic (SCR).

    The Grove GSR module measures RESISTANCE (raw value goes DOWN with sweat).
    Seeed's formula for 12 bit: R = (4096 + 2x)·10000 / (GSR_CAL − x) Ω; conductance = 1/R.
    The formula only works while the raw value stays below GSR_CAL. If a recording goes above
    it, the module was calibrated differently, so we fall back to the inverted raw value
    (ADC_MAX − x): same direction (up = more sweat), but no physical unit. 'unit' says which.
    """
    if gsr_raw.max() < GSR_CAL - 1:
        resistance = (4096 + 2 * gsr_raw) * 10000 / (GSR_CAL - gsr_raw)
        us, unit = 1e6 / resistance, "uS"
    else:
        us, unit = ADC_MAX - gsr_raw, "inverted_ADC"
    clean = nk.eda_clean(us, sampling_rate=FS, method="neurokit")   # 3 Hz low-pass
    parts = nk.eda_phasic(clean, sampling_rate=FS, method="highpass")
    _, scr = nk.eda_peaks(parts["EDA_Phasic"].to_numpy(), sampling_rate=FS)
    return {"us": us, "unit": unit, "clean": clean, "tonic": parts["EDA_Tonic"].to_numpy(),
            "phasic": parts["EDA_Phasic"].to_numpy(),
            "scr_peaks": np.asarray(scr["SCR_Peaks"], dtype=int),
            "scr_amp": np.asarray(scr["SCR_Amplitude"], dtype=float)}


# ----------------------------------------------------------------------- 8. artifacts
def artifact_mask(t: np.ndarray, x_raw: np.ndarray, name: str) -> np.ndarray:
    """True where the signal must not be used.

    * the ADC is saturated for longer than CLIP_MIN_RUN_S (electrode moved / lead off),
      plus CLIP_PAD_S on both sides
    * manual marks (e.g. a cough) from MANUAL_MARKS
    """
    c = clipped(x_raw)
    bad = np.zeros(len(t), dtype=bool)
    edges = np.flatnonzero(np.diff(np.r_[0, c.astype(int), 0]))
    pad, min_run = int(CLIP_PAD_S * FS), int(CLIP_MIN_RUN_S * FS)
    for s0, s1 in zip(edges[::2], edges[1::2]):
        if s1 - s0 >= min_run:
            bad[max(0, s0 - pad):s1 + pad] = True
    for a, b, _ in MANUAL_MARKS.get(name, []):
        bad |= (t >= a) & (t < b)
    return bad


# ----------------------------------------------------------------------- 9. features
def block_features(t, blocks, rr, quality, ecg_bad, gsr, gsr_bad) -> pd.DataFrame:
    rows = []
    scr_t = t[gsr["scr_peaks"]]
    for _, b in blocks.iterrows():
        a, e = b.t0 + TRIM_S, b.t1
        win = (t >= a) & (t < e)
        minutes = (e - a) / 60
        sel = rr[(rr["t_s"] >= a) & (rr["t_s"] < e)]
        r = sel.loc[sel["kept"], "rr_ms"].to_numpy()
        row = {"block": int(b.block), "phase": b.phase, "label": b.label,
               "ecg_quality": round(float(quality[win].mean()), 3),
               "ecg_excluded_pct": round(100 * ecg_bad[win].mean(), 2),
               "rr_kept": len(r), "rr_total": len(sel),
               "gsr_excluded_pct": round(100 * gsr_bad[win].mean(), 2)}
        if len(r) >= MIN_RR_PER_BLOCK:
            row.update({"HR_bpm": 60000 / r.mean(), "MeanNN_ms": r.mean(),
                        "SDNN_ms": r.std(ddof=1), "RMSSD_ms": np.sqrt(np.mean(np.diff(r) ** 2))})
        g = win & ~gsr_bad
        if g.sum() > 10 * FS:
            in_b = (scr_t >= a) & (scr_t < e) & ~gsr_bad[gsr["scr_peaks"]]
            row.update({"gsr_unit": gsr["unit"], "SCL": gsr["tonic"][g].mean(),
                        "SCL_slope_per_min": np.polyfit(t[g], gsr["tonic"][g], 1)[0] * 60,
                        "SCR_per_min": in_b.sum() / minutes,
                        "SCR_amp_mean": gsr["scr_amp"][in_b].mean() if in_b.any() else 0.0})
        rows.append(row)
    return pd.DataFrame(rows)


# ----------------------------------------------------------------------- 10. normalise
FEATURES = ["HR_bpm", "MeanNN_ms", "SDNN_ms", "RMSSD_ms", "SCL",
            "SCL_slope_per_min", "SCR_per_min", "SCR_amp_mean"]


def normalise(feat: pd.DataFrame) -> pd.DataFrame:
    """People differ a lot in their resting values, so compare each person with themselves:
    *_d = change from the first rest block (baseline), *_z = z-score over that person's blocks."""
    base = feat[feat["block"] == 1]
    for c in [c for c in FEATURES if c in feat]:
        if len(base) and pd.notna(base[c].iloc[0]):
            feat[c + "_d"] = feat[c] - base[c].iloc[0]
        sd = feat[c].std(ddof=0)
        feat[c + "_z"] = (feat[c] - feat[c].mean()) / sd if sd > 0 else 0.0
    return feat


# ----------------------------------------------------------------------- QC figure
def qc_figure(path, name, t, rec, ecg_clean, rpeaks, ecg_bad, rr, gsr, gsr_bad, blocks):
    colors = {"rest": "#eef1f2", "task": "#fde3cc"}
    fig, ax = plt.subplots(5, 1, figsize=(15, 13), sharex=True)
    for a in ax:
        for _, b in blocks.iterrows():
            a.axvspan(b.t0, b.t1, color=colors[b.phase], zorder=0)
    ax[0].plot(t, rec["ecg"], lw=0.3, color="#555"); ax[0].set_ylabel("ECG raw (ADC)")
    ax[1].plot(t, ecg_clean, lw=0.3, color="#264a42")
    ax[1].plot(t[rpeaks], ecg_clean[rpeaks], ".", ms=2, color="#c0392b"); ax[1].set_ylabel("ECG clean + R")
    k = rr["kept"].to_numpy()
    ax[2].plot(rr["t_s"][k], 60000 / rr["rr_ms"][k], lw=0.7, color="#264a42")
    ax[2].plot(rr["t_s"][~k], 60000 / rr["rr_ms"][~k], "x", color="#c0392b", ms=4)
    ax[2].set_ylim(40, 160); ax[2].set_ylabel("HR (bpm)\nx = dropped")
    ax[3].plot(t, gsr["clean"], lw=0.6, color="#8a4b0f"); ax[3].plot(t, gsr["tonic"], lw=1.4, color="#e67e22")
    ax[3].set_ylabel(f"GSR ({gsr['unit']})\nclean / tonic")
    ax[4].plot(t, gsr["phasic"], lw=0.6, color="#8a4b0f")
    ax[4].plot(t[gsr["scr_peaks"]], gsr["phasic"][gsr["scr_peaks"]], "v", ms=4, color="#c0392b")
    ax[4].set_ylabel("GSR phasic\n+ SCR")
    for a, bad in [(ax[1], ecg_bad), (ax[3], gsr_bad)]:
        if bad.any():
            edges = np.flatnonzero(np.diff(np.r_[0, bad.astype(int), 0]))
            for s, e in zip(edges[::2], edges[1::2]):
                a.axvspan(t[s], t[min(e, len(t) - 1)], color="red", alpha=0.25, zorder=1)
    for _, b in blocks.iterrows():
        ax[0].text(b.t0 + 2, ax[0].get_ylim()[1], b.label, va="top", fontsize=8)
    ax[-1].set_xlabel("time since recording start (s) — red = excluded")
    fig.suptitle(name); fig.tight_layout(); fig.savefig(path, dpi=100); plt.close(fig)


# ----------------------------------------------------------------------- one recording
def process_recording(bin_path: Path, out_dir: Path) -> tuple[pd.DataFrame, dict, pd.DataFrame]:
    name = bin_path.stem
    game_path = bin_path.with_name(name + "_game.csv")
    rec = load_bsp3(bin_path)
    t = rec["t"]

    report = {"recording": name, "has_game_log": game_path.exists(), **hardware_report(rec)}
    blocks = blocks_from_events(rec["events"])
    task_names, perf, info = read_game_log(game_path)
    report.update(info)
    check_sync(rec["sync_id"], info.get("sync_id"))      # stops if the two files do not belong together
    blocks["label"] = label_blocks(blocks, task_names)

    ecg_clean, rpeaks, quality, inverted = process_ecg(rec["ecg"])
    ecg_bad = artifact_mask(t, rec["ecg"], name)
    rr = clean_rr(rpeaks, t, ecg_bad)
    rr_kept_pct = 100 * rr["kept"].mean()
    ecg_usable = bool(rr_kept_pct >= ECG_MIN_KEPT_PCT)
    if not ecg_usable:                      # no ECG features from this recording
        rr["kept"] = False
    gsr = process_gsr(rec["gsr"])
    gsr_bad = artifact_mask(t, rec["gsr"], name)

    report.update({"ecg_inverted": inverted, "ecg_quality_mean": round(float(quality.mean()), 3),
                   "r_peaks": len(rpeaks), "rr_kept_pct": round(rr_kept_pct, 2), "ecg_usable": ecg_usable,
                   "ecg_excluded_pct": round(100 * ecg_bad.mean(), 3),
                   "gsr_unit": gsr["unit"],
                   "gsr_range": f"{gsr['us'].min():.2f}–{gsr['us'].max():.2f}",
                   "manual_marks": "; ".join(r for *_, r in MANUAL_MARKS.get(name, []))})

    feat = normalise(block_features(t, blocks, rr, quality, ecg_bad, gsr, gsr_bad))
    feat.insert(0, "recording", name)
    if len(perf):
        perf.insert(0, "recording", name)

    d = out_dir / name
    d.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"t_s": t, "ecg_clean": ecg_clean, "ecg_excluded": ecg_bad, "gsr_clean": gsr["clean"],
                  "gsr_tonic": gsr["tonic"], "gsr_phasic": gsr["phasic"], "gsr_excluded": gsr_bad}
                 ).to_csv(d / "clean_signals.csv", index=False)
    rr.to_csv(d / "rr_intervals.csv", index=False)
    feat.to_csv(d / "features.csv", index=False)
    qc_figure(d / "qc.png", name, t, rec, ecg_clean, rpeaks, ecg_bad, rr, gsr, gsr_bad, blocks)
    return feat, report, perf


# ----------------------------------------------------------------------- all recordings
def main(raw_dir: Path, out_dir: Path, only: str | None = None) -> None:
    bins = sorted(p for p in raw_dir.glob("*.bin") if only is None or p.stem.startswith(only))
    if not bins:
        raise SystemExit(f"no .bin files in {raw_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    feats, reports, perfs = [], [], []
    for p in bins:
        print(f"→ {p.name}")
        try:
            f, r, pf = process_recording(p, out_dir)
        except Exception as err:                      # one broken file must not stop the rest
            print(f"   FAILED: {err}")
            reports.append({"recording": p.stem, "error": str(err)})
            continue
        feats.append(f); reports.append(r); perfs.append(pf)
        print(f"   fs {r['fs_achieved_hz']} Hz, lost {r['lost_samples']}, ECG quality "
              f"{r['ecg_quality_mean']}, RR kept {r['rr_kept_pct']} %, game log: {r['has_game_log']}")

    pd.concat(feats).to_csv(out_dir / "features_all.csv", index=False)
    pd.DataFrame(reports).to_csv(out_dir / "quality_report.csv", index=False)
    if any(len(x) for x in perfs):
        pd.concat([x for x in perfs if len(x)]).to_csv(out_dir / "performance_all.csv", index=False)
    print(f"\nwrote {out_dir}/features_all.csv, quality_report.csv, performance_all.csv")


if __name__ == "__main__":
    repo = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", type=Path, default=repo / "data" / "raw")
    ap.add_argument("--out", type=Path, default=repo / "data" / "processed")
    ap.add_argument("--only", help="process only recordings whose file name starts with this")
    a = ap.parse_args()
    main(a.raw, a.out, a.only)
