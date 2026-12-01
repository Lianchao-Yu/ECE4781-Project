#include "haptic_drv2605.h"

#include "board_i2c.h"
#include "esp_check.h"
#include "esp_log.h"
#include "driver/i2c_master.h"

static const char *TAG = "haptic";

/* DRV2605L register map (datasheet section 8.6). */
#define DRV_REG_STATUS    0x00
#define DRV_REG_MODE      0x01
#define DRV_REG_RTP_INPUT 0x02
#define DRV_REG_LIBRARY   0x03
#define DRV_REG_WAVE_SEQ1 0x04
#define DRV_REG_WAVE_SEQ2 0x05
#define DRV_REG_GO        0x0C
#define DRV_REG_OVERDRIVE 0x0D
#define DRV_REG_SUSTAIN_P 0x0E
#define DRV_REG_SUSTAIN_N 0x0F
#define DRV_REG_BRAKE     0x10
#define DRV_REG_FEEDBACK  0x1A
#define DRV_REG_CONTROL1  0x1B
#define DRV_REG_CONTROL2  0x1C
#define DRV_REG_CONTROL3  0x1D
#define DRV_REG_OL_PERIOD 0x20

/* MODE (0x01): bits 2:0 = 0 -> internal trigger, bit6 = 0 -> out of standby. */
#define DRV_MODE_INTERNAL 0x00

/* FEEDBACK (0x1A) bit7 selects the actuator: 0 = ERM, 1 = LRA. */
#define DRV_FEEDBACK_N_ERM_LRA (1u << 7)

/* CONTROL3 (0x1D): bit5 = ERM open loop, bit7 = LRA open loop. */
#define DRV_CONTROL3_ERM_OPEN_LOOP (1u << 5)
#define DRV_CONTROL3_LRA_OPEN_LOOP (1u << 7)

/* Library selection (0x03): 1 = TS2200 A (ERM), 6 = LRA. */
#define DRV_LIBRARY_ERM 1
#define DRV_LIBRARY_LRA 6

/* OL_LRA_PERIOD (0x20) default 0x33 corresponds to ~200 Hz, the usual LRA. */
#define DRV_OL_LRA_PERIOD_DEFAULT 0x33

#define DRV_I2C_TIMEOUT_MS 50

static i2c_master_dev_handle_t s_dev;
static bool s_ready;

static esp_err_t drv_write(uint8_t reg, uint8_t val)
{
    uint8_t buf[2] = { reg, val };
    return i2c_master_transmit(s_dev, buf, sizeof(buf), DRV_I2C_TIMEOUT_MS);
}

static esp_err_t drv_read(uint8_t reg, uint8_t *val)
{
    esp_err_t err = i2c_master_transmit(s_dev, &reg, 1, DRV_I2C_TIMEOUT_MS);
    if (err != ESP_OK) {
        return err;
    }
    return i2c_master_receive(s_dev, val, 1, DRV_I2C_TIMEOUT_MS);
}

void haptic_init(void)
{
    if (board_i2c_init() != ESP_OK) {
        ESP_LOGE(TAG, "I2C bus init failed");
        return;
    }
    i2c_master_bus_handle_t bus = board_i2c_bus();

    const uint8_t addr = (uint8_t)CONFIG_BME_HAPTIC_I2C_ADDR;
    if (i2c_master_probe(bus, addr, DRV_I2C_TIMEOUT_MS) != ESP_OK) {
        ESP_LOGW(TAG, "no DRV2605L at 0x%02X (haptics disabled)", addr);
        return;
    }

    i2c_device_config_t dev_cfg = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7,
        .device_address = addr,
        .scl_speed_hz = 100000,
    };
    ESP_ERROR_CHECK(i2c_master_bus_add_device(bus, &dev_cfg, &s_dev));

    /* Status register bits 7:5 carry the part number: 7 = DRV2605L. */
    uint8_t status = 0;
    if (drv_read(DRV_REG_STATUS, &status) == ESP_OK) {
        uint8_t id = status >> 5;
        ESP_LOGI(TAG, "status 0x%02X, device id %u (7 = DRV2605L)", status, id);
        if (id != 7) {
            ESP_LOGW(TAG, "id %u: 3/4 = DRV2605/2604, 6 = DRV2604L, 7 = DRV2605L",
                     id);
        }
    }

    /* Leave standby, internal-trigger mode, silent RTP input. */
    ESP_ERROR_CHECK(drv_write(DRV_REG_MODE, DRV_MODE_INTERNAL));
    ESP_ERROR_CHECK(drv_write(DRV_REG_RTP_INPUT, 0x00));

    /* Clear the whole waveform sequence; slot 1 is filled with the default
     * effect in a moment. */
    for (uint8_t reg = DRV_REG_WAVE_SEQ1; reg <= DRV_REG_WAVE_SEQ1 + 7; reg++) {
        ESP_ERROR_CHECK(drv_write(reg, 0x00));
    }

    /* No automatic overdrive/sustain/brake offsets. */
    ESP_ERROR_CHECK(drv_write(DRV_REG_OVERDRIVE, 0x00));
    ESP_ERROR_CHECK(drv_write(DRV_REG_SUSTAIN_P, 0x00));
    ESP_ERROR_CHECK(drv_write(DRV_REG_SUSTAIN_N, 0x00));
    ESP_ERROR_CHECK(drv_write(DRV_REG_BRAKE, 0x00));

    /* Actuator setup. */
    uint8_t feedback = 0;
    uint8_t control3 = 0;
    ESP_ERROR_CHECK(drv_read(DRV_REG_FEEDBACK, &feedback));
    ESP_ERROR_CHECK(drv_read(DRV_REG_CONTROL3, &control3));
#if CONFIG_BME_HAPTIC_ACTUATOR_LRA
    feedback |= DRV_FEEDBACK_N_ERM_LRA;
    control3 &= ~DRV_CONTROL3_ERM_OPEN_LOOP;
    control3 |= DRV_CONTROL3_LRA_OPEN_LOOP;
    ESP_ERROR_CHECK(drv_write(DRV_REG_FEEDBACK, feedback));
    ESP_ERROR_CHECK(drv_write(DRV_REG_CONTROL3, control3));
    ESP_ERROR_CHECK(drv_write(DRV_REG_OL_PERIOD, DRV_OL_LRA_PERIOD_DEFAULT));
    ESP_ERROR_CHECK(drv_write(DRV_REG_LIBRARY, DRV_LIBRARY_LRA));
#else
    feedback &= ~DRV_FEEDBACK_N_ERM_LRA;
    control3 |= DRV_CONTROL3_ERM_OPEN_LOOP;
    control3 &= ~DRV_CONTROL3_LRA_OPEN_LOOP;
    ESP_ERROR_CHECK(drv_write(DRV_REG_FEEDBACK, feedback));
    ESP_ERROR_CHECK(drv_write(DRV_REG_CONTROL3, control3));
    ESP_ERROR_CHECK(drv_write(DRV_REG_LIBRARY, DRV_LIBRARY_ERM));
#endif

    /* Preload the effect so a trigger is a single GO write. */
    ESP_ERROR_CHECK(drv_write(DRV_REG_WAVE_SEQ1, (uint8_t)CONFIG_BME_HAPTIC_EFFECT));

    s_ready = true;
    ESP_LOGI(TAG, "DRV2605L ready at 0x%02X (%s, effect %d)",
             addr,
#if CONFIG_BME_HAPTIC_ACTUATOR_LRA
             "LRA",
#else
             "ERM",
#endif
             CONFIG_BME_HAPTIC_EFFECT);
}

bool haptic_ready(void)
{
    return s_ready;
}

void haptic_play(uint8_t effect)
{
    if (!s_ready) {
        return;
    }
    ESP_LOGI(TAG, "play effect %u", effect);
    drv_write(DRV_REG_WAVE_SEQ1, effect);
    drv_write(DRV_REG_GO, 0x01);
}

void haptic_stop(void)
{
    if (!s_ready) {
        return;
    }
    drv_write(DRV_REG_GO, 0x00);
}
