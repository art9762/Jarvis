#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"
#include "wav.h"

esp_err_t audio_init(void);
bool audio_button_pressed(void);
void audio_status_led(bool on);
esp_err_t audio_record(uint8_t *wav, size_t *length);
esp_err_t audio_play(const wav_pcm_t *pcm);
