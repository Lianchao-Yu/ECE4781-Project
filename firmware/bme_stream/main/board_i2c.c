#include "board_i2c.h"

#include <stdio.h>

#include "esp_check.h"
#include "esp_log.h"
#include "driver/gpio.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "board_i2c";

static i2c_master_bus_handle_t s_bus;
static bool s_initialized;

/* Read the raw levels with the internal pull-ups forced on, before the I2C
 * peripheral takes over the pins. Both must be high: a low line at this
 * point means an external pull-down (unpowered board, short, or a dev board
 * that ties the pin low), not a software problem.
 *
 * A few spare pins are sampled too: if the configured pair reads low while
 * the spares read high, the board (not the firmware) is holding those pins
 * down and a different pair should be configured. */
static void probe_pins_idle(void)
{
    /* GPIO0 is a control: it has a pull-up on essentially every dev board,
     * so it should read 1. If even that reads 0 the measurement is suspect. */
    static const int candidates[] = { 8, 9, 10, 11, 12, 13, 14, 21, 47, 48, 0 };
    const int n = sizeof(candidates) / sizeof(candidates[0]);

    for (int i = 0; i < n; i++) {
        gpio_set_direction(candidates[i], GPIO_MODE_INPUT);
        gpio_set_pull_mode(candidates[i], GPIO_PULLUP_ONLY);
    }
    vTaskDelay(pdMS_TO_TICKS(2));

    char line[160];
    int off = 0;
    for (int i = 0; i < n; i++) {
        off += snprintf(line + off, sizeof(line) - off, "GPIO%d=%d ",
                        candidates[i], gpio_get_level(candidates[i]));
        if (off >= (int)sizeof(line) - 16) {
            break;
        }
    }
    ESP_LOGI(TAG, "pull-up levels: %s", line);

    int sda = gpio_get_level(CONFIG_BME_I2C_SDA_GPIO);
    int scl = gpio_get_level(CONFIG_BME_I2C_SCL_GPIO);
    if (!(sda && scl)) {
        ESP_LOGW(TAG, "configured I2C pair SDA=GPIO%d SCL=GPIO%d reads %d/%d "
                 "(both must be 1; see the scan above for a usable pair)",
                 CONFIG_BME_I2C_SDA_GPIO, CONFIG_BME_I2C_SCL_GPIO, sda, scl);
    }
}

esp_err_t board_i2c_init(void)
{
    if (s_initialized) {
        return ESP_OK;
    }

    probe_pins_idle();

    i2c_master_bus_config_t bus_cfg = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = CONFIG_BME_I2C_SDA_GPIO,
        .scl_io_num = CONFIG_BME_I2C_SCL_GPIO,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        /* The peripheral boards have onboard pull-ups; the internal ones are
         * weak but help when a board is powered separately. */
        .flags = { .enable_internal_pullup = true },
    };
    ESP_RETURN_ON_ERROR(i2c_new_master_bus(&bus_cfg, &s_bus), TAG, "new bus");

    s_initialized = true;
    ESP_LOGI(TAG, "I2C bus on SDA=GPIO%d SCL=GPIO%d at 100 kHz",
             CONFIG_BME_I2C_SDA_GPIO, CONFIG_BME_I2C_SCL_GPIO);
    return ESP_OK;
}

i2c_master_bus_handle_t board_i2c_bus(void)
{
    return s_bus;
}

bool board_i2c_ready(void)
{
    return s_initialized;
}

void board_i2c_scan(void)
{
    if (!s_initialized) {
        return;
    }

    /* ~110 probes with the driver's timeout log enabled would flood the
     * console; mute the driver during the sweep. */
    esp_log_level_set("i2c.master", ESP_LOG_NONE);

    int found = 0;
    for (uint8_t a = 0x08; a <= 0x77; a++) {
        if (i2c_master_probe(s_bus, a, 10) == ESP_OK) {
            ESP_LOGW(TAG, "  I2C device found at 0x%02X", a);
            found++;
        }
    }

    esp_log_level_set("i2c.master", ESP_LOG_ERROR);
    if (!found) {
        ESP_LOGW(TAG, "  I2C scan: no device answered (check VCC/GND/SDA/SCL)");
    }
}
