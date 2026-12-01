/*
 * DRV2605L haptic motor driver (Adafruit breakout) on the shared I2C bus.
 *
 * The DRV2605L (I2C address 0x5A) plays one of TI's built-in waveform
 * effects; it needs no PWM and no per-motor calibration in the default
 * open-loop setup used here.
 *
 * Actuator type comes from menuconfig:
 *   - ERM (eccentric rotating mass, the motor in the Adafruit kit):
 *     library 1 (TS2200 A) with ERM open loop enabled.
 *   - LRA (linear resonant actuator): library 6 with LRA open loop and the
 *     standard 200 Hz period (0x33 in OL_LRA_PERIOD).
 *
 * haptic_play() writes one waveform into sequence slot 1 and sets GO; the
 * device plays it once and clears GO when done. Calling it again restarts
 * the effect, which is what a button press should feel like.
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

/* Configure the DRV2605L and preload the default effect. Safe to call when
 * the board is absent: it logs one warning and later calls do nothing. */
void haptic_init(void);

/* True when the DRV2605L answered at init time. */
bool haptic_ready(void);

/* Play one waveform effect (1-123 for the ERM libraries). No-op if absent. */
void haptic_play(uint8_t effect);

/* Stop playback immediately (GO = 0). */
void haptic_stop(void);
