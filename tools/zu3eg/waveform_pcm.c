/* Streaming waveform accumulation and PCM conversion for the desktop CPU. */
#include <stddef.h>
#include <stdint.h>
#include <math.h>

void otpu_wave_add(double *restrict signal, const double *restrict frames,
                   const double *restrict window, size_t first_row, size_t rows) {
    for (size_t row = 0; row < rows; ++row) {
        double *destination = signal + (first_row + row) * 320;
        const double *source = frames + row * 1280;
        for (size_t sample = 0; sample < 1280; ++sample)
            destination[sample] += source[sample] * window[sample];
    }
}

void otpu_wave_pcm(const double *restrict signal, const double *restrict inverse,
                   int16_t *restrict output, size_t count) {
    for (size_t sample = 0; sample < count; ++sample) {
        double value = (signal[sample] * inverse[sample]) * 2.0;
        if (value > .98) value = .98;
        if (value < -.98) value = -.98;
        output[sample] = (int16_t)(value * 32767.0);
    }
}

size_t otpu_wave_phrase(const int16_t *pcm, size_t start, size_t end) {
    size_t first_active = end, voiced = 0, quiet_start = 0, boundary = start;
    double maximum = 0;
    for (size_t at = start; at + 480 <= end; at += 480) {
        double sum = 0;
        for (size_t j = 0; j < 480; ++j) {
            double value = pcm[at + j];
            sum += value * value;
        }
        double rms = sqrt(sum / 480);
        if (rms > maximum) maximum = rms;
    }
    double threshold = fmin(196.0, maximum * .04);
    for (size_t at = start; at + 480 <= end; at += 480) {
        double sum = 0;
        int peak = 0;
        for (size_t j = 0; j < 480; ++j) {
            int value = pcm[at + j], magnitude = value < 0 ? -value : value;
            sum += (double)value * value;
            if (magnitude > peak) peak = magnitude;
        }
        int quiet = sqrt(sum / 480) <= threshold && peak <= 786;
        if (quiet) {
            if (!quiet_start) quiet_start = at + 1;
            size_t left = quiet_start - 1;
            if (at + 480 - left >= 17 * 480 && left >= first_active + 32 * 480 && voiced >= 12)
                boundary = left + (at + 480 - left) / 2;
        } else {
            if (first_active == end) first_active = at;
            ++voiced;
            quiet_start = 0;
        }
    }
    return boundary;
}
