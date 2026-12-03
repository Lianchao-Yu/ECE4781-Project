# Signal samples

Both files are 20 s and use the desktop viewer's Import CSV layout:

```csv
time_s,emg_mv,ppg_mv,eda_us,marker
```

Rows are 1 ms EMG samples; PPG/EDA are held for the ten rows of each 100 Hz
frame. Import them with the viewer's **Import CSV** button (it goes offline and
plays the file in real time).

## `real_bme_20s.csv`

Real recordings from the public BioSPPy example captures:

| Channel | Source | Segment |
|---|---|---|
| EMG | [`examples/emg_1.txt`](https://github.com/scientisst/BioSPPy/blob/main/examples/emg_1.txt) | first 20 s, two contractions |
| PPG | [`examples/ppg.txt`](https://github.com/scientisst/BioSPPy/blob/main/examples/ppg.txt) | full 20 s |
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

## `simulated_bme_20s.csv`

Synthetic signal: three EMG bursts, ~70 bpm PPG with a dicrotic notch, EDA
drift plus three SCRs, and button markers at 2.0 / 8.0 / 14.5 s.

```powershell
python signal\make_simulated_bme.py
python signal\make_simulated_bme.py --duration 60
```
