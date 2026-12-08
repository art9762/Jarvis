#include "wav.h"

#include <string.h>

static uint16_t read_le16(const uint8_t *data)
{
    return (uint16_t)(data[0] | ((uint16_t)data[1] << 8));
}

static uint32_t read_le32(const uint8_t *data)
{
    return (uint32_t)data[0] | ((uint32_t)data[1] << 8) | ((uint32_t)data[2] << 16) |
           ((uint32_t)data[3] << 24);
}

static void write_le16(uint8_t *data, uint16_t value)
{
    data[0] = (uint8_t)value;
    data[1] = (uint8_t)(value >> 8);
}

static void write_le32(uint8_t *data, uint32_t value)
{
    write_le16(data, (uint16_t)value);
    write_le16(data + 2, (uint16_t)(value >> 16));
}

bool wav_encode_header(uint8_t *header, size_t samples)
{
    if (header == NULL || samples == 0 || samples > WAV_MAX_INPUT_SAMPLES) {
        return false;
    }
    uint32_t bytes = (uint32_t)samples * WAV_SAMPLE_BYTES;
    memcpy(header, "RIFF", 4);
    write_le32(header + 4, WAV_HEADER_BYTES - 8 + bytes);
    memcpy(header + 8, "WAVEfmt ", 8);
    write_le32(header + 16, 16);
    write_le16(header + 20, 1);
    write_le16(header + 22, 1);
    write_le32(header + 24, WAV_RATE);
    write_le32(header + 28, WAV_RATE * WAV_SAMPLE_BYTES);
    write_le16(header + 32, WAV_SAMPLE_BYTES);
    write_le16(header + 34, WAV_SAMPLE_BYTES * 8);
    memcpy(header + 36, "data", 4);
    write_le32(header + 40, bytes);
    return true;
}

static bool valid_format(const uint8_t *format, size_t length)
{
    static const uint8_t pcm_guid[] = {
        1, 0, 0, 0, 0, 0, 16, 0, 128, 0, 0, 170, 0, 56, 155, 113,
    };
    if (length < 16 || read_le16(format + 2) != 1 || read_le32(format + 4) != WAV_RATE ||
        read_le32(format + 8) != WAV_RATE * WAV_SAMPLE_BYTES ||
        read_le16(format + 12) != WAV_SAMPLE_BYTES ||
        read_le16(format + 14) != WAV_SAMPLE_BYTES * 8) {
        return false;
    }
    const uint16_t kind = read_le16(format);
    return kind == 1 || (kind == 0xfffe && length >= 40 && read_le16(format + 16) >= 22 &&
                         read_le16(format + 18) == WAV_SAMPLE_BYTES * 8 &&
                         memcmp(format + 24, pcm_guid, sizeof(pcm_guid)) == 0);
}

bool wav_decode(const uint8_t *wav, size_t length, wav_pcm_t *pcm)
{
    if (wav == NULL || pcm == NULL || length < WAV_HEADER_BYTES || length > WAV_MAX_OUTPUT_BYTES ||
        memcmp(wav, "RIFF", 4) != 0 || read_le32(wav + 4) != length - 8 ||
        memcmp(wav + 8, "WAVE", 4) != 0) {
        return false;
    }
    bool format_seen = false;
    for (size_t offset = 12; length - offset >= 8;) {
        const uint8_t *chunk = wav + offset;
        const size_t chunk_size = read_le32(chunk + 4);
        offset += 8;
        if (chunk_size > length - offset || (chunk_size & 1u) > length - offset - chunk_size) {
            return false;
        }
        if (memcmp(chunk, "fmt ", 4) == 0) {
            if (format_seen || !valid_format(wav + offset, chunk_size)) {
                return false;
            }
            format_seen = true;
        } else if (memcmp(chunk, "data", 4) == 0) {
            if (!format_seen || chunk_size == 0 || chunk_size % WAV_SAMPLE_BYTES != 0 ||
                chunk_size > WAV_MAX_OUTPUT_SECONDS * WAV_RATE * WAV_SAMPLE_BYTES) {
                return false;
            }
            *pcm = (wav_pcm_t){.data = wav + offset, .size = chunk_size};
            return true;
        }
        offset += chunk_size + (chunk_size & 1u);
    }
    return false;
}
