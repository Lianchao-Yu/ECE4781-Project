/*
 * TI TLA2022 driver for the I2C skin-conductance board.
 *
 * The TLA2022 is a stripped-down ADS1015: differential AIN0-AIN1 only,
 * data rates 128/250/490/920 SPS, same 16-bit register map (0x00
 * conversion, 0x01 config). We run it in continuous mode at 920 SPS and
 * just fetch the latest conversion every 10 ms from the 1 kHz sampler.
 */
#include "eda_tla2022.h"

#include <stdio.h>

#include "esp_check.h"
#include "esp_log.h"
#include "driver/gpio.h"
#include "driver/i2c_master.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "eda_tla2022";

#define TLA2022_REG_CONV 0x00
#define TLA2022_REG_CFG  0x01

/* Config: MUX=000 (AIN0-AIN1 differential; the TLA2022 only has this one
 * input pair - MUX 100..111 are single-ended options on the 4-channel
 * TLA2024), PGA=010 (+/-2.048 V), MODE=0 (continuous), DR=011 (920 SPS),
 * comparator off. */
#define TLA2022_CFG_CONTINUOUS 0x0460

/* Front-end scaling (see eda_tla2022.h): 1 LSB = 1 mV = 51/1000 uS,
 * so centi-uS = raw * 51 / 10. */
#define CONVERSION_NUMER 51
#define CONVERSION_DENOM 10

/* Consider the reading over-range when the ADC is within a few LSB of a
 * rail: the front-end output (and thus the skin current) is out of the
 * selected 0-100 uS window. */
#define OVERRANGE_MARGIN 8

#define I2C_TIMEOUT_MS 50

static i2c_master_bus_handle_t s_bus;
static i2c_master_dev_handle_t s_dev;
static bool s_ready;
static int16_t s_last_centi_us;
static uint32_t s_fail_count;

/* Log the first failure and then roughly one per 5 s (500 reads @ 100 Hz),
 * so a missing or wedged board does not flood the console. */
#define FAIL_LOG_INTERVAL 500

static esp_err_t tla2022_write_reg(uint8_t reg, uint16_t val)
{
    uint8_t buf[3] = { reg, (uint8_t)(val >> 8), (uint8_t)(val & 0xFF) };
    return i2c_master_transmit(s_dev, buf, sizeof(buf), I2C_TIMEOUT_MS);
}

static esp_err_t tla2022_read_reg16(uint8_t reg, uint16_t *val)
{
    uint8_t buf[2];
    esp_err_t err = i2c_master_transmit(s_dev, &reg, 1, I2C_TIMEOUT_MS);
    if (err != ESP_OK) {
        return err;
    }
    err = i2c_master_receive(s_dev, buf, sizeof(buf), I2C_TIMEOUT_MS);
    if (err != ESP_OK) {
        return err;
    }
    *val = (uint16_t)((buf[0] << 8) | buf[1]);
    return ESP_OK;
}

/* Log the addresses that answer on the bus; a missing board is the most
 * common reason for a flat EDA trace, so make the diagnosis visible. */
static void scan_bus(i2c_master_bus_handle_t bus)
{
    /* 110 probes with the driver's timeout log enabled would flood the
     * console; mute the driver during the sweep. */
    esp_log_level_set("i2c.master", ESP_LOG_NONE);

    int found = 0;
    for (uint8_t a = 0x08; a <= 0x77; a++) {
        if (i2c_master_probe(bus, a, 10) == ESP_OK) {
            ESP_LOGW(TAG, "  I2C device found at 0x%02X", a);
            found++;
        }
    }

    esp_log_level_set("i2c.master", ESP_LOG_ERROR);
    if (!found) {
        ESP_LOGW(TAG, "  I2C scan: no device answered (check VCC/GND/SDA/SCL)");
    }
}

/* Both lines must idle high before the first transaction; if they do not,
 * the board is unpowered or the wiring is wrong, which is a different (and
 * much more common) failure than a wrong address. */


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

void eda_tla2022_init(void)
{
    probe_pins_idle();

    i2c_master_bus_config_t bus_cfg = {
        .i2c_port = I2C_NUM_0,
        .sda_io_num = CONFIG_BME_I2C_SDA_GPIO,
        .scl_io_num = CONFIG_BME_I2C_SCL_GPIO,
        .clk_source = I2C_CLK_SRC_DEFAULT,
        .glitch_ignore_cnt = 7,
        /* The conductance board has onboard pull-ups; the internal ones are
         * weak but help when the board is powered separately. */
        .flags = { .enable_internal_pullup = true },
    };
    ESP_ERROR_CHECK(i2c_new_master_bus(&bus_cfg, &s_bus));

    /* Probe before adding the device: the board's ADDR jumper may move it
     * between 0x48 and 0x49, so accept either instead of silently going dark.
     * If neither answers, scan the bus once and log what is actually there. */
    uint8_t addr = (uint8_t)CONFIG_BME_I2C_EDA_ADDR;
    esp_err_t err = i2c_master_probe(s_bus, addr, I2C_TIMEOUT_MS);
    if (err != ESP_OK) {
        uint8_t alt = (addr == 0x48) ? 0x49 : 0x48;
        if (i2c_master_probe(s_bus, alt, I2C_TIMEOUT_MS) == ESP_OK) {
            ESP_LOGW(TAG, "board not at 0x%02X, found at 0x%02X (ADDR jumper?)", addr, alt);
            addr = alt;
        } else {
            ESP_LOGW(TAG, "no EDA board on SDA=%d SCL=%d, scanning bus:", 
                     CONFIG_BME_I2C_SDA_GPIO, CONFIG_BME_I2C_SCL_GPIO);
            scan_bus(s_bus);
            return;
        }
    }

    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = addr,
        /* 100 kHz: short Qwiic leads and the board's pull-ups are happy at
         * 400 kHz, but long header wires with only weak pull-ups are not. */
        .scl_speed_hz = 100000,
    };
    ESP_ERROR_CHECK(i2c_master_bus_add_device(s_bus, &dev_cfg, &s_dev));

    err = tla2022_write_reg(TLA2022_REG_CFG, TLA2022_CFG_CONTINUOUS);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "TLA2022 config write failed: %s", esp_err_to_name(err));
        return;
    }

    s_ready = true;
    ESP_LOGI(TAG, "EDA board ready at 0x%02X, AIN0-AIN1, +/-2.048 V, 920 SPS continuous", addr);
}

bool eda_tla2022_ready(void)
{
    return s_ready;
}

void eda_tla2022_read(int16_t *out_centi_us, bool *out_overrange)
{
    *out_overrange = false;

    if (!s_ready) {
        *out_centi_us = s_last_centi_us; /* stays 0 without the board */
        return;
    }

    uint16_t raw16;
    if (tla2022_read_reg16(TLA2022_REG_CONV, &raw16) != ESP_OK) {
        s_fail_count++;
        if (s_fail_count == 1 || (s_fail_count % FAIL_LOG_INTERVAL) == 0) {
            ESP_LOGW(TAG, "I2C read failed (%lu times), holding last value",
                     (unsigned long)s_fail_count);
        }
        *out_centi_us = s_last_centi_us;
        return;
    }
    s_fail_count = 0;

    /* 12-bit two's complement, left-aligned in a 16-bit register. */
    int16_t raw = (int16_t)raw16 >> 4;

    int32_t centi_us = ((int32_t)raw * CONVERSION_NUMER) / CONVERSION_DENOM;
    if (centi_us > 32767) {
        centi_us = 32767;
    } else if (centi_us < -32768) {
        centi_us = -32768;
    }
    s_last_centi_us = (int16_t)centi_us;
    *out_centi_us = s_last_centi_us;

    *out_overrange = (raw >= 2047 - OVERRANGE_MARGIN) || (raw <= -2048 + OVERRANGE_MARGIN);
}
