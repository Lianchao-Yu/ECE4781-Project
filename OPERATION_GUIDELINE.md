# Project-BME

ESP32-S3 firmware that samples **EMG / PPG / EDA**, streams them over BLE at
~100 frames/s, and two PC viewers that plot the data live. A push button plays
a short chime and marks that instant on the waveforms.

## Wiring

### Pin summary

| ESP32-S3 pin | Connected to | Purpose |
|---|---|---|
| GPIO4 | EMG front-end output | ADC1 channel 3 |
| GPIO5 | PPG front-end output | ADC1 channel 4 |
| GPIO8 | EDA board **SDA** | I2C data |
| GPIO9 | EDA board **SCL** | I2C clock |
| GPIO15 | MAX98357A **BCLK** | I2S bit clock |
| GPIO16 | MAX98357A **LRC** | I2S word select |
| GPIO17 | MAX98357A **DIN** | I2S data |
| GPIO18 | Button → GND | plays the chime, active low |
| GND | all grounds | common ground |

### Analog inputs (EMG / PPG)

| Channel | ESP32-S3 | ADC1 | Sample rate |
|---|---|---|---|
| EMG | GPIO4 | CH3 | 1 kHz |
| PPG | GPIO5 | CH4 | 100 Hz |

- Input range **0–3.1 V** with 12 dB attenuation. Never exceed 3.3 V.
- Connect the analog front-end ground to the board GND.
- Pins left **floating** = bench mode: readings are noise, useful for testing
  the BLE link and the viewer without sensors.
- The firmware only uses ADC1 (ADC2 is unavailable while Wi-Fi is active).
- Change pins in `menuconfig → BME acquisition`.

### EDA: I2C skin-conductance board

EDA is **not** sampled by the internal ADC. It comes from the
[ProtoCentral tinyGSR](https://github.com/Protocentral/protocentral_tinygsr_arduino)
board (0.5007 V constant-voltage excitation, OPA2333 transimpedance, TI
TLA2022 ADC) over I2C. The DRV2605L haptic driver uses the same bus
(address 0x5A, see below):

| EDA board | ESP32-S3 |
|---|---|
| SDA | GPIO8 |
| SCL | GPIO9 |
| VCC | 3V3 (board accepts 3.3–5 V) |
| GND | GND |

- I2C address: **0x48** on tinyGSR v2/v3 (ADDR → GND), **0x49** on the
  original v1 (ADDR → VDD), **0x4B** when ADDR is tied to SCL
  (`menuconfig → BME acquisition → EDA board I2C address`). The firmware
  probes all three and logs a bus scan if none answers.
- GPIO8/GPIO9 are the conventional ESP32-S3 I2C pair and are plain I/O pins
  (unlike GPIO3/GPIO46, which are strapping pins and on some boards are
  pulled low at reset).
- **VCC must be connected**: an unpowered board's onboard pull-ups tie
  SDA/SCL to a dead rail, so the bus reads low and no address answers.
  The boot log prints the raw idle levels (`SDA=1 SCL=1` means the wiring
  is good).
- The ADC is configured exactly like the vendor library: AIN0–AIN1
  differential, ±2.048 V PGA, continuous **128 SPS**. One count = 1 mV =
  **0.05095 µS**, full scale ≈ 0..104 µS. Negative readings are clamped to
  0 (no-contact = 0 µS).
- Output is **absolute conductance in units of 0.01 µS** (0.0509 µS per
  count), so 10.00 µS ≈ 1000 in the frame; the host applies a 0.25 s
  moving average.
- Without the board attached the firmware logs one warning and streams a
  flat 0 instead of EDA data; the viewer labels the pane "no board detected".
- The board also has a 100 kΩ 0.1 % calibration jumper (10.00 µS) for a
  one-point self-check: short the electrode leads across it and the plot
  should read ~1000.

### Haptics: DRV2605L

The Adafruit DRV2605L breakout shares the EDA I²C bus (same GPIO8/GPIO9
wires, address **0x5A**). Every button press plays one waveform effect
together with the chime.

| DRV2605L | ESP32-S3 |
|---|---|
| VIN | 3V3 (the board also accepts 5 V) |
| GND | GND |
| SDA | GPIO8 |
| SCL | GPIO9 |
| Motor | ERM/LRA on the screw terminal or JST |

- Effect number, actuator type (ERM/LRA) and the I²C address live in
  `menuconfig → BME haptics (DRV2605L)`. The driver runs the DRV2605L in
  **RTP mode**, so the vibration lasts exactly the configured
  **`BME_HAPTIC_DURATION_MS` (default 10000 ms = 10 s)** at
  `BME_HAPTIC_AMPLITUDE` (0–127, default full drive). Pressing the button
  again restarts the 10 s countdown.
- ERM runs in open-loop mode, so no motor calibration is needed. LRA uses
  the standard 200 Hz open-loop period.
- Without the board attached the firmware logs one warning and everything
  else (chime, BLE, EDA) keeps working.
- The press handler is in `main.c` (`on_button_press`): haptic trigger,
  then the BLE button event; `audio_control` starts the chime independently.

### Audio: MAX98357A

| MAX98357A | ESP32-S3 / supply |
|---|---|
| VIN | 5 V (separate 5 V supply recommended, common GND) |
| GND | GND |
| BCLK | GPIO15 |
| LRC | GPIO16 |
| DIN | GPIO17 |
| SD | 3V3, or leave floating |
| GAIN | leave floating (9 dB) |
| + / − | 4 Ω 3 W speaker |

`SD` selects the channel: 3V3 plays the left slot, floating averages L+R. The
firmware sends the same sample in both slots, so either wiring gives full
volume. A 3 W amp on the USB rail can brown out the board at high volume.

### Changing the sound

The sound lives in **`firmware/bme_stream/audio/notify.wav`**. Drop in a
recorded or downloaded clip under that name, rebuild and flash — no code
changes.

- WAV, PCM, 16-bit, **mono**; 16 kHz recommended (up to 48 kHz works)
- keep the file name `notify.wav`: the linker symbol comes from it
- convert anything else with ffmpeg:

```bash
ffmpeg -i input.mp3 -ac 1 -ar 16000 -sample_fmt s16 -c:a pcm_s16le notify.wav
```

```powershell
. F:\Espressif\idf.ps1
cd firmware\bme_stream
idf.py -B F:\Espressif\builds\bme_stream -p COM3 build flash
```

The boot log confirms the clip: `audio_clip: clip ready: 20800 samples @
16000 Hz (1.30 s)`. A wrong format logs `unsupported WAV: ...` and the button
stays silent. The clip is stored in flash (~32 KB per second), so keep it to a
few seconds.

### Button

Wire the button between **GPIO18** and **GND**. The internal pull-up is used,
so no external resistor is needed. One press plays the chime once (debounced,
no repeat while held).

## Quick start

Build and flash (environment is already installed at `F:\Espressif`):

```powershell
. F:\Espressif\idf.ps1
cd firmware\bme_stream
idf.py -B F:\Espressif\builds\bme_stream -p COM3 flash monitor
```

The first build of a fresh checkout also needs
`idf.py -B F:\Espressif\builds\bme_stream set-target esp32s3`.

Start the desktop viewer (auto-connects to `BME-S3`):

```powershell
host\run_host.ps1 --auto-connect
```

Browser version (Chrome / Edge): `host\run_web.ps1`.

### Signal samples

Two 20 s recordings are in `signal/`:

- `real_bme_20s.csv` — real captures from the public BioSPPy example
  recordings: two EMG contraction bursts, a ~60 bpm PPG, and one large EDA
  response. The three channels come from separate example captures, mapped to
  mV / µS and placed on a common 1 ms timebase.
- `simulated_bme_20s.csv` — synthetic EMG bursts, ~70 bpm PPG, and EDA
  drift with three SCRs.

Click **Import CSV** in the viewer to play either one in real time; the app
disconnects BLE first, so file and live data never mix. Regenerate them with:

```powershell
python signal\make_real_bme.py
python signal\make_simulated_bme.py --duration 60
```

`make_real_bme.py` downloads the ~1.9 MB BioSPPy source captures once into the
system temp folder; `make_simulated_bme.py` uses only the standard library.

## Using it

| Control | Action |
|---|---|
| Device button | plays the chime; the PC draws an amber marker. Hover it for `Button pressed · t = 12.34 s` |
| Connect / Disconnect | open or close the BLE link |
| Stop sampling | stops acquisition; the program and the 60 s history stay alive, press `Resume sampling` to continue |
| Window / Detail / Zoom | time span, display decimation, magnification (panes auto-fit so traces stay in view) |
| Center | re-centres the panes |
| Import CSV | play a timestamped CSV in real time (sample: `signal/`); goes offline first |
| Export CSV | save the buffered history (up to 60 s) as a table: `time_s, emg_mv, ppg_mv, eda_us, marker` |
| Slider / Latest | freeze and review history / jump back to live |
| Mouse hover | time and amplitude under the cursor |

## Data format

Each BLE frame is 31 bytes: 10 EMG samples at 1 kHz, one PPG and one EDA sample
at 100 Hz. See `docs/PROTOCOL.md` for the layout, UUIDs and the button event
characteristic.

## Files

```
firmware/bme_stream/   ESP-IDF firmware (BLE, ADC, audio, button)
host/python/           desktop viewer (PyQt6) + link self-test
host/web/              Web Bluetooth page
signal/                real/simulated CSV samples + generators for Import CSV
docs/PROTOCOL.md       BLE protocol
OPERATION_GUIDELINE.md day-to-day operating checklist
```

## Board and recovery

ESP32-S3 (8 MB PSRAM, 16 MB flash), BLE name `BME-S3`. The original firmware
was backed up before flashing:

```powershell
. F:\Espressif\idf.ps1
esptool.py -p COM3 -b 2000000 write_flash 0 F:\Espressif\backups\esp32s3_16MB_20261120.bin
```
