/*
 * EDA skin-conductance board (ProtoCentral tinyGSR, v2/v3) over I2C.
 *
 * The tinyGSR is an open-source board built around the TI TLA2022 12-bit
 * delta-sigma ADC. It applies a 0.5007 V constant-voltage excitation to the
 * skin and converts the resulting current with a 39.2 kOhm transimpedance
 * stage (OPA2333), read differentially as AIN0-AIN1:
 *
 *     G[uS] = V_diff / (0.5007 V * 39.2 kOhm) * 1e6
 *
 * The ADC runs continuously at 128 SPS with the +/-2.048 V PGA
 * (1 LSB = 1 mV = 0.05095 uS), so the full scale is about 0..104 uS.
 * The output of eda_tla2022_read() is conductance in units of 0.01 uS
 * (centimicrosiemens) to fit the int16 frame field; negative readings are
 * clamped to 0 like the vendor library does.
 *
 * I2C address: 0x48 on v2/v3 (ADDR strapped to GND), 0x49 on the original
 * v1 (ADDR to VDD), or 0x4B when ADDR is tied to SCL. The driver probes
 * all three, so a moved strap or a legacy board still works.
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
