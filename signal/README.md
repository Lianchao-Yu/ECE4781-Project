# Signal samples

Four 20 s files use the desktop viewer's Import CSV layout:

```csv
time_s,emg_mv,ppg_mv,eda_us,marker
```

Rows are 1 ms EMG samples; PPG/EDA are held for the ten rows of each 100 Hz
frame. Import them with the viewer's **Import CSV** button (it goes offline and
plays the file in real time). The PPG pane estimates heart rate from the newest
12 s of the file and shows `HR --` until that much data has played.

## `real_bme_20s.csv`

Real recordings from the public BioSPPy example captures:

| Channel | Source | Segment |
|---|---|---|
| EMG | [`examples/emg_1.txt`](https://github.com/scientisst/BioSPPy/blob/main/examples/emg_1.txt) | first 20 s, two contractions |
| PPG | [`examples/ppg.txt`](https://github.com/scientisst/BioSPPy/blob/main/examples/ppg.txt) | full 20 s, ~94 bpm |
| EDA | [`examples/eda.txt`](https://github.com/scientisst/BioSPPy/blob/main/examples/eda.txt) | 50–70 s, one large SCR |

These are real device captures, but the three channels come from separate
BioSPPy example recordings rather than one synchronized session. Processing in
`make_real_bme.py`:

- EMG: subtract a 200 ms moving average (remove electrode drift), scale to mV.
- PPG: average 10 samples to 100 Hz, zero-centre, scale to mV.
- EDA: average 10 samples to 100 Hz, map the observed response to 4–12 µS.

Regenerate with (downloads ~1.9 MB once into the system temp folder):

```powershell
python signal\make_real_bme.py
```

The example files are part of the [BioSPPy](https://github.com/scientisst/BioSPPy)
repository (BSD-3-Clause). Keep that attribution if you redistribute the CSV.

## `real_bme_s17_20s.csv` and `real_bme_s05_20s.csv`

Two PhysioNet bundles with different subjects and segments:

| File | EMG | PPG + EDA |
|---|---|---|
| `real_bme_s17_20s.csv` | semg S1, left tibialis, 10–30 s | Empatica E4 **S17**, 190–210 s (~71 bpm) |
| `real_bme_s05_20s.csv` | semg S2, left tibialis, 0–20 s | Empatica E4 **S05**, 900–920 s (~74 bpm) |

PPG and EDA in each file come from the same real E4 session, so they are
synchronized. The wearable has no EMG, so the EMG channel is a separate real
walking recording. Processing in `make_physionet_bme.py`:

- EMG: WFDB `(digital - baseline) / gain`, µV → mV, 2 kHz → 1 kHz by averaging.
- PPG: E4 BVP 64 Hz → 100 Hz by interpolation, normalized to a 3 mV range.
- EDA: E4 absolute conductance 4 Hz → 100 Hz by interpolation, left in µS.

The E4 `HR.csv` supplies a reference used to sanity-check the viewer's heart
rate estimate for both bundles.

Regenerate with (downloads from the PhysioNet S3 mirror into the temp folder;
EMG uses HTTP range requests, so only the needed 20 s slices are fetched):

```powershell
python signal\make_physionet_bme.py
```

Sources: [PhysioNet semg](https://physionet.org/content/semg/1.0.0/) and
[Wearable Device Dataset from Induced Stress and Structured Exercise Sessions](https://physionet.org/content/wearable-device-dataset/1.0.0/)
(Hongn et al., 2025, doi:10.13026/zzf8-xv61), both Open Data Commons Attribution
(ODC-BY). Keep the citations if you redistribute these CSVs.

## `simulated_bme_20s.csv`

Synthetic signal: three EMG bursts, ~70 bpm PPG with a dicrotic notch, EDA
drift plus three SCRs, and button markers at 2.0 / 8.0 / 14.5 s.

```powershell
python signal\make_simulated_bme.py
python signal\make_simulated_bme.py --duration 60
```
