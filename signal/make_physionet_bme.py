#!/usr/bin/env python3
"""Build extra 20 s playback files from real PhysioNet recordings.

Sources (all Open Access, downloaded from the PhysioNet S3 mirror):

    EMG  "Surface EMG during ground walking" (semg), 2 kHz WFDB
    PPG  Empatica E4 BVP, 64 Hz
    EDA  Empatica E4 EDA, 4 Hz, in uS
         from "Wearable Device Dataset from Induced Stress and Structured
         Exercise Sessions"

Two bundles are written, each with a different subject/session:

    real_bme_s17_20s.csv   EMG semg S1 10-30 s, Empatica S17 190-210 s
    real_bme_s05_20s.csv   EMG semg S2  0-20 s, Empatica S05 900-920 s

PPG/EDA in each file come from the same real session; the EMG channel is a
separate real walking recording (the wearable has no EMG). Output layout is
the viewer's CSV format:

    time_s, emg_mv, ppg_mv, eda_us, marker

    python signal/make_physionet_bme.py
"""

from __future__ import annotations

import argparse
import csv
import re
import tempfile
import urllib.request
from pathlib import Path

import numpy as np

S3 = "https://physionet-open.s3.amazonaws.com"
SEMG = S3 + "/semg/1.0.0"
E4 = (S3 + "/wearable-device-dataset/1.0.0/Wearable_Dataset/STRESS")

SECONDS = 20
FS_EMG = 2000       # semg source rate
FS_OUT = 1000       # CSV EMG rate
FRAME = 10          # EMG rows per 100 Hz frame


def download(url: str, path: Path, byte_range: tuple[int, int] | None = None
             ) -> bytes:
    if path.exists():
        return path.read_bytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    headers = {}
    if byte_range is not None:
        headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    path.write_bytes(data)
    return data


def parse_header(text: str) -> tuple[int, list[tuple[float, float, str]]]:
    lines = text.splitlines()
    fields = lines[0].split()
    nsig = int(fields[1])
    channels = []
    for line in lines[1:1 + nsig]:
        parts = line.split()
        match = re.match(r"([-0-9.]+)\(([-0-9]+)\)", parts[2])
        if match is None:
            raise ValueError(f"bad WFDB header line: {line}")
        gain = float(match.group(1))
        baseline = float(match.group(2))
        unit = parts[2].rsplit("/", 1)[-1]
        channels.append((gain, baseline, unit))
    return nsig, channels


def load_semg(record: str, channel: int, start_s: int,
              cache: Path) -> tuple[np.ndarray, str]:
    """Fetch the needed 20 s slice with an HTTP range request."""
    header_path = cache / f"{record}.hea"
    data = download(f"{SEMG}/{record}.hea", header_path)
    nsig, channels = parse_header(data.decode())
    gain, baseline, unit = channels[channel]
    frame_bytes = nsig * 2
    first = start_s * FS_EMG * frame_bytes
    last = first + SECONDS * FS_EMG * frame_bytes - 1
    raw = download(f"{SEMG}/{record}.dat", cache / f"{record}_{start_s}.dat",
                   (first, last))
    digital = np.frombuffer(raw, dtype="<i2").reshape(-1, nsig)
    values = (digital[:, channel].astype(np.float64) - baseline) / gain
    if unit != "uV":
        raise ValueError(f"unexpected EMG unit {unit!r}")
    values /= 1000.0  # uV -> mV
    # 2 kHz -> 1 kHz without aliasing.
    values = values.reshape(-1, 2).mean(axis=1)
    return values, f"semg {record} ch{channel} @ {start_s}-{start_s + SECONDS} s"


def load_e4(subject: str, kind: str, start_s: int,
            cache: Path) -> tuple[np.ndarray, float]:
    """Return (samples, fs) of one Empatica E4 CSV file."""
    path = cache / f"{subject}_{kind}.csv"
    download(f"{E4}/{subject}/{kind}.csv", path)
    raw = np.loadtxt(path, skiprows=2)
    fs = 64.0 if kind == "BVP" else 4.0
    first = int(start_s * fs)
    return raw[first:first + SECONDS * int(fs)], fs


def resample(values: np.ndarray, fs_in: float,
             fs_out: float = 100.0) -> np.ndarray:
    t_in = np.arange(values.size) / fs_in
    t_out = np.arange(SECONDS * int(fs_out)) / fs_out
    return np.interp(t_out, t_in, values)


def build_one(emg: np.ndarray, bvp: np.ndarray, eda: np.ndarray,
              bvp_fs: float, eda_fs: float) -> tuple[np.ndarray, ...]:
    # EMG is already in mV on the CSV grid.
    emg_mv = emg[:SECONDS * FS_OUT]

    # Empatica BVP is uncalibrated; keep its shape and give it a typical
    # 3 mV peak-to-peak display range.
    ppg = resample(bvp, bvp_fs)
    lo, hi = np.percentile(ppg, [1, 99])
    ppg_mv = (ppg - np.median(ppg)) / max(hi - lo, 1e-9) * 3.0

    # E4 EDA is already absolute conductance in uS.
    eda_us = resample(eda, eda_fs)
    return emg_mv, ppg_mv, eda_us


def write_csv(path: Path, emg_mv: np.ndarray, ppg_mv: np.ndarray,
              eda_us: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time_s", "emg_mv", "ppg_mv", "eda_us", "marker"])
        for frame in range(SECONDS * 100):
            for k in range(FRAME):
                row = frame * FRAME + k
                writer.writerow([
                    f"{row / FS_OUT:.3f}",
                    f"{emg_mv[row]:.3f}",
                    f"{ppg_mv[frame]:.3f}",
                    f"{eda_us[frame]:.3f}",
                    "",
                ])
    print(f"wrote {path.name}: EMG {emg_mv.min():.2f}..{emg_mv.max():.2f} mV, "
          f"PPG {ppg_mv.min():.2f}..{ppg_mv.max():.2f} mV, "
          f"EDA {eda_us.min():.1f}..{eda_us.max():.1f} uS")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path,
                        help="output directory (default: next to this script)")
    parser.add_argument("--cache", type=Path,
                        help="download cache (default: system temp)")
    args = parser.parse_args()
    cache = args.cache or Path(tempfile.gettempdir()) / "bme-physionet"
    out_dir = args.out_dir or Path(__file__).parent

    jobs = (
        ("real_bme_s17_20s.csv", "S1", 1, 10, "S17", 190),
        ("real_bme_s05_20s.csv", "S2", 2, 0, "S05", 900),
    )
    for name, record, channel, emg_start, subject, start in jobs:
        emg, emg_note = load_semg(record, channel, emg_start, cache)
        bvp, bvp_fs = load_e4(subject, "BVP", start, cache)
        eda, eda_fs = load_e4(subject, "EDA", start, cache)
        emg_mv, ppg_mv, eda_us = build_one(emg, bvp, eda, bvp_fs, eda_fs)
        write_csv(out_dir / name, emg_mv, ppg_mv, eda_us)
        print(f"  EMG: {emg_note}; PPG/EDA: E4 {subject} @ {start}-"
              f"{start + SECONDS} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
