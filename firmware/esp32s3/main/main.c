#include "audio.h"
#include "jarvis_api.h"
#include "network.h"

#include "esp_heap_caps.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "jarvis";

static void signal_error(void)
{
    for (unsigned pulse = 0; pulse < 3; ++pulse) {
        audio_status_led(true);
        vTaskDelay(pdMS_TO_TICKS(100));
        audio_status_led(false);
        vTaskDelay(pdMS_TO_TICKS(150));
    }
}

static void wait_for_press(void)
{
    do {
        while (!audio_button_pressed()) {
            vTaskDelay(pdMS_TO_TICKS(20));
        }
        vTaskDelay(pdMS_TO_TICKS(30));
    } while (!audio_button_pressed());
}

static void wait_for_release(void)
{
    while (audio_button_pressed()) {
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}

void app_main(void)
{
    esp_err_t error = audio_init();
    if (error != ESP_OK) {
        ESP_LOGE(TAG, "Audio or GPIO setup failed: %s", esp_err_to_name(error));
        return;
    }
    error = network_init();
    if (error != ESP_OK) {
        ESP_LOGE(TAG, "Configure private Wi-Fi, HTTPS origin, device token and CA: %s",
                 esp_err_to_name(error));
        signal_error();
        return;
    }
    const uint32_t capabilities = MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT;
    uint8_t *audio = heap_caps_malloc(WAV_MAX_OUTPUT_BYTES, capabilities);
    char *json = heap_caps_malloc(JARVIS_JSON_BYTES + 1, capabilities);
    if (audio == NULL || json == NULL) {
        heap_caps_free(audio);
        heap_caps_free(json);
        ESP_LOGE(TAG, "Not enough PSRAM for the configured recording and reply limits");
        signal_error();
        return;
    }

    ESP_LOGI(TAG, "Hold the button to speak, then release to send");
    while (true) {
        wait_for_press();
        size_t recorded = 0;
        error = audio_record(audio, &recorded);
        if (error == ESP_OK) {
            wait_for_release();
            error = network_wait_ready();
        }
        if (error == ESP_OK) {
            wav_pcm_t reply;
            error = jarvis_voice_turn(audio, recorded, json, &reply);
            if (error == ESP_OK) {
                error = audio_play(&reply);
            }
        }
        if (error != ESP_OK) {
            ESP_LOGW(TAG, "Voice request ended with %s", esp_err_to_name(error));
            signal_error();
        }
        wait_for_release();
    }
}
