/* Incremental LFM2.5-Audio detokenizer. Included after the generated model
 * so it can use the same packed parameter map. Learned projections go through
 * the supplied openTPU callback; only causal history is retained here.
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

enum { HIDDEN = 512, FFN = 2304, HEAD = 32, KV = 256, WINDOW = 30,
       UPSAMPLE = 6, CODEBOOKS = 8, FEATURES = 1282 };

typedef int (*otpu_stream_matrix)(float *, const float *, const uint8_t *,
    const float *, const void *, const float *, int, int, int, int, int, int);

typedef struct {
    const uint8_t *weights;
    const float *scales;
} otpu_q4;

typedef struct {
    const float *op_norm, *ffn_norm;
    const float *conv, *q_norm, *k_norm, *cosine, *sine;
    otpu_q4 in, out, query, key, value, w1, w2, w3;
} otpu_audio_layer;

typedef struct {
    int position;
    float conv[5][2][HIDDEN];
    float key[3][WINDOW][KV];
    float value[3][WINDOW][KV];
} otpu_audio_history;

void *otpu_audio_stream_create(void) {
    return calloc(1, sizeof(otpu_audio_history));
}

void otpu_audio_stream_destroy(void *state) {
    free(state);
}

static int project(otpu_stream_matrix mxu, float *y, const float *x,
                   otpu_q4 w, int rows, int k, int n) {
    return mxu(y, x, w.weights, w.scales, NULL, NULL, rows, k, n, 4, 32, 0);
}

static void rms_norm(float *y, const float *x, const float *w,
                     int rows, int width, float epsilon) {
    for (int row = 0; row < rows; ++row) {
        float sum = 0;
        for (int i = 0; i < width; ++i)
            sum += x[row * width + i] * x[row * width + i];
        float rms = sqrtf(sum / width + epsilon);
        for (int i = 0; i < width; ++i)
            y[row * width + i] = (x[row * width + i] / rms) * w[i];
    }
}

static void rotate(float *x, int heads, const float *cosine, const float *sine) {
    for (int h = 0; h < heads; ++h) {
        float *p = x + h * HEAD;
        for (int j = 0; j < HEAD / 2; ++j) {
            float first = p[j], second = p[j + HEAD / 2];
            p[j] = first * cosine[j] + (-second) * sine[j];
            p[j + HEAD / 2] = second * cosine[j + HEAD / 2] + first * sine[j + HEAD / 2];
        }
    }
}

static void convolve(float *y, const float *projected, float previous[2][HIDDEN],
                     const float *weights, int rows, int position) {
    for (int r = 0; r < rows; ++r) {
        const float *x = projected + r * 3 * HIDDEN;
        for (int j = 0; j < HIDDEN; ++j) {
            float update = x[j] * x[2 * HIDDEN + j];
            float sum = 0;
            if (position + r >= 2) sum += previous[0][j] * weights[3 * j];
            if (position + r >= 1) sum += previous[1][j] * weights[3 * j + 1];
            sum += update * weights[3 * j + 2];
            previous[0][j] = previous[1][j];
            previous[1][j] = update;
            y[r * HIDDEN + j] = x[HIDDEN + j] * sum;
        }
    }
}

static void attend(float *y, float *q, float *k, const float *v,
                   float past_keys[WINDOW][KV], float past_values[WINDOW][KV],
                   const otpu_audio_layer *layer, int rows, int position) {
    for (int r = 0; r < rows; ++r) {
        int p = position + r;
        float *query = q + r * HIDDEN;
        float *key = k + r * KV;
        rotate(query, HIDDEN / HEAD, layer->cosine + p * HEAD, layer->sine + p * HEAD);
        rotate(key, KV / HEAD, layer->cosine + p * HEAD, layer->sine + p * HEAD);
        memcpy(past_keys[p % WINDOW], key, KV * sizeof(float));
        memcpy(past_values[p % WINDOW], v + r * KV, KV * sizeof(float));
        int first = p >= WINDOW ? p - WINDOW + 1 : 0;
        for (int h = 0; h < HIDDEN / HEAD; ++h) {
            int kv = h / (HIDDEN / KV) * HEAD;
            float scores[WINDOW], maximum = -INFINITY;
            for (int i = first; i <= p; ++i) {
                const float *old = past_keys[i % WINDOW] + kv;
                double dot = 0;
                for (int j = 0; j < HEAD; ++j)
                    dot += (double)query[h * HEAD + j] * (double)old[j];
                float score = (float)dot * .1767766922712326f;
                scores[i - first] = score;
                maximum = maximum > score ? maximum : score;
            }
            float sum = 0;
            for (int i = 0; i <= p - first; ++i) {
                scores[i] = expf(scores[i] - maximum);
                sum += scores[i];
            }
            for (int i = 0; i <= p - first; ++i)
                scores[i] /= sum;
            for (int j = 0; j < HEAD; ++j) {
                double output = 0;
                for (int i = first; i <= p; ++i)
                    output += (double)scores[i - first] * (double)past_values[i % WINDOW][kv + j];
                y[r * HIDDEN + h * HEAD + j] = (float)output;
            }
        }
    }
}

/* Resolve exactly the weights used by the generated detokenizer. */
#define P(name) t.tensor_detokenizer__body__##name
#define Q(name) {P(name##_weight_Q4), P(name##_weight_scales)}
#define L(n) .op_norm=P(lfm_layers_##n##_operator_norm_weight), \
             .ffn_norm=P(lfm_layers_##n##_ffn_norm_weight), \
             .w1=Q(lfm_layers_##n##_w1), .w2=Q(lfm_layers_##n##_w2), .w3=Q(lfm_layers_##n##_w3)
#define CONV(n) {L(n), .conv=P(lfm_layers_##n##_conv_weight), \
                 .in=Q(lfm_layers_##n##_in_proj), .out=Q(lfm_layers_##n##_out_proj)}
#define ATTN(n) {L(n), .query=Q(lfm_layers_##n##_q), .key=Q(lfm_layers_##n##_k), \
                 .value=Q(lfm_layers_##n##_v), .out=Q(lfm_layers_##n##_o), \
                 .q_norm=P(lfm_layers_##n##_q_ln_weight), .k_norm=P(lfm_layers_##n##_k_ln_weight), \
                 .cosine=P(_lfm_layers_##n##_rope_cos_bc_output_0), \
                 .sine=P(_lfm_layers_##n##_rope_sin_bc_output_0)}

int otpu_audio_stream_decode(void *state, const void *parameters, const int64_t *codes,
                             int count, float *output, otpu_stream_matrix mxu) {
    otpu_audio_history *history = state;
    /* The generated RoPE table has one row per STFT hop. */
    const int max_rows = OTPU_AUDIO_STREAM_ROWS;
    if (!history || !mxu || count < 1 || count > (max_rows - history->position) / UPSAMPLE)
        return -1;
    for (int i = 0; i < count * CODEBOOKS; ++i)
        if (codes[i] < 0 || codes[i] >= 2048)
            return -1;

    size_t sizes[NUM_PARAMETER_TENSORS];
    UnunionizedTensors t;
    fill_in_parameter_sizes(sizes);
    malloc_and_point_parameters(&t, parameters, sizes);
    const otpu_audio_layer layers[] = {
        CONV(0), CONV(1), ATTN(2), CONV(3), ATTN(4), CONV(5), ATTN(6), CONV(7)
    };
    const otpu_q4 head = Q(lin);
    const float epsilon = *P(_lfm_final_norm_SimplifiedLayerNormalization_output_0_standard_rms_epsilon);
    int rows = count * UPSAMPLE, rc = -1;
    size_t hidden = (size_t)rows * HIDDEN, wide = (size_t)rows * FFN;
    float *memory = malloc((3 * hidden + 2 * wide) * sizeof(float));
    if (!memory) return -1;
    float *x = memory, *norm = x + hidden, *attended = norm + hidden;
    float *a = attended + hidden, *b = a + wide;
    for (int c = 0; c < count; ++c) {
        float *frame = x + c * UPSAMPLE * HIDDEN;
        for (int j = 0; j < HIDDEN; ++j) {
            float sum = 0;
            for (int book = 0; book < CODEBOOKS; ++book) {
                size_t at = codes[c * CODEBOOKS + book] + P(codebook_offsets)[book];
                sum += P(emb_weight)[at * HIDDEN + j];
            }
            frame[j] = sum / CODEBOOKS;
        }
        for (int row = 1; row < UPSAMPLE; ++row)
            memcpy(frame + row * HIDDEN, frame, HIDDEN * sizeof(float));
    }
    for (int i = 0, conv = 0, attn = 0; i < 8; ++i) {
        const otpu_audio_layer *l = &layers[i];
        rms_norm(norm, x, l->op_norm, rows, HIDDEN, epsilon);
        if (l->conv) {
            if (project(mxu, a, norm, l->in, rows, HIDDEN, 3 * HIDDEN)) goto done;
            convolve(attended, a, history->conv[conv++], l->conv, rows, history->position);
        } else {
            float *q = a, *k = b, *v = b + (size_t)rows * KV;
            if (project(mxu, q, norm, l->query, rows, HIDDEN, HIDDEN)
                || project(mxu, k, norm, l->key, rows, HIDDEN, KV)
                || project(mxu, v, norm, l->value, rows, HIDDEN, KV)) goto done;
            rms_norm(q, q, l->q_norm, rows * HIDDEN / HEAD, HEAD, epsilon);
            rms_norm(k, k, l->k_norm, rows * KV / HEAD, HEAD, epsilon);
            attend(attended, q, k, v, history->key[attn], history->value[attn],
                   l, rows, history->position);
            ++attn;
        }
        if (project(mxu, norm, attended, l->out, rows, HIDDEN, HIDDEN)) goto done;
        for (size_t j = 0; j < hidden; ++j)
            x[j] = norm[j] + x[j];
        rms_norm(norm, x, l->ffn_norm, rows, HIDDEN, epsilon);
        if (project(mxu, a, norm, l->w1, rows, HIDDEN, FFN)
            || project(mxu, b, norm, l->w3, rows, HIDDEN, FFN)) goto done;
        for (size_t j = 0; j < wide; ++j) {
            float sigmoid = 1.0f / (1.0f + expf(-a[j]));
            a[j] = (a[j] * sigmoid) * b[j];
        }
        if (project(mxu, norm, a, l->w2, rows, FFN, HIDDEN)) goto done;
        for (size_t j = 0; j < hidden; ++j)
            x[j] = norm[j] + x[j];
    }
    rms_norm(norm, x, P(lfm_embedding_norm_weight), rows, HIDDEN, epsilon);
    if (project(mxu, output, norm, head, rows, HIDDEN, FEATURES)) goto done;
    for (int row = 0; row < rows; ++row)
        for (int j = 0; j < FEATURES; ++j)
            output[row * FEATURES + j] += P(lin_bias)[j];
    history->position += rows;
    rc = 0;
done:
    free(memory);
    return rc;
}

#undef ATTN
#undef CONV
#undef L
#undef Q
#undef P
