#!/usr/bin/env python3
"""Build a 20 s playback file from real public biosignal recordings.

The samples come from the BioSPPy example recordings (1 kHz, real device
captures), downloaded once and cached outside the repository:

    EMG  examples/emg_1.txt   first 20 s (two contractions)
    PPG  examples/ppg.txt     full 20 s
    EDA  examples/eda.txt     seconds 50-70 (one large SCR)

EMG is high-passed to remove baseline drift, the slow channels are averaged
down to 100 Hz, and the amplitudes are mapped to the units the viewer expects
(mV / mV / uS). The output uses the same CSV layout as bme_plot.py:

    time_s, emg_mv, ppg_mv, eda_us, marker

    python signal/make_real_bme.py
"""

from __future__ import annotations

import argparse
import csv
import tempfile
import urllib.request
from pathlib import Path

import numpy as np

BASE = ("https://raw.githubusercontent.com/scientisst/BioSPPy/"
        "main/examples/")
SOURCES = {
    "emg": BASE + "emg_1.txt",
    "ppg": BASE + "ppg.txt",
    "eda": BASE + "eda.txt",
}

FRAME = 10          # 1 kHz EMG rows per 100 Hz frame
FS_EMG = 1000
SECONDS = 20


def load_signal(kind: str, cache: Path) -> np.ndarray:
    path = cache / f"{kind}.txt"
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        print(f"downloading {SOURCES[kind]}")
        with urllib.request.urlopen(SOURCES[kind], timeout=60) as resp:
            path.write_bytes(resp.read())
    return np.loadtxt(path, comments="#")


def moving_average(values: np.ndarray, window: int) -> np.ndarray:
    """Edge-padded boxcar; subtracting it is a cheap EMG high-pass."""
    pad_left = window // 2
    padded = np.pad(values, (pad_left, window - 1 - pad_left), mode="edge")
    return np.convolve(padded, np.ones(window) / window, mode="valid")


def build(cache: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    emg = load_signal("emg", cache)[: SECONDS * FS_EMG]
    ppg = load_signal("ppg", cache)[: SECONDS * FS_EMG]
    eda = load_signal("eda", cache)[50 * FS_EMG: 70 * FS_EMG]
    if (emg.size < SECONDS * FS_EMG or ppg.size < SECONDS * FS_EMG
            or eda.size < SECONDS * FS_EMG):
        raise ValueError("downloaded BioSPPy examples are shorter than expected")

    # Surface EMG is AC: remove the DC/electrode drift, then scale so quiet
    # baseline noise is ~0.05 mV and a contraction peaks around 2-4 mV.
    emg_ac = emg - moving_average(emg, 201)
    emg_mv = emg_ac * 0.008

    # 1 kHz -> 100 Hz. Averaging also low-passes the slow channels.
    ppg_frames = ppg[: SECONDS * FS_EMG].reshape(-1, FRAME).mean(axis=1)
    eda_frames = eda.reshape(-1, FRAME).mean(axis=1)

    # Zero-centre the PPG and give it a realistic 1-3 mV pulse amplitude.
    ppg_mv = (ppg_frames - np.median(ppg_frames)) * 0.08

    # Map the selected EDA response to a plausible 4-12 uS conductance span.
    lo, hi = float(eda_frames.min()), float(eda_frames.max())
    eda_us = 4.0 + (eda_frames - lo) / (hi - lo) * 8.0

    return emg_mv, ppg_mv, eda_us


def write(path: Path, emg_mv: np.ndarray, ppg_mv: np.ndarray,
          eda_us: np.ndarray) -> None:
    frames = ppg_mv.size
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time_s", "emg_mv", "ppg_mv", "eda_us", "marker"])
        for frame in range(frames):
            t_frame = frame / 100.0
            for k in range(FRAME):
                row = frame * FRAME + k
                writer.writerow([
                    f"{row / FS_EMG:.3f}",
                    f"{emg_mv[row]:.3f}",
                    f"{ppg_mv[frame]:.3f}",
                    f"{eda_us[frame]:.3f}",
                    "",
                ])
    print(f"wrote {path}: {frames} frames, {frames / 100.0:.1f} s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path,
                        help="output CSV (default: next to this script)")
    parser.add_argument("--cache", type=Path,
                        help="download cache (default: system temp)")
    args = parser.parse_args()
    cache = args.cache or Path(tempfile.gettempdir()) / "bme-real-sources"
    out = args.out or Path(__file__).with_name("real_bme_20s.csv")
    emg_mv, ppg_mv, eda_us = build(cache)
    write(out, emg_mv, ppg_mv, eda_us)
    print(f"ranges: EMG {emg_mv.min():.2f}..{emg_mv.max():.2f} mV, "
          f"PPG {ppg_mv.min():.2f}..{ppg_mv.max():.2f} mV, "
          f"EDA {eda_us.min():.2f}..{eda_us.max():.2f} uS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
