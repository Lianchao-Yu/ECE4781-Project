# Project-BME

A wearable prototype that acquires **EMG / PPG / EDA** signals, streams them over Bluetooth to a PC monitor, and responds to the device button with a chime and a vibration on the skin.

## How the system works

![System block diagram](picture/SystemDiagram.png)

*Prototype system block diagram.*

- **EMG** measures muscle activity; **EDA** measures skin conductance; **PPG** captures the pulse waveform used for heart rate.
- All three sensors feed the **ESP32** for signal acquisition; the RLD circuit reduces common-mode interference.
- Samples are sent over **Bluetooth** to the **PC Visualization Interface**, which displays the three waveforms in real time.
- A button press also enters the **Haptic Stimulation System**: when the audio starts, the vibration motor attached to the skin over the muscle activates immediately.

## Monitor

![Monitor UI](picture/Monitor.png)

*Monitor showing the end of a 20 s CSV playback.*

- **EMG** (top, 1 kHz): muscle contractions and resting noise.
- **PPG** (middle, 100 Hz): pulse waveform, with heart rate in the title (e.g. `HR 76 bpm`).
- **EDA** (bottom, 100 Hz): slow changes in skin conductance.
- **Connect / Disconnect** opens or closes the device link; **Clear** empties the current data.
- **Window / Detail / Zoom / Center** set the time span, display decimation, vertical zoom, and centering.
- **Import CSV** plays back a timestamped recording; **Export CSV** saves the buffered signals as a table.
- The bottom slider reviews the last 60 s; hovering over a pane reads the value at that instant.

![Paused playback and heart rate](picture/Monitor2.png)

*CSV playback paused at 15.1 / 20 s; the PPG title shows 76 bpm.*

- Playback can be paused and resumed; the button changes between **Pause playback** and **Resume playback**.
- Heart rate is estimated from approximately the newest 12 s of PPG. It shows `HR --` until enough data is available.
- After playback or acquisition stops, the buffered waveforms and the current heart rate remain visible.
