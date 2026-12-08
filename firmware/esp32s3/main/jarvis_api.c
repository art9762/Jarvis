#include "jarvis_api.h"

#include <stdio.h>
#include <string.h>

#include "cJSON.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "network.h"
#include "sdkconfig.h"

enum {
    ID_LENGTH = 36,
    ID_BUFFER = ID_LENGTH + 1,
    POLL_TIMEOUT_MS = 120000,
    POLL_INTERVAL_MS = 750,
};

static const char *TAG = "jarvis_api";
static char session_id[ID_BUFFER];

static bool valid_id(const char *value)
{
    if (value == NULL || strlen(value) != ID_LENGTH) {
        return false;
    }
    for (size_t index = 0; index < ID_LENGTH; ++index) {
        const char byte = value[index];
        if (index == 8 || index == 13 || index == 18 || index == 23) {
            if (byte != '-') {
                return false;
            }
        } else if (!((byte >= '0' && byte <= '9') || (byte >= 'a' && byte <= 'f'))) {
            return false;
        }
    }
    return true;
}

static esp_err_t read_id(const char *json, size_t size, char *output)
{
    cJSON *root = cJSON_ParseWithLengthOpts(json, size + 1, NULL, true);
    const cJSON *id = cJSON_GetObjectItemCaseSensitive(root, "id");
    const char *value = cJSON_GetStringValue(id);
    const bool valid = valid_id(value);
    if (valid) {
        memcpy(output, value, ID_BUFFER);
    }
    cJSON_Delete(root);
    return valid ? ESP_OK : ESP_ERR_INVALID_RESPONSE;
}

static esp_err_t json_request(const jarvis_request_t *request, int expected, char *body,
                             jarvis_response_t *response)
{
    const esp_err_t error = network_request(request, (uint8_t *)body, JARVIS_JSON_BYTES, response);
    if (error != ESP_OK) {
        return error;
    }
    if (response->status != expected) {
        ESP_LOGW(TAG, "Coordinator returned HTTP %d", response->status);
        return ESP_ERR_INVALID_RESPONSE;
    }
    body[response->size] = '\0';
    return ESP_OK;
}

static esp_err_t ensure_session(char *json)
{
    if (session_id[0]) {
        return ESP_OK;
    }
    cJSON *request_json = cJSON_CreateObject();
    if (request_json == NULL) {
        return ESP_ERR_NO_MEM;
    }
    if (CONFIG_JARVIS_PROJECT[0] &&
        !cJSON_AddStringToObject(request_json, "project_id", CONFIG_JARVIS_PROJECT)) {
        cJSON_Delete(request_json);
        return ESP_ERR_NO_MEM;
    }
    char *body = cJSON_PrintUnformatted(request_json);
    cJSON_Delete(request_json);
    if (body == NULL) {
        return ESP_ERR_NO_MEM;
    }
    const jarvis_request_t request = {
        .method = HTTP_METHOD_POST,
        .path = "/api/v1/sessions",
        .content_type = "application/json",
        .body = (const uint8_t *)body,
        .size = strlen(body),
    };
    jarvis_response_t response;
    const esp_err_t error = json_request(&request, 201, json, &response);
    cJSON_free(body);
    return error == ESP_OK ? read_id(json, response.size, session_id) : error;
}

static void random_key(char output[33])
{
    static const char hexadecimal[] = "0123456789abcdef";
    uint8_t random[16];
    esp_fill_random(random, sizeof(random));
    for (size_t index = 0; index < sizeof(random); ++index) {
        output[2 * index] = hexadecimal[random[index] >> 4];
        output[2 * index + 1] = hexadecimal[random[index] & 0x0f];
    }
    output[32] = '\0';
}

static esp_err_t submit_wav(const uint8_t *wav, size_t length, char *json, char *turn_id)
{
    char path[80];
    char key[33];
    random_key(key);
    snprintf(path, sizeof(path), "/api/v1/sessions/%s/turns", session_id);
    const jarvis_request_t request = {
        .method = HTTP_METHOD_POST,
        .path = path,
        .content_type = "audio/wav",
        .idempotency_key = key,
        .body = wav,
        .size = length,
    };
    jarvis_response_t response;
    esp_err_t error = json_request(&request, 202, json, &response);
    if (error != ESP_OK && (response.status == 0 || response.status == 202)) {
        // A lost reply can hide a successful submission. Replay the exact key and bytes.
        error = json_request(&request, 202, json, &response);
    }
    if (response.status == 404) {
        session_id[0] = '\0';
    }
    return error == ESP_OK ? read_id(json, response.size, turn_id) : error;
}

static esp_err_t reply_state(const char *json, size_t size, const char *turn_id, bool *complete)
{
    cJSON *root = cJSON_ParseWithLengthOpts(json, size + 1, NULL, true);
    const char *id = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(root, "id"));
    const char *status = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(root, "status"));
    esp_err_t error = ESP_ERR_INVALID_RESPONSE;
    *complete = false;
    if (id != NULL && strcmp(id, turn_id) == 0 && status != NULL) {
        if (strcmp(status, "completed") == 0) {
            *complete = true;
            const cJSON *audio = cJSON_GetObjectItemCaseSensitive(root, "audio_available");
            error = cJSON_IsTrue(audio) ? ESP_OK : ESP_ERR_NOT_FOUND;
        } else if (strcmp(status, "queued") == 0 || strcmp(status, "processing") == 0) {
            error = ESP_OK;
        }
    }
    cJSON_Delete(root);
    return error;
}

static esp_err_t wait_for_reply(const char *turn_id, char *json)
{
    char path[64];
    snprintf(path, sizeof(path), "/api/v1/turns/%s", turn_id);
    const jarvis_request_t request = {.method = HTTP_METHOD_GET, .path = path};
    const int64_t deadline = esp_timer_get_time() + INT64_C(1000) * POLL_TIMEOUT_MS;
    do {
        jarvis_response_t response;
        esp_err_t error = json_request(&request, 200, json, &response);
        if (error != ESP_OK && response.status != 0 && response.status != 200) {
            return error;
        }
        if (error == ESP_OK) {
            bool complete;
            error = reply_state(json, response.size, turn_id, &complete);
            if (error != ESP_OK || complete) {
                return error;
            }
        }
        vTaskDelay(pdMS_TO_TICKS(POLL_INTERVAL_MS));
    } while (esp_timer_get_time() < deadline);
    return ESP_ERR_TIMEOUT;
}

static esp_err_t download_wav(const char *turn_id, uint8_t *body, wav_pcm_t *reply)
{
    char path[70];
    snprintf(path, sizeof(path), "/api/v1/turns/%s/audio", turn_id);
    const jarvis_request_t request = {.method = HTTP_METHOD_GET, .path = path};
    jarvis_response_t response;
    const esp_err_t error = network_request(&request, body, WAV_MAX_OUTPUT_BYTES, &response);
    if (error != ESP_OK) {
        return error;
    }
    if (response.status != 200 || !response.wav || !wav_decode(body, response.size, reply)) {
        return ESP_ERR_INVALID_RESPONSE;
    }
    return ESP_OK;
}

esp_err_t jarvis_voice_turn(uint8_t *audio, size_t length, char *json, wav_pcm_t *reply)
{
    esp_err_t error = ensure_session(json);
    if (error != ESP_OK) {
        return error;
    }
    char turn_id[ID_BUFFER];
    error = submit_wav(audio, length, json, turn_id);
    if (error != ESP_OK) {
        return error;
    }
    ESP_LOGI(TAG, "Turn accepted; waiting for reply");
    error = wait_for_reply(turn_id, json);
    return error == ESP_OK ? download_wav(turn_id, audio, reply) : error;
}
