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
| GPIO6 | EDA front-end output | ADC1 channel 5 |
| GPIO15 | MAX98357A **BCLK** | I2S bit clock |
| GPIO16 | MAX98357A **LRC** | I2S word select |
| GPIO17 | MAX98357A **DIN** | I2S data |
| GPIO18 | Button → GND | plays the chime, active low |
| GND | all grounds | common ground |

### Analog inputs (EMG / PPG / EDA)

| Channel | ESP32-S3 | ADC1 | Sample rate |
|---|---|---|---|
| EMG | GPIO4 | CH3 | 1 kHz |
| PPG | GPIO5 | CH4 | 100 Hz |
| EDA | GPIO6 | CH5 | 100 Hz |

- Input range **0–3.1 V** with 12 dB attenuation. Never exceed 3.3 V.
- Connect the analog front-end ground to the board GND.
- Pins left **floating** = bench mode: readings are noise, useful for testing
  the BLE link and the viewer without sensors.
- The firmware only uses ADC1 (ADC2 is unavailable while Wi-Fi is active).
- Change pins in `menuconfig → BME acquisition`.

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

The sound lives in **`firmware/bme_stream/audio/notify.wav`** (16 kHz,
16-bit, mono PCM). Drop in a recorded or downloaded clip under that name,
rebuild, and it is baked into the firmware; `audio/README.md` has an `ffmpeg`
conversion example.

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

## Using it

| Control | Action |
|---|---|
| Device button | plays the chime; the PC draws an amber marker. Hover it for `Button pressed · t = 12.34 s` |
| Connect / Disconnect | open or close the BLE link |
| Stop sampling | stops acquisition; the program and the 60 s history stay alive, press `Resume sampling` to continue |
| Window / Detail / Zoom | time span, display decimation, magnification (panes auto-fit so traces stay in view) |
| Center | re-centres the panes |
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
