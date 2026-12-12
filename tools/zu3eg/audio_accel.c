/* Whole-projection hook for the generated LFM2.5-Audio C model.
 * The Python owner supplies the physical openTPU callback. Missing/failed
 * acceleration produces NaNs and is surfaced as an exception by that owner.
 */
#include <math.h>
#include <stddef.h>
#include <stdint.h>

typedef int (*otpu_matrix_callback)(float *, const float *, const uint8_t *,
    const float *, const void *, const float *, int, int, int, int, int, int);

static otpu_matrix_callback matrix_callback;
typedef int (*otpu_float_callback)(float *, const float *, const float *, int, int, int);
static otpu_float_callback float_callback;
static int detokenizer_rows;

void otpu_set_detokenizer_rows(int rows) {
    detokenizer_rows = rows;
}

int otpu_audio_detokenizer_limit(int maximum) {
    return detokenizer_rows > 0 && detokenizer_rows < maximum ? detokenizer_rows : maximum;
}

int otpu_audio_detokenizer_enabled(void) {
    return detokenizer_rows > 0;
}

void otpu_set_matrix_callback(otpu_matrix_callback callback) {
    matrix_callback = callback;
}

void otpu_set_float_callback(otpu_float_callback callback) {
    float_callback = callback;
}

void otpu_audio_f32(float *output, const float *input, const float *weights,
                    int rows, int k, int cols) {
    if (!float_callback || float_callback(output, input, weights, rows, k, cols)) {
        for (size_t i = 0; i < (size_t)rows * (size_t)cols; ++i) output[i] = NAN;
    }
}

void otpu_audio_nbits(float *output, const float *input, const uint8_t *weights,
    const float *scales, const void *zero, const float *bias, int rows, int k,
    int cols, int bits, int block, int zero_format) {
    if (!matrix_callback || matrix_callback(output, input, weights, scales, zero,
            bias, rows, k, cols, bits, block, zero_format)) {
        for (size_t i = 0; i < (size_t)rows * (size_t)cols; ++i) output[i] = NAN;
    }
}
