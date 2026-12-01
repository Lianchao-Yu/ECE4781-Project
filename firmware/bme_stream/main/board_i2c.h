/*
 * Shared I2C bus for the BME board peripherals.
 *
 * The EDA board (TLA2022, 0x48) and the haptic driver (DRV2605L, 0x5A)
 * share one bus on the pins from menuconfig. This module owns the bus so
 * every driver just asks for the handle and adds its own device; init is
 * idempotent, so whichever driver runs first creates it.
 *
 * The new ESP-IDF i2c_master driver is thread-safe: the 1 kHz sampler reads
 * EDA from one task while the button task triggers haptics from another.
 */
#pragma once

#include <stdbool.h>

#include "esp_err.h"
#include "driver/i2c_master.h"

/* Create the bus on first call; later calls return ESP_OK immediately. */
esp_err_t board_i2c_init(void);

/* Bus handle, or NULL if board_i2c_init() failed. */
i2c_master_bus_handle_t board_i2c_bus(void);

/* True once the bus exists. */
bool board_i2c_ready(void);

/* Probe the standard 7-bit range and log every address that answers. */
void board_i2c_scan(void);
