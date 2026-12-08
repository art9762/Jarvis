#pragma once

#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "wav.h"

esp_err_t jarvis_voice_turn(uint8_t *audio, size_t length, char *json, wav_pcm_t *reply);

enum { JARVIS_JSON_BYTES = 256 * 1024 };
