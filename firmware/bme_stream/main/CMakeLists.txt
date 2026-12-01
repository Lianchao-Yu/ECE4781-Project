idf_component_register(
    SRCS "main.c" "ble_bme.c" "sensor_adc.c" "eda_tla2022.c"
         "board_i2c.c" "haptic_drv2605.c"
         "audio_player.c" "audio_clip.c" "button.c" "audio_control.c"
    INCLUDE_DIRS "."
    REQUIRES bt nvs_flash esp_adc esp_timer driver esp_driver_i2c
    # Baked into the firmware; audio_clip.c parses it at runtime.
    # Drop the sound to use into ../audio/notify.wav (16 kHz, 16-bit, mono PCM).
    EMBED_FILES "../audio/notify.wav"
)
