#include "wav.h"

#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void test_capture(void)
{
    uint8_t *wav = calloc(1, WAV_MAX_INPUT_BYTES);
    assert(wav != NULL);
    assert(!wav_encode_header(wav, 0));
    assert(!wav_encode_header(wav, WAV_MAX_INPUT_SAMPLES + 1));
    assert(wav_encode_header(wav, WAV_MAX_INPUT_SAMPLES));
    assert(memcmp(wav, "RIFF", 4) == 0);
    assert(wav[24] == 128 && wav[25] == 62);
    assert(wav[34] == 16);
    wav_pcm_t decoded;
    assert(wav_decode(wav, WAV_MAX_INPUT_BYTES, &decoded));
    assert(decoded.data == wav + WAV_HEADER_BYTES);
    assert(decoded.size == WAV_MAX_INPUT_SAMPLES * WAV_SAMPLE_BYTES);
    assert(!wav_decode(wav, WAV_MAX_INPUT_BYTES - 1, &decoded));
    wav[22] = 2;
    assert(!wav_decode(wav, WAV_MAX_INPUT_BYTES, &decoded));
    free(wav);
}

static void test_chunks(void)
{
    uint8_t ordinary[WAV_HEADER_BYTES + 4] = {0};
    assert(wav_encode_header(ordinary, 2));
    uint8_t metadata[sizeof(ordinary) + 10] = {0};
    memcpy(metadata, ordinary, 36);
    // A one-byte metadata chunk takes another byte of padding.
    const uint8_t junk[] = {'J', 'U', 'N', 'K', 1, 0, 0, 0, 0xf1, 0};
    memcpy(metadata + 36, junk, sizeof(junk));
    memcpy(metadata + 46, ordinary + 36, sizeof(ordinary) - 36);
    metadata[4] += 10;
    wav_pcm_t decoded;
    assert(wav_decode(metadata, sizeof(metadata), &decoded));
    assert(decoded.size == 4);
    assert(decoded.data == metadata + 54);

    metadata[40] = 0xff;
    assert(!wav_decode(metadata, sizeof(metadata), &decoded));
    metadata[40] = 1;
    metadata[50] = 3;
    assert(!wav_decode(metadata, sizeof(metadata), &decoded));
}

static void test_coordinator_wav(const char *name)
{
    FILE *source = fopen(name, "rb");
    assert(source);
    assert(fseek(source, 0, SEEK_END) == 0);
    const long size = ftell(source);
    assert(size > 0 && size <= WAV_MAX_OUTPUT_BYTES);
    assert(fseek(source, 0, SEEK_SET) == 0);
    uint8_t *wav = malloc((size_t)size);
    assert(wav);
    assert(fread(wav, (size_t)size, 1, source) == 1);
    fclose(source);
    wav_pcm_t decoded;
    assert(wav_decode(wav, (size_t)size, &decoded));
    printf("Coordinator-format PCM accepted: %zu bytes\n", decoded.size);
    free(wav);
}

int main(int argc, char **argv)
{
    test_capture();
    test_chunks();
    if (argc > 1) {
        test_coordinator_wav(argv[1]);
    }
    puts("ESP32-S3 WAV tests passed");
    return 0;
}
