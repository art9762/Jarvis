#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "esp_http_client.h"

typedef struct {
    int status;
    size_t size;
    bool wav;
} jarvis_response_t;

typedef struct {
    esp_http_client_method_t method;
    const char *path;
    const char *content_type;
    const char *idempotency_key;
    const uint8_t *body;
    size_t size;
} jarvis_request_t;

esp_err_t network_init(void);
esp_err_t network_wait_ready(void);
esp_err_t network_request(const jarvis_request_t *request, uint8_t *body, size_t capacity,
                          jarvis_response_t *response);
