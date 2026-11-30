# audio/

Drop-in folder for the notification sound played by the button.

`notify.wav` is compiled into the firmware by `main/CMakeLists.txt`
(`EMBED_FILES "../audio/notify.wav"`), so replacing it only requires a rebuild.
The file name must stay `notify.wav`: ESP-IDF derives the linker symbol from
the file name, and `audio_clip.c` refers to `_binary_notify_wav_start`.

Requirements:

- **WAV, PCM (uncompressed)**
- **16-bit**
- **mono**
- **16 kHz** recommended (any rate up to 48 kHz works; the player reconfigures I2S)
- short clips: the whole file is stored in flash, ~32 KB per second

Anything recorded on a phone or downloaded from a sound library can be
converted with ffmpeg:

```bash
ffmpeg -i input.mp3 -ac 1 -ar 16000 -sample_fmt s16 -c:a pcm_s16le notify.wav
```

The parser in `audio_clip.c` validates the header at boot and logs
`clip ready: <n> samples @ <rate> Hz`; a wrong format produces
`unsupported WAV: ...` and the button stays silent.
