"""
BioSens acquisition (MLBSA Milestone 2)
=======================================

Gets a recording from the board to the PC, checks it, and stores its metadata next to it.
No filtering happens here – that is the job of preprocessing.py, which imports the readers below.

    python acquisition.py                                   # check all recordings in data/raw/
    python acquisition.py --only P02                        # only names starting with P02
    python acquisition.py --download P05_triple_2026-12-17  # fetch a new recording first
                                                                # (PC must be on the BioSens-Pilot12 Wi-Fi)

Input  (data/raw/):
    <name>.bin          ESP32 recording, BSP3 format
    <name>_game.csv     game log, downloaded from the task page (optional)

Output:
    data/raw/<name>_meta.json              metadata, stored together with the recording
    data/processed/<name>/quicklook.png    raw signals, to see right away if a recording is usable

Steps per recording
    0. download_recording   board → data/raw/<name>.bin (only with --download)
    1. load_bsp3            read samples, board events and sync_id from the .bin file
    2. hardware_report      sampling rate, jitter, lost samples, ADC clipping
    3. blocks_from_events   6 × 120 s blocks from the board's own event codes
    4. read_game_log        task names + performance (two log formats supported)
    5. check_sync           do the .bin and the game log belong to the same session?
    6. write_metadata       participant, date, sampling rate, channels, placement, phases
    7. quick_look           figure of the raw signals
"""
from __future__ import annotations

import argparse
import json
import urllib.request
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

# =============================================================================== CONFIG
FS = 500                    # Hz, firmware samples every 2000 µs
ADC_MAX = 4095              # ESP32 ADC is 12 bit
CLIP_MARGIN = 5             # ADC counts from 0 / 4095 that count as clipped
BLOCK_S = 120               # each block is 2 minutes

# Board event codes (same in every firmware version so far)
BLOCK_START_CODES = {1, 2, 3, 4, 5, 6}   # code k = start of block k
SESSION_END_CODE = 7

TASK_NAMES = {"math": "arithmetic", "stroop": "stroop", "fall": "falling_targets"}

# File layout of the .bin (BSP3)
HEADER_BYTES = 4096
SAMPLE_BYTES = 8
SYNC_OFFSET = 384           # "SNC1" followed by 16 characters; missing in the recordings of 10 Dec

BOARD_URL = "http://192.168.4.1/download"

CHANNELS = {
    "ecg": {"sensor": "AD8232", "unit": "ADC counts (12 bit)", "gpio": 1},
    "gsr": {"sensor": "Grove GSR", "unit": "ADC counts (12 bit)", "gpio": 2},
}
# Filled in by hand in <name>_meta.json. These are the starting values; what you type there
# is kept when the script runs again.
MANUAL_FIELDS = {"ecg_placement": "Lead I, 3 electrodes", "gsr_placement": "2 finger electrodes",
                 "notes": ""}
# ======================================================================================


# ----------------------------------------------------------------------- 0. download
def download_recording(name: str, raw_dir: Path, url: str = BOARD_URL) -> Path:
    """Fetch the saved recording from the board. Never overwrites an existing file."""
    path = raw_dir / f"{name}.bin"
    if path.exists():
        raise FileExistsError(f"{path.name} already exists, choose another name")
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    n_samples = int.from_bytes(data[4:8], "little")
    if data[:4] != b"BSP3" or len(data) != HEADER_BYTES + SAMPLE_BYTES * n_samples:
        raise ValueError("download incomplete or not a BSP3 file, nothing saved – try again")
    raw_dir.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ----------------------------------------------------------------------- 1. load
def load_bsp3(path: Path) -> dict:
    """Read one BSP3 file.

    Layout: 4096-byte header, then one 8-byte record per sample.
      header bytes 0–15 : magic "BSP3", number of samples, number of events, (reserved)
      header bytes 16–  : events, each (uint32 time in µs, uint32 code)
      header byte 384   : "SNC1" + sync_id (16 characters), not in the oldest recordings
      sample            : uint32 time in µs, uint16 ECG, uint16 GSR (raw ADC counts)
    """
    raw = path.read_bytes()
    magic = raw[:4]
    if magic != b"BSP3":
        raise ValueError(f"{path.name}: not a BSP3 file (magic {magic!r})")
    _, n_samples, n_events, _ = np.frombuffer(raw[:16], dtype="<u4")
    sample_dtype = np.dtype([("us", "<u4"), ("ecg", "<u2"), ("gsr", "<u2")])
    s = np.frombuffer(raw, dtype=sample_dtype, offset=HEADER_BYTES, count=int(n_samples))
    ev = np.frombuffer(raw, dtype="<u4", offset=16, count=2 * int(n_events)).reshape(-1, 2)
    sync = raw[SYNC_OFFSET:SYNC_OFFSET + 20]
    return {
        "us": s["us"].astype(np.int64),
        "t": s["us"] / 1e6,                      # seconds since recording start
        "ecg": s["ecg"].astype(float),
        "gsr": s["gsr"].astype(float),
        "events": pd.DataFrame({"t_s": ev[:, 0] / 1e6, "code": ev[:, 1].astype(int)}),
        "sync_id": sync[4:].decode("ascii") if sync[:4] == b"SNC1" else None,
    }


# ----------------------------------------------------------------------- 2. hardware
def hardware_report(rec: dict) -> dict:
    """Numbers for the hardware-validation part of the report."""
    dt = np.diff(rec["us"])
    nominal_us = 1e6 / FS
    return {
        "n_samples": len(rec["t"]),
        "duration_s": round(float(rec["t"][-1] - rec["t"][0]), 3),
        "fs_achieved_hz": round(1e6 / dt.mean(), 4),
        "interval_mean_us": round(dt.mean(), 3),
        "jitter_std_us": round(dt.std(), 3),
        "interval_max_us": int(dt.max()),
        "lost_samples": int(np.sum(np.round(dt[dt > 1.5 * nominal_us] / nominal_us) - 1)),
        "ecg_clipped_pct": round(100 * clipped(rec["ecg"]).mean(), 3),
        "gsr_clipped_pct": round(100 * clipped(rec["gsr"]).mean(), 3),
    }


def clipped(x: np.ndarray) -> np.ndarray:
    return (x <= CLIP_MARGIN) | (x >= ADC_MAX - CLIP_MARGIN)


# ----------------------------------------------------------------------- 3. blocks
def blocks_from_events(events: pd.DataFrame) -> pd.DataFrame:
    """Block boundaries from the board's own event log (same time axis as the signal).

    Odd blocks are rest, even blocks are tasks (rest → task, three times).
    """
    starts = events[events["code"].isin(BLOCK_START_CODES)].sort_values("t_s")
    end = events.loc[events["code"] == SESSION_END_CODE, "t_s"]
    t0 = starts["t_s"].to_numpy()
    t1 = np.append(t0[1:], end.iloc[0] if len(end) else t0[-1] + BLOCK_S)
    blocks = pd.DataFrame({"block": starts["code"].to_numpy(), "t0": t0, "t1": t1})
    blocks["phase"] = np.where(blocks["block"] % 2 == 1, "rest", "task")
    return blocks


# ----------------------------------------------------------------------- 4. game log
def read_game_log(path: Path | None) -> tuple[dict, pd.DataFrame, dict]:
    """Return ({block: task name}, performance table, session info). Two formats:

    * triple games page  – columns event / game / response_ms, one 'block_start' row per block
    * old arithmetic page – columns event / block_type / outcome / rt_ms
    """
    if path is None or not path.exists():
        return {}, pd.DataFrame(), {}
    g = pd.read_csv(path, dtype={"sync_id": str})     # an id of digits only must stay text
    info = {}

    if "game" in g.columns:                                   # triple games
        starts = g[g["event"] == "block_start"]
        names = {int(b): TASK_NAMES.get(x, x) for b, x in zip(starts["block"], starts["game"])
                 if x != "rest"}
        res = g[g["event"].isin(["correct", "wrong", "missed"])].copy()
        res["task"] = res["game"].map(TASK_NAMES)
        res["outcome"] = res["event"]
        res["rt_ms"] = pd.to_numeric(res["response_ms"], errors="coerce")
        for col in ["sync_id", "clock_change_ms", "start_round_trip_ms"]:
            if col in g.columns:
                info[col] = g[col].iloc[0]
    else:                                                     # old arithmetic page
        starts = g[g["event"] == "block_start"]
        names = {int(b): "arithmetic" for b, x in zip(starts["block"], starts["block_type"])
                 if str(x).startswith("task")}
        res = g[g["event"] == "trial"].copy()
        res["task"] = "arithmetic"
        res["outcome"] = res["outcome"].fillna("missed").replace({"incorrect": "wrong"})

    perf = (res.groupby("task")["outcome"].value_counts().unstack(fill_value=0)
            .reindex(columns=["correct", "wrong", "missed"], fill_value=0))
    perf["accuracy_pct"] = (100 * perf["correct"] / perf.sum(axis=1)).round(1)
    perf["mean_rt_correct_ms"] = res[res["outcome"] == "correct"].groupby("task")["rt_ms"].mean().round(0)
    return names, perf.reset_index(), info


def label_blocks(blocks: pd.DataFrame, task_names: dict) -> list[str]:
    """rest_1, <task>, rest_2, … ('task' if there is no game log)."""
    rest_no = (blocks["phase"] == "rest").cumsum()
    return [f"rest_{n}" if p == "rest" else task_names.get(int(b), "task")
            for b, p, n in zip(blocks["block"], blocks["phase"], rest_no)]


# ----------------------------------------------------------------------- 5. sync check
def check_sync(board_id: str | None, game_id) -> str:
    """Compare the sync_id stored by the board with the one in the game log.

    Different ids mean that two sessions were mixed up: stop, because every label would be wrong.
    A missing id (no game log, or the old firmware) cannot be checked, so it is only reported.
    """
    if board_id is None or game_id is None or pd.isna(game_id):
        return "not available"
    if board_id != game_id:
        raise ValueError(f"sync_id differs: .bin has {board_id}, game log has {game_id}")
    return "match"


# ----------------------------------------------------------------------- 6. metadata
def session_info(game_path: Path) -> dict:
    """Who and when, from the first row of the game log. The questionnaire answers stay in the CSV."""
    if not game_path.exists():
        return {}
    first = pd.read_csv(game_path, nrows=1).iloc[0]
    wanted = {"participant": "participant", "started_utc": "started", "session_start_iso": "started",
              "order": "game_order", "arithmetic_level": "arithmetic_level",
              "math_seconds": "math_seconds", "stroop_seconds": "stroop_seconds",
              "fall_seconds": "fall_seconds"}
    info = {new: first[old] for old, new in wanted.items() if old in first and pd.notna(first[old])}
    return {k: v.item() if hasattr(v, "item") else v for k, v in info.items()}   # numpy → plain numbers


def write_metadata(bin_path: Path, rec: dict, hardware: dict, blocks: pd.DataFrame, sync: str) -> dict:
    """Write <name>_meta.json next to the recording."""
    name = bin_path.stem
    parts = name.split("_")                        # <participant>_<protocol>_<date>
    game_path = bin_path.with_name(name + "_game.csv")
    meta_path = bin_path.with_name(name + "_meta.json")
    session = session_info(game_path)

    manual = dict(MANUAL_FIELDS)
    if meta_path.exists():                         # keep what was typed in by hand
        manual.update(json.loads(meta_path.read_text(encoding="utf-8")).get("manual", {}))

    meta = {
        "recording": name,
        "participant": session.pop("participant", parts[0]),     # pseudonym, never a real name
        "protocol": parts[1] if len(parts) > 1 else None,
        "date": parts[2] if len(parts) > 2 else None,
        "session": session,
        "game_log": game_path.name if game_path.exists() else None,
        "sync_id": rec["sync_id"],
        "sync_check": sync,
        "sampling_rate_hz": FS,
        "channels": CHANNELS,
        "hardware": {k: v.item() if hasattr(v, "item") else v for k, v in hardware.items()},
        "phases": [{"block": int(b.block), "phase": b.phase, "label": b.label,
                    "start_s": round(float(b.t0), 3), "end_s": round(float(b.t1), 3)}
                   for b in blocks.itertuples()],
        "manual": manual,
    }
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return meta


# ----------------------------------------------------------------------- 7. quick look
def quick_look(path: Path, name: str, rec: dict, blocks: pd.DataFrame) -> None:
    """Raw signals only: whole session, plus 6 s of ECG in the middle of two blocks."""
    t, colors = rec["t"], {"rest": "#eef1f2", "task": "#fde3cc"}
    fig, ax = plt.subplots(4, 1, figsize=(14, 10))
    for a, key, label in [(ax[0], "ecg", "ECG raw (ADC)"), (ax[1], "gsr", "GSR raw (ADC)")]:
        for b in blocks.itertuples():
            a.axvspan(b.t0, b.t1, color=colors[b.phase], zorder=0)
            a.text(b.t0 + 2, 1.01, b.label, transform=a.get_xaxis_transform(), va="bottom", fontsize=9)
        a.plot(t, rec[key], lw=0.3 if key == "ecg" else 0.8, color="#264a42")
        a.set(ylabel=label, xlim=(t[0], t[-1]))
    for a, b in zip(ax[2:], blocks.iloc[:2].itertuples()):       # first rest, first task
        start = (b.t0 + b.t1) / 2
        w = (t >= start) & (t < start + 6)
        a.plot(t[w], rec["ecg"][w], lw=0.9, color="#264a42")
        bad = w & clipped(rec["ecg"])
        a.plot(t[bad], rec["ecg"][bad], ".", ms=5, color="#c0392b")
        a.set(ylabel="ECG raw (ADC)", xlim=(start, start + 6))
        a.set_title(f"{b.label}: 6 s of ECG (red = ADC limit reached)", fontsize=10, loc="left")
    ax[-1].set_xlabel("time since recording start (s)")
    fig.suptitle(f"{name} – raw signals")
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=100)
    plt.close(fig)


# ----------------------------------------------------------------------- one recording
def acquire(bin_path: Path, out_dir: Path) -> dict:
    name = bin_path.stem
    rec = load_bsp3(bin_path)
    hardware = hardware_report(rec)
    blocks = blocks_from_events(rec["events"])
    task_names, _, info = read_game_log(bin_path.with_name(name + "_game.csv"))
    blocks["label"] = label_blocks(blocks, task_names)
    sync = check_sync(rec["sync_id"], info.get("sync_id"))
    quick_look(out_dir / name / "quicklook.png", name, rec, blocks)
    return write_metadata(bin_path, rec, hardware, blocks, sync)


def main(raw_dir: Path, out_dir: Path, only: str | None = None, download: str | None = None) -> None:
    if download:
        print(f"downloading from {BOARD_URL} …")
        print(f"saved {download_recording(download, raw_dir).name}")
        only = download
    bins = sorted(p for p in raw_dir.glob("*.bin") if only is None or p.stem.startswith(only))
    if not bins:
        raise SystemExit(f"no .bin files in {raw_dir}")
    for p in bins:
        print(f"→ {p.name}")
        try:
            m = acquire(p, out_dir)
        except Exception as err:                      # one broken file must not stop the rest
            print(f"   FAILED: {err}")
            continue
        h = m["hardware"]
        print(f"   {h['fs_achieved_hz']} Hz, jitter {h['jitter_std_us']} µs, lost {h['lost_samples']}, "
              f"ECG clipped {h['ecg_clipped_pct']} %, sync_id: {m['sync_check']}")


if __name__ == "__main__":
    repo = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", type=Path, default=repo / "data" / "raw")
    ap.add_argument("--out", type=Path, default=repo / "data" / "processed")
    ap.add_argument("--only", help="process only recordings whose file name starts with this")
    ap.add_argument("--download", metavar="NAME", help="first fetch the recording from the board, save it as NAME.bin")
    a = ap.parse_args()
    main(a.raw, a.out, a.only, a.download)
