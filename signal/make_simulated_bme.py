#!/usr/bin/env python3
"""Create a timestamped simulated BME recording for the desktop viewer.

The output uses the same CSV format as bme_plot.py's Export CSV:

    time_s, emg_mv, ppg_mv, eda_us, marker

Rows are 1 ms EMG samples; the PPG/EDA value is held for each 10-row frame.
Load the file with the viewer's "Import CSV" button to play it in real time.

    python signal/make_simulated_bme.py
    python signal/make_simulated_bme.py --duration 60 --out signal/long.csv
"""

from __future__ import annotations

import argparse
import csv
import math
import random
from pathlib import Path

FRAME = 10          # EMG samples per 100 Hz frame
FS_EMG = 1000       # Hz
FS_SLOW = 100       # Hz

# (start s, duration s, peak mV)
EMG_BURSTS = (
    (2.0, 1.0, 1.1),
    (8.0, 1.4, 0.8),
    (14.5, 0.9, 1.4),
)
# (start s, amplitude uS)
SCR_EVENTS = (
    (3.0, 1.2),
    (9.0, 2.0),
    (15.0, 1.5),
)
# Event-marker instants, aligned to 100 Hz frames.
MARKERS = (2.0, 8.0, 14.5)


def gauss(x: float, mu: float, sigma: float) -> float:
    return math.exp(-0.5 * ((x - mu) / sigma) ** 2)


def emg_sample(t: float, rng: random.Random) -> float:
    """Bipolar EMG: low noise plus three burst envelopes."""
    value = rng.gauss(0.0, 0.03)
    for start, duration, amp in EMG_BURSTS:
        u = (t - start) / duration
        if 0.0 <= u <= 1.0:
            env = math.sin(math.pi * u) ** 2
            carrier = (
                0.55 * math.sin(2 * math.pi * 95.0 * (t - start))
                + 0.30 * math.sin(2 * math.pi * 157.0 * t + 0.7)
                + 0.15 * math.sin(2 * math.pi * 233.0 * t + 1.9)
            )
            value += amp * env * carrier
    return value


def ppg_sample(t: float, rng: random.Random) -> float:
    """~70 bpm pulse with a dicrotic notch and a little baseline wander."""
    phase = (t / 0.86 + 0.02 * math.sin(2 * math.pi * 0.13 * t)) % 1.0
    value = (
        2.2 * gauss(phase, 0.12, 0.055)
        + 0.7 * gauss(phase, 0.36, 0.085)
        + 0.25 * math.sin(2 * math.pi * 0.17 * t + 0.4)
    )
    return value - 0.15 + rng.gauss(0.0, 0.015)


def eda_sample(t: float, rng: random.Random) -> float:
    """Slow skin-conductance drift with three phasic responses (SCRs)."""
    value = (
        6.0
        - 0.012 * t
        + 0.12 * math.sin(2 * math.pi * 0.015 * t)
        + 0.04 * math.sin(2 * math.pi * 0.05 * t + 1.0)
    )
    for start, amp in SCR_EVENTS:
        dt = t - start
        if dt > 0.0:
            value += amp * (1.0 - math.exp(-dt / 0.7)) * math.exp(-dt / 5.0)
    return max(0.0, value + rng.gauss(0.0, 0.01))


def generate(out: Path, duration: float, seed: int) -> tuple[int, int]:
    rng = random.Random(seed)
    frames = int(duration * FS_SLOW)
    marker_frames = {
        int(round(t * FS_SLOW)) for t in MARKERS if 0.0 <= t < duration
    }

    out.parent.mkdir(parents=True, exist_ok=True)
    emg_lo = emg_hi = 0.0
    with out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["time_s", "emg_mv", "ppg_mv", "eda_us", "marker"])
        for frame in range(frames):
            t_slow = frame / FS_SLOW
            ppg = ppg_sample(t_slow, rng)
            eda = eda_sample(t_slow, rng)
            label = "Button pressed" if frame in marker_frames else ""
            for k in range(FRAME):
                t = t_slow + k / FS_EMG
                emg = emg_sample(t, rng)
                emg_lo = min(emg_lo, emg)
                emg_hi = max(emg_hi, emg)
                writer.writerow([
                    f"{t:.3f}",
                    f"{emg:.3f}",
                    f"{ppg:.3f}",
                    f"{eda:.3f}",
                    label if k == 0 else "",
                ])
    print(f"wrote {out}: {frames} frames, {frames / FS_SLOW:.1f} s, "
          f"EMG {emg_lo:.2f}..{emg_hi:.2f} mV")
    return frames, frames * FRAME


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=float, default=20.0,
                        help="length in seconds (default: 20)")
    parser.add_argument("--seed", type=int, default=7,
                        help="random seed (default: 7)")
    parser.add_argument("--out", type=Path,
                        help="output CSV (default: signal/simulated_bme_<n>s.csv)")
    args = parser.parse_args()
    if args.duration <= 0:
        parser.error("--duration must be positive")
    out = args.out or Path(__file__).with_name(
        f"simulated_bme_{args.duration:g}s.csv")
    generate(out, args.duration, args.seed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
