#include "network.h"

#include <limits.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>

#include "esp_event.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/FreeRTOS.h"
#include "freertos/event_groups.h"
#include "nvs_flash.h"
#include "sdkconfig.h"

enum {
    CONNECTED_BIT = BIT0,
    HTTP_TIMEOUT_MS = 5000,
    TRANSFER_TIMEOUT_MS = 30000,
    TRANSFER_CHUNK = 4096,
};

#ifdef JARVIS_LOCAL_CA
extern const char local_ca[] asm("_binary_jarvis_ca_pem_start");
#endif

static EventGroupHandle_t wifi_events;
static bool sntp_started;
static bool clock_ready;
static char authorization[256];

static const char *ca_certificate(void)
{
#ifdef JARVIS_LOCAL_CA
    return local_ca;
#else
    return NULL;
#endif
}

static bool valid_local_settings(void)
{
    const char *origin = CONFIG_JARVIS_API_ORIGIN;
    const char *token = CONFIG_JARVIS_API_TOKEN;
    const char *ssid = CONFIG_JARVIS_WIFI_SSID;
    const char *password = CONFIG_JARVIS_WIFI_PASSWORD;
    if (ca_certificate() == NULL || strncmp(origin, "https://", 8) != 0 || origin[8] == '\0' ||
        strpbrk(origin + 8, "/@?#\\ \r\n\t") != NULL || strlen(origin) > 180 ||
        !*token || strlen(token) >= sizeof(authorization) - sizeof("Bearer ") ||
        !*ssid || strlen(ssid) > 32 || strlen(password) < 8 || strlen(password) > 63) {
        return false;
    }
    for (const unsigned char *byte = (const unsigned char *)token; *byte; ++byte) {
        if (*byte < 33 || *byte > 126) {
            return false;
        }
    }
    return true;
}

static void wireless_event(void *context, esp_event_base_t base, int32_t id, void *data)
{
    (void)context;
    (void)data;
    if (base == WIFI_EVENT && (id == WIFI_EVENT_STA_START || id == WIFI_EVENT_STA_DISCONNECTED)) {
        xEventGroupClearBits(wifi_events, CONNECTED_BIT);
        (void)esp_wifi_connect();
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        xEventGroupSetBits(wifi_events, CONNECTED_BIT);
    }
}

esp_err_t network_init(void)
{
    if (!valid_local_settings()) {
        return ESP_ERR_INVALID_STATE;
    }
    snprintf(authorization, sizeof(authorization), "Bearer %s", CONFIG_JARVIS_API_TOKEN);
    esp_err_t error = nvs_flash_init();
    if (error != ESP_OK) {
        return error;
    }
    error = esp_netif_init();
    if (error != ESP_OK) {
        return error;
    }
    error = esp_event_loop_create_default();
    if (error != ESP_OK) {
        return error;
    }
    wifi_events = xEventGroupCreate();
    if (wifi_events == NULL || esp_netif_create_default_wifi_sta() == NULL) {
        return ESP_ERR_NO_MEM;
    }
    wifi_init_config_t initial = WIFI_INIT_CONFIG_DEFAULT();
    error = esp_wifi_init(&initial);
    if (error != ESP_OK) {
        return error;
    }
    error = esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wireless_event, NULL);
    if (error != ESP_OK) {
        return error;
    }
    error = esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wireless_event, NULL);
    if (error != ESP_OK) {
        return error;
    }

    wifi_config_t cfg = {
        .sta = {
            .threshold.authmode = WIFI_AUTH_WPA2_PSK,
            .threshold.rssi = -127,
        },
    };
    memcpy(cfg.sta.ssid, CONFIG_JARVIS_WIFI_SSID, strlen(CONFIG_JARVIS_WIFI_SSID));
    memcpy(cfg.sta.password, CONFIG_JARVIS_WIFI_PASSWORD, strlen(CONFIG_JARVIS_WIFI_PASSWORD));

    // The board uses the private build config; the Wi-Fi driver need not write a second copy.
    error = esp_wifi_set_storage(WIFI_STORAGE_RAM);
    if (error == ESP_OK) {
        error = esp_wifi_set_mode(WIFI_MODE_STA);
    }
    if (error == ESP_OK) {
        error = esp_wifi_set_config(WIFI_IF_STA, &cfg);
    }
    return error == ESP_OK ? esp_wifi_start() : error;
}

esp_err_t network_wait_ready(void)
{
    const EventBits_t bits = xEventGroupWaitBits(wifi_events, CONNECTED_BIT, pdFALSE, pdFALSE,
                                               pdMS_TO_TICKS(15000));
    if ((bits & CONNECTED_BIT) == 0) {
        return ESP_ERR_TIMEOUT;
    }
    if (clock_ready) {
        return ESP_OK;
    }
    if (!sntp_started) {
        esp_sntp_config_t sntp = ESP_NETIF_SNTP_DEFAULT_CONFIG(CONFIG_JARVIS_SNTP_SERVER);
        const esp_err_t error = esp_netif_sntp_init(&sntp);
        if (error != ESP_OK) {
            return error;
        }
        sntp_started = true;
    }
    const esp_err_t error = esp_netif_sntp_sync_wait(pdMS_TO_TICKS(15000));
    clock_ready = error == ESP_OK;
    return error;
}

static esp_err_t http_event(esp_http_client_event_t *event)
{
    jarvis_response_t *response = event->user_data;
    if (event->event_id == HTTP_EVENT_ON_HEADER && event->header_key && event->header_value &&
        strcasecmp(event->header_key, "Content-Type") == 0) {
        static const char mime[] = "audio/wav";
        const char *value = event->header_value;
        const size_t mime_length = sizeof(mime) - 1;
        response->wav = strncasecmp(value, mime, mime_length) == 0 &&
                        (value[mime_length] == '\0' || value[mime_length] == ';');
    }
    return ESP_OK;
}

static esp_err_t transfer(esp_http_client_handle_t client, const jarvis_request_t *request,
                          uint8_t *body, size_t capacity, jarvis_response_t *response)
{
    const int64_t deadline = esp_timer_get_time() + INT64_C(1000) * TRANSFER_TIMEOUT_MS;
    esp_err_t error = esp_http_client_open(client, (int)request->size);
    if (error != ESP_OK) {
        return error;
    }
    for (size_t offset = 0; offset < request->size;) {
        if (esp_timer_get_time() >= deadline) {
            return ESP_ERR_TIMEOUT;
        }
        const size_t remaining = request->size - offset;
        const int step = (int)(remaining > TRANSFER_CHUNK ? TRANSFER_CHUNK : remaining);
        const int written = esp_http_client_write(client, (const char *)request->body + offset, step);
        if (written <= 0) {
            return ESP_FAIL;
        }
        offset += (size_t)written;
    }

    const int64_t length = esp_http_client_fetch_headers(client);
    const int status = esp_http_client_get_status_code(client);
    if (length < 0 || status <= 0) {
        return ESP_FAIL;
    }
    response->status = status;
    if (status < 200 || status >= 300) {
        return ESP_OK;
    }
    if ((uint64_t)length > capacity) {
        return ESP_ERR_INVALID_SIZE;
    }

    // fetch_headers may already have parsed the whole body into its internal cache.
    while (esp_timer_get_time() < deadline) {
        const size_t remaining = capacity - response->size;
        char excess;
        char *destination = remaining > 0 ? (char *)body + response->size : &excess;
        const size_t available = remaining > TRANSFER_CHUNK ? TRANSFER_CHUNK : remaining;
        const int received = esp_http_client_read(client, destination, available ? (int)available : 1);
        if (received < 0) {
            return ESP_FAIL;
        }
        if ((size_t)received > remaining) {
            return ESP_ERR_INVALID_SIZE;
        }
        response->size += (size_t)received;
        if (received == 0 || (length > 0 && (uint64_t)length == response->size)) {
            return esp_http_client_is_complete_data_received(client) &&
                   (length == 0 || (uint64_t)length == response->size) ? ESP_OK : ESP_FAIL;
        }
    }
    return ESP_ERR_TIMEOUT;
}

esp_err_t network_request(const jarvis_request_t *request, uint8_t *body, size_t capacity,
                          jarvis_response_t *response)
{
    *response = (jarvis_response_t){0};
    if (!clock_ready || (xEventGroupGetBits(wifi_events) & CONNECTED_BIT) == 0 ||
        request->size > INT_MAX) {
        return ESP_ERR_INVALID_STATE;
    }
    char url[288];
    const int length = snprintf(url, sizeof(url), "%s%s", CONFIG_JARVIS_API_ORIGIN, request->path);
    if (length < 0 || (size_t)length >= sizeof(url)) {
        return ESP_ERR_INVALID_SIZE;
    }
    const esp_http_client_config_t config = {
        .url = url,
        .method = request->method,
        .cert_pem = ca_certificate(),
        .disable_auto_redirect = true,
        .timeout_ms = HTTP_TIMEOUT_MS,
        .buffer_size = TRANSFER_CHUNK,
        .buffer_size_tx = TRANSFER_CHUNK,
        .event_handler = http_event,
        .user_data = response,
    };
    esp_http_client_handle_t client = esp_http_client_init(&config);
    if (client == NULL) {
        return ESP_ERR_NO_MEM;
    }
    esp_err_t error = esp_http_client_set_header(client, "Authorization", authorization);
    if (error == ESP_OK && request->content_type) {
        error = esp_http_client_set_header(client, "Content-Type", request->content_type);
    }
    if (error == ESP_OK && request->idempotency_key) {
        error = esp_http_client_set_header(client, "Idempotency-Key", request->idempotency_key);
    }
    if (error == ESP_OK) {
        error = transfer(client, request, body, capacity, response);
    }
    esp_http_client_cleanup(client);
    return error;
}
