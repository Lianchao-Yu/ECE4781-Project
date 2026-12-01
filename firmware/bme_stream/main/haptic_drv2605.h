/*
 * DRV2605L haptic motor driver (Adafruit breakout) on the shared I2C bus.
 *
 * The DRV2605L (I2C address 0x5A) is driven in RTP (real-time playback)
 * mode: the firmware writes an amplitude to RTP_INPUT and the actuator runs
 * until the value is cleared. That makes the vibration duration software-
 * controlled instead of fixed by a ROM waveform effect.
 *
 * Actuator type comes from menuconfig:
 *   - ERM (eccentric rotating mass, the motor in the Adafruit kit):
 *     open-loop drive.
 *   - LRA (linear resonant actuator): open-loop with the standard 200 Hz
 *     period (0x33 in OL_LRA_PERIOD).
 *
 * haptic_vibrate(ms) starts the motor and a one-shot esp_timer stops it
 * after `ms`; calling it again restarts the countdown. A small task does the
 * stop write so the timer callback stays trivial.
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

/* Configure the DRV2605L (RTP mode, actuator type). Safe to call when the
 * board is absent: it logs one warning and later calls do nothing. */
void haptic_init(void);

/* True when the DRV2605L answered at init time. */
bool haptic_ready(void);

/* Drive the actuator at the configured amplitude for `duration_ms`.
 * Calling it again while running restarts the full duration. */
void haptic_vibrate(uint32_t duration_ms);

/* Stop immediately. */
void haptic_stop(void);
