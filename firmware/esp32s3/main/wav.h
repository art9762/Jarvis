#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

enum {
    WAV_RATE = 16000,
    WAV_SAMPLE_BYTES = 2,
    WAV_HEADER_BYTES = 44,
    WAV_MAX_INPUT_SECONDS = 30,
    WAV_MAX_OUTPUT_SECONDS = 120,
    WAV_MAX_INPUT_SAMPLES = WAV_RATE * WAV_MAX_INPUT_SECONDS,
    WAV_MAX_INPUT_BYTES = WAV_HEADER_BYTES + WAV_MAX_INPUT_SAMPLES * WAV_SAMPLE_BYTES,
    WAV_MAX_OUTPUT_BYTES = WAV_MAX_OUTPUT_SECONDS * WAV_RATE * WAV_SAMPLE_BYTES + 4096,
};

typedef struct {
    const uint8_t *data;
    size_t size;
} wav_pcm_t;

bool wav_encode_header(uint8_t *header, size_t samples);
bool wav_decode(const uint8_t *wav, size_t length, wav_pcm_t *pcm);
