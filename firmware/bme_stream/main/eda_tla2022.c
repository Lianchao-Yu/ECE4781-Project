/*
 * TI TLA2022 driver for the ProtoCentral tinyGSR skin-conductance board.
 *
 * The TLA2022 is a stripped-down ADS1015: differential AIN0-AIN1 only,
 * data rates 128/250/490/920 SPS, 16-bit register map (0x00 conversion,
 * 0x01 config). Like the vendor tinyGSR library we run it continuously at
 * 128 SPS (EDA is DC..~5 Hz) and fetch the latest conversion every 10 ms
 * from the 1 kHz sampler. Duty-cycled single-shot mode (datasheet 9.1.5)
 * would save a little ADC power, but the ESP32/BLE load dominates here.
 */
#include "eda_tla2022.h"

#include "board_i2c.h"
#include "esp_check.h"
#include "esp_log.h"
#include "driver/i2c_master.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "eda_tla2022";

#define TLA2022_REG_CONV 0x00
#define TLA2022_REG_CFG  0x01

/* Config: OS=1, MUX=000 (AIN0-AIN1 differential), PGA=010 (+/-2.048 V),
 * MODE=0 (continuous), DR=000 (128 SPS: EDA is DC..~5 Hz), reserved=0x03.
 * This is the vendor tinyGSR library's TINYGSR_ADC_CONFIG_V3 (0x8403). */
#define TLA2022_CFG_CONTINUOUS 0x8403

/* tinyGSR v2/v3 front end: Vexc = 0.5007 V, Rf = 39.2 kOhm, so
 *   G[uS] = Vdiff / (Vexc * Rf) * 1e6.
 * At 1 LSB = 1 mV one count is 0.05095 uS = 5.095 centi-uS; the +/-2.048 V
 * range therefore spans roughly 0..104 uS. */
#define CENTI_US_NUMER 5095
#define CENTI_US_DENOM 1000

/* The vendor library flags over-range at 1980 counts (of the 2047 rail). */
#define OVERRANGE_COUNTS 1980

#define I2C_TIMEOUT_MS 50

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

void eda_tla2022_init(void)
{
    if (board_i2c_init() != ESP_OK) {
        ESP_LOGE(TAG, "I2C bus init failed");
        return;
    }
    i2c_master_bus_handle_t bus = board_i2c_bus();

    /* Probe before adding the device: the tinyGSR v2/v3 straps ADDR to GND
     * (0x48) and v1 to VDD (0x49); the TLA2022 also allows ADDR = SCL
     * (0x4B). Try every option instead of silently going dark.
     * If none answers, scan the bus once and log what is actually there. */
    uint8_t addr = (uint8_t)CONFIG_BME_I2C_EDA_ADDR;
    esp_err_t err = i2c_master_probe(bus, addr, I2C_TIMEOUT_MS);
    if (err != ESP_OK) {
        static const uint8_t candidates[] = { 0x48, 0x49, 0x4B };
        uint8_t found = 0;
        for (size_t i = 0; i < sizeof(candidates); i++) {
            if (candidates[i] == addr) {
                continue;
            }
            if (i2c_master_probe(bus, candidates[i], I2C_TIMEOUT_MS) == ESP_OK) {
                found = candidates[i];
                break;
            }
        }
        if (found) {
            ESP_LOGW(TAG, "board not at 0x%02X, found at 0x%02X (ADDR strap?)",
                     addr, found);
            addr = found;
        } else {
            ESP_LOGW(TAG, "no EDA board on SDA=%d SCL=%d, scanning bus:",
                     CONFIG_BME_I2C_SDA_GPIO, CONFIG_BME_I2C_SCL_GPIO);
            board_i2c_scan();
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
    ESP_ERROR_CHECK(i2c_master_bus_add_device(bus, &dev_cfg, &s_dev));

    err = tla2022_write_reg(TLA2022_REG_CFG, TLA2022_CFG_CONTINUOUS);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "TLA2022 config write failed: %s", esp_err_to_name(err));
        return;
    }

    s_ready = true;
    ESP_LOGI(TAG, "EDA board ready at 0x%02X, AIN0-AIN1, +/-2.048 V, 128 SPS continuous", addr);

    /* Startup self-check: reading the config register back proves the bus and
     * the register protocol work. With open electrodes the conversion is 0
     * (no current through the TIA), so the raw samples only tell us whether
     * the ADC is converting at all; shorting the Rcal jumper must show ~10 uS. */
    uint16_t cfg = 0;
    if (tla2022_read_reg16(TLA2022_REG_CFG, &cfg) == ESP_OK) {
        /* In continuous mode the OS bit always reads back 0, so mask it. */
        ESP_LOGI(TAG, "config readback 0x%04X (expected 0x%04X in continuous mode)",
                 cfg, TLA2022_CFG_CONTINUOUS & 0x7FFF);
    }
    for (int i = 0; i < 3; i++) {
        uint16_t conv;
        if (tla2022_read_reg16(TLA2022_REG_CONV, &conv) == ESP_OK) {
            ESP_LOGI(TAG, "test sample %d: raw=%d", i, (int)((int16_t)conv >> 4));
        }
        vTaskDelay(pdMS_TO_TICKS(10));
    }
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

    int32_t centi_us = ((int32_t)raw * CENTI_US_NUMER) / CENTI_US_DENOM;
    if (centi_us < 0) {
        /* Negative conductance is offset/noise around zero (the vendor
         * library clamps the same way); an open electrode pair reads 0. */
        centi_us = 0;
    } else if (centi_us > 32767) {
        centi_us = 32767;
    }
    s_last_centi_us = (int16_t)centi_us;
    *out_centi_us = s_last_centi_us;

    *out_overrange = (raw >= OVERRANGE_COUNTS) || (raw <= -OVERRANGE_COUNTS);
}
