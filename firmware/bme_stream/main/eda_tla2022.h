/*
 * EDA skin-conductance board over I2C.
 *
 * The front-end is an external open-source board built around the TI
 * TLA2022 12-bit delta-sigma ADC. It applies a 0.5 V constant-voltage
 * excitation to the skin and converts the resulting current with a
 * 39.2 kOhm transimpedance stage (OPA2333), so the differential
 * AIN0-AIN1 voltage is directly proportional to conductance:
 *
 *     V_adc = 0.5 V * G * 39.2 kOhm = 19600 * G  [V, S]
 *
 * The TLA2022 runs continuously at 920 SPS with the +/-2.048 V PGA
 * (1 LSB = 1 mV), which gives ~0.051 uS per LSB before host-side
 * averaging. The output of eda_tla2022_read() is conductance in
 * units of 0.01 uS (centimicrosiemens), so ~100 uS of full scale
 * maps cleanly onto the int16 frame field.
 *
 * I2C address: 0x48 by default, 0x49 with the ADDR jumper closed.
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

/* Configure the I2C bus (pins/address from menuconfig) and probe the board.
 * Safe to call when the board is absent: reads then return the last value
 * (0) and a throttled warning is logged. */
void eda_tla2022_init(void);

/* True when the board answered the address probe at init time. */
bool eda_tla2022_ready(void);

/* Call at BME_EDA_RATE_HZ (100 Hz). Always writes a value: the last good
 * reading on I2C failure, zero if the board was never seen. */
void eda_tla2022_read(int16_t *out_centi_us, bool *out_overrange);
