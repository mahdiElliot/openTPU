/* Exact scalar semantics of quant._x4 for INT4, with independent parallel rows.
 * Keep contraction/fast-math disabled: candidate ties use NumPy's sum order.
 */
#include <math.h>
#include <stdint.h>
#include <string.h>
#include <omp.h>

int otpu_quantize_int4(const float *input, uint8_t *data, uint8_t *scales,
                     int rows, int cols, int depth, int row_bytes, int scale_bytes,
                     const double *search, int candidates, int threads) {
    if (depth % 4 || depth < 32 || depth > 128 || cols % depth) return 1;
    const int blocks = cols / depth, sub = depth / 4;
    #pragma omp parallel for num_threads(threads) schedule(static)
    for (int row = 0; row < rows; ++row) {
        const float *x = input + (int64_t)row * cols;
        double maximum = 0;
        for (int j = 0; j < cols; ++j) maximum = fmax(maximum, fabs((double)x[j]));
        float sw32 = maximum == 0 ? 1.0f : (float)((maximum / 7.0) / 63.0);
        double sw = sw32;
        uint8_t *q = data + (int64_t)row * row_bytes;
        uint8_t *srow = scales + (int64_t)row * scale_bytes;
        memcpy(srow, &sw32, 4);
        for (int block = 0; block < blocks; ++block) {
            double ideal[4], biggest = 0;
            for (int b = 0; b < 4; ++b) {
                double a = 0;
                for (int j = 0; j < sub; ++j)
                    a = fmax(a, fabs((double)x[block * depth + b * sub + j]));
                ideal[b] = a / 7.0;
                biggest = fmax(biggest, ideal[b]);
            }
            double shift = biggest > 0 ? floor(log2(63.0 * sw / biggest)) : 0;
            int d = (int)fmax(0, fmin(255, shift));
            double unit = sw * exp2(-(double)d);
            uint32_t word = (uint32_t)d;
            for (int b = 0; b < 4; ++b) {
                double best_error = INFINITY;
                int best_multiplier = 1, best_codes[32] = {0};
                double m0 = ideal[b] / unit;
                for (int f = 0; f < candidates; ++f) {
                    int multiplier = (int)fmax(1, fmin(63, nearbyint(m0 * search[f])));
                    double scale = unit * multiplier, errors[32];
                    int codes[32];
                    for (int j = 0; j < sub; ++j) {
                        double value = x[block * depth + b * sub + j];
                        int code = (int)fmax(-7, fmin(7, nearbyint(value / scale)));
                        double delta = code * scale - value;
                        errors[j] = delta * delta;
                        codes[j] = code;
                    }
                    /* NumPy pairwise_sum: eight accumulators, then a fixed tree. */
                    double a[8];
                    for (int j = 0; j < 8; ++j) a[j] = errors[j];
                    for (int j = 8; j < sub; j += 8)
                        for (int t = 0; t < 8; ++t) a[t] += errors[j + t];
                    double error = ((a[0] + a[1]) + (a[2] + a[3]))
                                 + ((a[4] + a[5]) + (a[6] + a[7]));
                    if (f == 0 || error < best_error) {
                        best_error = error;
                        best_multiplier = multiplier;
                        memcpy(best_codes, codes, (unsigned)sub * sizeof(int));
                    }
                }
                word |= (uint32_t)best_multiplier << (8 + 6 * b);
                for (int j = 0; j < sub; ++j) {
                    int column = block * depth + b * sub + j;
                    q[column / 2] |= (uint8_t)((best_codes[j] & 15) << (4 * (column & 1)));
                }
            }
            memcpy(srow + 8 + block * 4, &word, 4);
        }
    }
    return 0;
}
