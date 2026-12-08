#include "audio.h"

#include "driver/gpio.h"
#include "driver/i2s_std.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sdkconfig.h"

enum {
    FRAME_SAMPLES = 160,
    DMA_DESCRIPTORS = 4,
    MIN_RECORD_SAMPLES = WAV_RATE / 10,
};

_Static_assert(WAV_MAX_INPUT_SAMPLES % FRAME_SAMPLES == 0, "Capture must end on a DMA frame");

static i2s_chan_handle_t microphone;
static i2s_chan_handle_t speaker;

static esp_err_t init_button_and_led(void)
{
    if (!GPIO_IS_VALID_GPIO(CONFIG_JARVIS_BUTTON_PIN)) {
        return ESP_ERR_INVALID_ARG;
    }
#if CONFIG_JARVIS_LED_PIN >= 0
    if (!GPIO_IS_VALID_OUTPUT_GPIO(CONFIG_JARVIS_LED_PIN)) {
        return ESP_ERR_INVALID_ARG;
    }
#endif
    gpio_config_t button = {
        .pin_bit_mask = UINT64_C(1) << CONFIG_JARVIS_BUTTON_PIN,
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ENABLE,
    };
    esp_err_t error = gpio_config(&button);
    if (error != ESP_OK) {
        return error;
    }
#if CONFIG_JARVIS_LED_PIN >= 0
    gpio_config_t led = {
        .pin_bit_mask = UINT64_C(1) << CONFIG_JARVIS_LED_PIN,
        .mode = GPIO_MODE_OUTPUT,
    };
    error = gpio_config(&led);
    if (error == ESP_OK) {
        audio_status_led(false);
    }
#endif
    return error;
}

esp_err_t audio_init(void)
{
    esp_err_t error = init_button_and_led();
    if (error != ESP_OK) {
        return error;
    }

    i2s_chan_config_t mic_channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    mic_channel.dma_desc_num = DMA_DESCRIPTORS;
    mic_channel.dma_frame_num = FRAME_SAMPLES;
    error = i2s_new_channel(&mic_channel, NULL, &microphone);
    if (error != ESP_OK) {
        return error;
    }
    const i2s_std_config_t mic = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(WAV_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = CONFIG_JARVIS_MIC_BCLK_PIN,
            .ws = CONFIG_JARVIS_MIC_WS_PIN,
            .dout = I2S_GPIO_UNUSED,
            .din = CONFIG_JARVIS_MIC_DATA_PIN,
        },
    };
    error = i2s_channel_init_std_mode(microphone, &mic);
    if (error != ESP_OK) {
        return error;
    }

    i2s_chan_config_t amp_channel = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    amp_channel.dma_desc_num = DMA_DESCRIPTORS;
    amp_channel.dma_frame_num = FRAME_SAMPLES;
    amp_channel.auto_clear = true;
    error = i2s_new_channel(&amp_channel, &speaker, NULL);
    if (error != ESP_OK) {
        return error;
    }
    const i2s_std_config_t amp = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(WAV_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = CONFIG_JARVIS_SPK_BCLK_PIN,
            .ws = CONFIG_JARVIS_SPK_WS_PIN,
            .dout = CONFIG_JARVIS_SPK_DATA_PIN,
            .din = I2S_GPIO_UNUSED,
        },
    };
    return i2s_channel_init_std_mode(speaker, &amp);
}

bool audio_button_pressed(void)
{
    return gpio_get_level(CONFIG_JARVIS_BUTTON_PIN) == 0;
}

void audio_status_led(bool on)
{
#if CONFIG_JARVIS_LED_PIN >= 0
    gpio_set_level(CONFIG_JARVIS_LED_PIN, on);
#else
    (void)on;
#endif
}

esp_err_t audio_record(uint8_t *wav, size_t *length)
{
    esp_err_t error = i2s_channel_enable(microphone);
    if (error != ESP_OK) {
        return error;
    }
    uint32_t input[2 * FRAME_SAMPLES];
    size_t samples = 0;
    unsigned consecutive_release_frames = 0;

    audio_status_led(true);
    while (samples < WAV_MAX_INPUT_SAMPLES && consecutive_release_frames < 3) {
        size_t read = 0;
        error = i2s_channel_read(microphone, input, sizeof(input), &read, 100);
        if (error != ESP_OK || read != sizeof(input)) {
            if (error == ESP_OK) {
                error = ESP_FAIL;
            }
            break;
        }
        for (size_t index = 0; index < FRAME_SAMPLES; ++index) {
            const uint32_t left = input[index * 2];
            wav[WAV_HEADER_BYTES + 2 * samples] = (uint8_t)(left >> 16);
            wav[WAV_HEADER_BYTES + 2 * samples + 1] = (uint8_t)(left >> 24);
            ++samples;
        }
        consecutive_release_frames = audio_button_pressed() ? 0 : consecutive_release_frames + 1;
    }
    const esp_err_t disabled = i2s_channel_disable(microphone);
    audio_status_led(false);
    if (error != ESP_OK) {
        return error;
    }
    if (disabled != ESP_OK) {
        return disabled;
    }
    if (samples < MIN_RECORD_SAMPLES || !wav_encode_header(wav, samples)) {
        return ESP_ERR_INVALID_SIZE;
    }
    *length = WAV_HEADER_BYTES + samples * WAV_SAMPLE_BYTES;
    return ESP_OK;
}

esp_err_t audio_play(const wav_pcm_t *pcm)
{
    esp_err_t error = i2s_channel_enable(speaker);
    if (error != ESP_OK) {
        return error;
    }
    uint16_t output[2 * FRAME_SAMPLES];
    audio_status_led(true);
    for (size_t offset = 0; offset < pcm->size;) {
        size_t frame = pcm->size - offset;
        if (frame > FRAME_SAMPLES * WAV_SAMPLE_BYTES) {
            frame = FRAME_SAMPLES * WAV_SAMPLE_BYTES;
        }
        for (size_t sample = 0; sample < frame / WAV_SAMPLE_BYTES; ++sample) {
            const uint8_t *data = pcm->data + offset + sample * WAV_SAMPLE_BYTES;
            const uint16_t bits = (uint16_t)(data[0] | ((uint16_t)data[1] << 8));
            output[2 * sample] = bits;
            output[2 * sample + 1] = bits;
        }
        size_t written = 0;
        error = i2s_channel_write(speaker, output, frame * 2, &written, 100);
        if (error != ESP_OK || written != frame * 2) {
            if (error == ESP_OK) {
                error = ESP_FAIL;
            }
            break;
        }
        offset += frame;
    }
    // The last write fills DMA before the final samples reach the speaker.
    if (error == ESP_OK) {
        vTaskDelay(pdMS_TO_TICKS(60));
    }
    const esp_err_t disabled = i2s_channel_disable(speaker);
    audio_status_led(false);
    return error == ESP_OK ? disabled : error;
}
