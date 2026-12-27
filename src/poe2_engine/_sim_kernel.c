/*
 * Native C simulation kernel for PoE2 Build Engine (`sim.py` hot paths).
 *
 * Implements:
 *   1. Exact CPython 3.12 MT19937 PRNG (`Modules/_randommodule.c` + `Lib/random.py`
 *      `random()`, `uniform()`, and `_randbelow_with_getrandbits()`).
 *   2. Kernel A: `_uses_to_kill`, `_whole_uses`, and `_hit_and_burn` with exact
 *      binomial PMF (`math.comb` exact table for n <= 67, Pascal double beyond).
 *   3. Kernel B: `boss_trial_loop_c` — full inner Monte Carlo loop of
 *      `simulate_boss_encounter` (both generic and scripted Pinnacle ladder bosses,
 *      `_UseClock`, `_ClipClock`, `ConvalescenceProbe`, Ghost Dance, Time of Need,
 *      Alchemist's Boon, Life Remnants, Infernal Flame, Eternal Life/Youth, Blood
 *      Magic, MoM, CI, `_HitRecently`, Stagger DoT/echo hits, ES cost/sacrifice,
 *      self-ignite, CC buildup, Corrupted Blood, Portal retries, `stop_on_death`).
 *   4. Kernel C: `map_run_packs_and_rares_c` — full Section 2 (packs) and Section 3
 *      (rares) loop of `simulate_map_run` (including `map_plan`/`device`,
 *      `_hit_and_burn`, `_whole_uses`, `CompoundingBurn.fresh_target`,
 *      `_RunningLeech`, Stagger, `ConvalescenceProbe`, Ghost Dance, Time of Need,
 *      `_HitRecently`, Life Remnants, Portal retries, `first_failures`).
 *
 * Build with exact IEEE-754 rounding (no FMA contraction):
 *   Windows (MSVC): cl /nologo /O2 /fp:precise /W3 /LD /MD _sim_kernel.c
 *   Linux/macOS:    cc -O3 -ffp-contract=off -fPIC -shared -Wall -Wextra _sim_kernel.c -lm
 */

#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define SIM_EXPORT __declspec(dllexport)
#else
#define SIM_EXPORT __attribute__((visibility("default")))
#endif

#ifndef INFINITY
#define INFINITY (1e308 * 1e308)
#endif

/* =========================================================================
 * 1. Exact CPython MT19937 PRNG
 * ========================================================================= */

#define MT_N 624
#define MT_M 397
#define MT_MATRIX_A   0x9908b0dfU
#define MT_UPPER_MASK 0x80000000U
#define MT_LOWER_MASK 0x7fffffffU

typedef struct {
    uint32_t mt[MT_N];
    int32_t index;
} MTState;

static void mt_init_genrand_impl(MTState *s, uint32_t seed) {
    uint32_t *mt = s->mt;
    mt[0] = seed;
    for (int mti = 1; mti < MT_N; mti++) {
        mt[mti] = (1812433253U * (mt[mti - 1] ^ (mt[mti - 1] >> 30)) + (uint32_t)mti);
    }
    s->index = MT_N;
}

static void mt_init_by_array_impl(MTState *s, const uint32_t *init_key, int key_length) {
    mt_init_genrand_impl(s, 19650218U);
    uint32_t *mt = s->mt;
    int i = 1;
    int j = 0;
    int k = (MT_N > key_length) ? MT_N : key_length;
    for (; k > 0; k--) {
        mt[i] = (mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >> 30)) * 1664525U))
                + init_key[j] + (uint32_t)j;
        i++;
        j++;
        if (i >= MT_N) {
            mt[0] = mt[MT_N - 1];
            i = 1;
        }
        if (j >= key_length) {
            j = 0;
        }
    }
    for (k = MT_N - 1; k > 0; k--) {
        mt[i] = (mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >> 30)) * 1566083941U))
                - (uint32_t)i;
        i++;
        if (i >= MT_N) {
            mt[0] = mt[MT_N - 1];
            i = 1;
        }
    }
    mt[0] = 0x80000000U;
    s->index = MT_N;
}

static void mt_seed_int64_impl(MTState *s, int64_t seed) {
    uint64_t mag;
    if (seed < 0) {
        mag = (uint64_t)(-(seed + 1)) + 1ULL;
    } else {
        mag = (uint64_t)seed;
    }
    uint32_t key[2];
    int key_len;
    if (mag == 0ULL) {
        key[0] = 0U;
        key_len = 1;
    } else if (mag <= 0xffffffffULL) {
        key[0] = (uint32_t)mag;
        key_len = 1;
    } else {
        key[0] = (uint32_t)(mag & 0xffffffffULL);
        key[1] = (uint32_t)(mag >> 32);
        key_len = 2;
    }
    mt_init_by_array_impl(s, key, key_len);
}

static inline uint32_t mt_genrand_uint32_impl(MTState *s) {
    static const uint32_t mag01[2] = {0x0U, MT_MATRIX_A};
    uint32_t *mt = s->mt;
    uint32_t y;

    if (s->index >= MT_N) {
        int kk;
        for (kk = 0; kk < MT_N - MT_M; kk++) {
            y = (mt[kk] & MT_UPPER_MASK) | (mt[kk + 1] & MT_LOWER_MASK);
            mt[kk] = mt[kk + MT_M] ^ (y >> 1) ^ mag01[y & 0x1U];
        }
        for (; kk < MT_N - 1; kk++) {
            y = (mt[kk] & MT_UPPER_MASK) | (mt[kk + 1] & MT_LOWER_MASK);
            mt[kk] = mt[kk + (MT_M - MT_N)] ^ (y >> 1) ^ mag01[y & 0x1U];
        }
        y = (mt[MT_N - 1] & MT_UPPER_MASK) | (mt[0] & MT_LOWER_MASK);
        mt[MT_N - 1] = mt[MT_M - 1] ^ (y >> 1) ^ mag01[y & 0x1U];
        s->index = 0;
    }

    y = mt[s->index++];
    y ^= (y >> 11);
    y ^= (y << 7) & 0x9d2c5680U;
    y ^= (y << 15) & 0xefc60000U;
    y ^= (y >> 18);
    return y;
}

static inline double mt_random_impl(MTState *s) {
    uint32_t a = mt_genrand_uint32_impl(s) >> 5;
    uint32_t b = mt_genrand_uint32_impl(s) >> 6;
    return (a * 67108864.0 + b) * (1.0 / 9007199254740992.0);
}

static inline double mt_uniform_impl(MTState *s, double a, double b) {
    return a + (b - a) * mt_random_impl(s);
}

static inline int bit_length_u32(uint32_t n) {
    int k = 0;
    while (n > 0U) {
        k++;
        n >>= 1;
    }
    return k;
}

static inline uint32_t mt_randbelow_impl(MTState *s, uint32_t n) {
    /* Exact CPython Lib/random.py _randbelow_with_getrandbits for 1 <= n <= 2^31 */
    int k = bit_length_u32(n);
    uint32_t r = mt_genrand_uint32_impl(s) >> (32 - k);
    while (r >= n) {
        r = mt_genrand_uint32_impl(s) >> (32 - k);
    }
    return r;
}

/* Exported MT19937 API */

/* Exact FIPS 180-4 SHA-512 for short messages (< 112 bytes), matching CPython Random.seed(str) */
static inline uint64_t rotr64(uint64_t x, unsigned int n) {
    return (x >> n) | (x << (64U - n));
}

static void sha512_short(const uint8_t *msg, size_t len, uint8_t out[64]) {
    static const uint64_t K[80] = {
        0x428a2f98d728ae22ULL, 0x7137449123ef65cdULL, 0xb5c0fbcfec4d3b2fULL, 0xe9b5dba58189dbbcULL,
        0x3956c25bf348b538ULL, 0x59f111f1b605d019ULL, 0x923f82a4af194f9bULL, 0xab1c5ed5da6d8118ULL,
        0xd807aa98a3030242ULL, 0x12835b0145706fbeULL, 0x243185be4ee4b28cULL, 0x550c7dc3d5ffb4e2ULL,
        0x72be5d74f27b896fULL, 0x80deb1fe3b1696b1ULL, 0x9bdc06a725c71235ULL, 0xc19bf174cf692694ULL,
        0xe49b69c19ef14ad2ULL, 0xefbe4786384f25e3ULL, 0x0fc19dc68b8cd5b5ULL, 0x240ca1cc77ac9c65ULL,
        0x2de92c6f592b0275ULL, 0x4a7484aa6ea6e483ULL, 0x5cb0a9dcbd41fbd4ULL, 0x76f988da831153b5ULL,
        0x983e5152ee66dfabULL, 0xa831c66d2db43210ULL, 0xb00327c898fb213fULL, 0xbf597fc7beef0ee4ULL,
        0xc6e00bf33da88fc2ULL, 0xd5a79147930aa725ULL, 0x06ca6351e003826fULL, 0x142929670a0e6e70ULL,
        0x27b70a8546d22ffcULL, 0x2e1b21385c26c926ULL, 0x4d2c6dfc5ac42aedULL, 0x53380d139d95b3dfULL,
        0x650a73548baf63deULL, 0x766a0abb3c77b2a8ULL, 0x81c2c92e47edaee6ULL, 0x92722c851482353bULL,
        0xa2bfe8a14cf10364ULL, 0xa81a664bbc423001ULL, 0xc24b8b70d0f89791ULL, 0xc76c51a30654be30ULL,
        0xd192e819d6ef5218ULL, 0xd69906245565a910ULL, 0xf40e35855771202aULL, 0x106aa07032bbd1b8ULL,
        0x19a4c116b8d2d0c8ULL, 0x1e376c085141ab53ULL, 0x2748774cdf8eeb99ULL, 0x34b0bcb5e19b48a8ULL,
        0x391c0cb3c5c95a63ULL, 0x4ed8aa4ae3418acbULL, 0x5b9cca4f7763e373ULL, 0x682e6ff3d6b2b8a3ULL,
        0x748f82ee5defb2fcULL, 0x78a5636f43172f60ULL, 0x84c87814a1f0ab72ULL, 0x8cc702081a6439ecULL,
        0x90befffa23631e28ULL, 0xa4506cebde82bde9ULL, 0xbef9a3f7b2c67915ULL, 0xc67178f2e372532bULL,
        0xca273eceea26619cULL, 0xd186b8c721c0c207ULL, 0xeada7dd6cde0eb1eULL, 0xf57d4f7fee6ed178ULL,
        0x06f067aa72176fbaULL, 0x0a637dc5a2c898a6ULL, 0x113f9804bef90daeULL, 0x1b710b35131c471bULL,
        0x28db77f523047d84ULL, 0x32caab7b40c72493ULL, 0x3c9ebe0a15c9bebcULL, 0x431d67c49c100d4cULL,
        0x4cc5d4becb3e42b6ULL, 0x597f299cfc657e2aULL, 0x5fcb6fab3ad6faecULL, 0x6c44198c4a475817ULL
    };
    uint8_t block[128];
    memset(block, 0, sizeof(block));
    if (len > 0) {
        memcpy(block, msg, len);
    }
    block[len] = 0x80U;
    uint64_t bit_len = (uint64_t)len * 8ULL;
    for (int i = 0; i < 8; i++) {
        block[120 + i] = (uint8_t)(bit_len >> (56 - i * 8));
    }

    uint64_t w[80];
    for (int i = 0; i < 16; i++) {
        int off = i * 8;
        w[i] = ((uint64_t)block[off] << 56) | ((uint64_t)block[off + 1] << 48)
             | ((uint64_t)block[off + 2] << 40) | ((uint64_t)block[off + 3] << 32)
             | ((uint64_t)block[off + 4] << 24) | ((uint64_t)block[off + 5] << 16)
             | ((uint64_t)block[off + 6] << 8)  | ((uint64_t)block[off + 7]);
    }
    for (int i = 16; i < 80; i++) {
        uint64_t s0 = rotr64(w[i - 15], 1) ^ rotr64(w[i - 15], 8) ^ (w[i - 15] >> 7);
        uint64_t s1 = rotr64(w[i - 2], 19) ^ rotr64(w[i - 2], 61) ^ (w[i - 2] >> 6);
        w[i] = w[i - 16] + s0 + w[i - 7] + s1;
    }

    uint64_t a = 0x6a09e667f3bcc908ULL;
    uint64_t b = 0xbb67ae8584caa73bULL;
    uint64_t c = 0x3c6ef372fe94f82bULL;
    uint64_t d = 0xa54ff53a5f1d36f1ULL;
    uint64_t e = 0x510e527fade682d1ULL;
    uint64_t f = 0x9b05688c2b3e6c1fULL;
    uint64_t g = 0x1f83d9abfb41bd6bULL;
    uint64_t h = 0x5be0cd19137e2179ULL;

    for (int i = 0; i < 80; i++) {
        uint64_t S1 = rotr64(e, 14) ^ rotr64(e, 18) ^ rotr64(e, 41);
        uint64_t ch = (e & f) ^ ((~e) & g);
        uint64_t temp1 = h + S1 + ch + K[i] + w[i];
        uint64_t S0 = rotr64(a, 28) ^ rotr64(a, 34) ^ rotr64(a, 39);
        uint64_t maj = (a & b) ^ (a & c) ^ (b & c);
        uint64_t temp2 = S0 + maj;
        h = g;
        g = f;
        f = e;
        e = d + temp1;
        d = c;
        c = b;
        b = a;
        a = temp1 + temp2;
    }

    uint64_t H[8] = {
        0x6a09e667f3bcc908ULL + a,
        0xbb67ae8584caa73bULL + b,
        0x3c6ef372fe94f82bULL + c,
        0xa54ff53a5f1d36f1ULL + d,
        0x510e527fade682d1ULL + e,
        0x9b05688c2b3e6c1fULL + f,
        0x1f83d9abfb41bd6bULL + g,
        0x5be0cd19137e2179ULL + h
    };
    for (int i = 0; i < 8; i++) {
        int off = i * 8;
        for (int j = 0; j < 8; j++) {
            out[off + j] = (uint8_t)(H[i] >> (56 - j * 8));
        }
    }
}

static void mt_seed_uses_int64_impl(MTState *s, int64_t seed) {
    uint8_t buf[96];
    buf[0] = 'u'; buf[1] = 's'; buf[2] = 'e'; buf[3] = 's'; buf[4] = '-';
    size_t pos = 5;
    uint64_t mag;
    if (seed < 0) {
        buf[pos++] = '-';
        mag = (uint64_t)(-(seed + 1)) + 1ULL;
    } else {
        mag = (uint64_t)seed;
    }
    uint8_t rev[24];
    size_t nd = 0;
    do {
        rev[nd++] = (uint8_t)('0' + (mag % 10ULL));
        mag /= 10ULL;
    } while (mag > 0ULL);
    while (nd > 0) {
        buf[pos++] = rev[--nd];
    }
    sha512_short(buf, pos, buf + pos);
    size_t total = pos + 64;
    uint32_t key[32];
    int key_len = 0;
    size_t rem = total;
    while (rem > 0) {
        uint32_t word = 0U;
        for (int b = 0; b < 4 && rem > 0; b++) {
            rem--;
            word |= ((uint32_t)buf[rem]) << (b * 8);
        }
        key[key_len++] = word;
    }
    while (key_len > 1 && key[key_len - 1] == 0U) {
        key_len--;
    }
    mt_init_by_array_impl(s, key, key_len);
}

SIM_EXPORT void mt_seed_uses_int64(MTState *s, int64_t seed) {
    mt_seed_uses_int64_impl(s, seed);
}

SIM_EXPORT void mt_init_from_state(MTState *s, const uint32_t state[MT_N], int32_t index) {
    memcpy(s->mt, state, MT_N * sizeof(uint32_t));
    s->index = index;
}

SIM_EXPORT void mt_export_state(const MTState *s, uint32_t state[MT_N], int32_t *index) {
    memcpy(state, s->mt, MT_N * sizeof(uint32_t));
    *index = s->index;
}

SIM_EXPORT void mt_seed_int64(MTState *s, int64_t seed) {
    mt_seed_int64_impl(s, seed);
}

SIM_EXPORT void mt_init_by_array(MTState *s, const uint32_t *init_key, int32_t key_length) {
    mt_init_by_array_impl(s, init_key, (int)key_length);
}

SIM_EXPORT uint32_t mt_genrand_uint32(MTState *s) {
    return mt_genrand_uint32_impl(s);
}

SIM_EXPORT double mt_random(MTState *s) {
    return mt_random_impl(s);
}

SIM_EXPORT double mt_uniform(MTState *s, double a, double b) {
    return mt_uniform_impl(s, a, b);
}

SIM_EXPORT uint32_t mt_randbelow(MTState *s, uint32_t n) {
    return mt_randbelow_impl(s, n);
}

SIM_EXPORT void mt_fill_random(MTState *s, double *out, int32_t n) {
    for (int32_t i = 0; i < n; i++) {
        out[i] = mt_random_impl(s);
    }
}

SIM_EXPORT void mt_fill_uniform(MTState *s, double a, double b, double *out, int32_t n) {
    for (int32_t i = 0; i < n; i++) {
        out[i] = mt_uniform_impl(s, a, b);
    }
}

SIM_EXPORT void mt_fill_randbelow(MTState *s, uint32_t bound, uint32_t *out, int32_t n) {
    for (int32_t i = 0; i < n; i++) {
        out[i] = mt_randbelow_impl(s, bound);
    }
}

/* =========================================================================
 * 2. Kernel A: Binomial critical hits, _uses_to_kill, _whole_uses, _hit_and_burn
 * ========================================================================= */

#define COMB_EXACT_MAX 67
#define COMB_BIG_MAX   1024
#define UBIG_WORDS     16  /* 1024 bits: exact C(n, k) for all n <= 1024 (entire finite double range) */

static uint64_t g_comb67[COMB_EXACT_MAX + 1][COMB_EXACT_MAX + 1];
static int g_comb_ready = 0;

static void ensure_comb_table(void) {
    if (g_comb_ready) return;
    for (int n = 0; n <= COMB_EXACT_MAX; n++) {
        g_comb67[n][0] = 1ULL;
        g_comb67[n][n] = 1ULL;
        for (int k = 1; k < n; k++) {
            g_comb67[n][k] = g_comb67[n - 1][k - 1] + g_comb67[n - 1][k];
        }
    }
    g_comb_ready = 1;
}

typedef struct {
    uint64_t w[UBIG_WORDS];
} UBig;

static inline void ubig_add_inplace(UBig *a, const UBig *b, int nwords) {
    uint64_t carry = 0ULL;
    for (int i = 0; i < nwords; i++) {
        uint64_t s1 = a->w[i] + b->w[i];
        uint64_t c1 = (s1 < a->w[i]) ? 1ULL : 0ULL;
        uint64_t s2 = s1 + carry;
        uint64_t c2 = (s2 < s1) ? 1ULL : 0ULL;
        a->w[i] = s2;
        carry = c1 + c2;
    }
}

static inline int ubig_bit_is_set(const UBig *v, int bit_pos) {
    return (int)((v->w[bit_pos >> 6] >> (bit_pos & 63)) & 1ULL);
}

static inline uint64_t ubig_extract_top53(const UBig *v, int shift) {
    int wi = shift >> 6;
    int bi = shift & 63;
    uint64_t lo = v->w[wi] >> bi;
    if (bi > 11 && wi + 1 < UBIG_WORDS) {
        lo |= v->w[wi + 1] << (64 - bi);
    }
    return lo & ((1ULL << 53) - 1ULL);
}

static double ubig_to_double_exact(const UBig *v, int max_words) {
    /* Exact IEEE-754 round-to-nearest-even matching CPython PyLong_AsDouble */
    int top = max_words - 1;
    while (top > 0 && v->w[top] == 0ULL) top--;
    if (top == 0 && v->w[0] < (1ULL << 53)) {
        return (double)v->w[0];
    }
    uint64_t tw = v->w[top];
    int msb = 63;
    while (msb > 0 && ((tw >> msb) & 1ULL) == 0ULL) msb--;
    int bits = top * 64 + msb + 1;
    int shift = bits - 53;
    uint64_t mant = ubig_extract_top53(v, shift);
    int round_bit = ubig_bit_is_set(v, shift - 1);
    int sticky = 0;
    int rem_bits = shift - 1;
    int full_words = rem_bits >> 6;
    int part_bits = rem_bits & 63;
    for (int i = 0; i < full_words; i++) {
        if (v->w[i] != 0ULL) { sticky = 1; break; }
    }
    if (!sticky && part_bits > 0) {
        if ((v->w[full_words] & ((1ULL << part_bits) - 1ULL)) != 0ULL) sticky = 1;
    }
    if (round_bit && (sticky || (mant & 1ULL))) {
        mant += 1ULL;
    }
    return ldexp((double)mant, shift);
}

static inline double binom_pmf_exact(int hits, int k, double crit, double one_minus_crit, const double *comb_row) {
    double c = (hits <= COMB_EXACT_MAX) ? (double)g_comb67[hits][k] : comb_row[k];
    return c * pow(crit, (double)k) * pow(one_minus_crit, (double)(hits - k));
}

typedef struct {
    int cur_n;
    UBig *cur;
    double *row;
} PascalState;

static void pascal_init(PascalState *ps) {
    ps->cur_n = -1;
    ps->cur = NULL;
    ps->row = NULL;
}

static void pascal_free(PascalState *ps) {
    if (ps->cur != NULL) free(ps->cur);
    if (ps->row != NULL) free(ps->row);
    ps->cur = NULL;
    ps->row = NULL;
    ps->cur_n = -1;
}

static int pascal_advance_to(PascalState *ps, int target_n) {
    if (target_n > COMB_BIG_MAX) return -1;
    if (ps->cur == NULL) {
        ps->cur = (UBig *)calloc((size_t)(COMB_BIG_MAX + 1), sizeof(UBig));
        ps->row = (double *)malloc((size_t)(COMB_BIG_MAX + 1) * sizeof(double));
        if (!ps->cur || !ps->row) {
            pascal_free(ps);
            return -1;
        }
        for (int k = 0; k <= COMB_EXACT_MAX; k++) {
            ps->cur[k].w[0] = g_comb67[COMB_EXACT_MAX][k];
        }
        ps->cur_n = COMB_EXACT_MAX;
    }
    for (int m = ps->cur_n + 1; m <= target_n; m++) {
        int nwords = (m >> 6) + 1;
        if (nwords > UBIG_WORDS) nwords = UBIG_WORDS;
        memset(&ps->cur[m], 0, sizeof(UBig));
        ps->cur[m].w[0] = 1ULL;
        for (int k = m - 1; k >= 1; k--) {
            ubig_add_inplace(&ps->cur[k], &ps->cur[k - 1], nwords);
        }
    }
    ps->cur_n = target_n;
    int max_words = (target_n >> 6) + 1;
    if (max_words > UBIG_WORDS) max_words = UBIG_WORDS;
    for (int k = 0; k <= target_n; k++) {
        ps->row[k] = ubig_to_double_exact(&ps->cur[k], max_words);
    }
    return 0;
}

/* Exact CPython 3.12 builtins.sum() Neumaier compensated summation */
typedef struct {
    double hi;
    double lo;
} PyFloatSum;

static inline void py_fsum_init(PyFloatSum *fs) {
    fs->hi = 0.0;
    fs->lo = 0.0;
}

static inline void py_fsum_add(PyFloatSum *fs, double x) {
    double hi = fs->hi;
    double t = hi + x;
    double c = (fabs(hi) >= fabs(x)) ? ((hi - t) + x) : ((x - t) + hi);
    fs->hi = t;
    fs->lo += c;
}

static inline double py_fsum_result(const PyFloatSum *fs) {
    return fs->hi + fs->lo;
}

static double uses_to_kill_impl(double life, double crit, double bonus, int rolls) {
    if (crit <= 0.0 || bonus <= 0.0 || life > 25.0) {
        return ceil(life - 1e-6);
    }
    ensure_comb_table();
    double ordinary = 1.0 / (1.0 + crit * bonus) / (double)rolls;
    double total = 1.0;
    int uses = 1;
    double one_minus_crit = 1.0 - crit;
    PascalState ps;
    pascal_init(&ps);
    while ((double)(uses * rolls) * ordinary < life - 1e-6) {
        int hits = uses * rolls;
        int fewer = (int)ceil(((life - 1e-6) / ordinary - (double)hits) / bonus);
        if (fewer > 0) {
            int limit = (fewer < hits + 1) ? fewer : (hits + 1);
            if (hits > COMB_EXACT_MAX) {
                if (pascal_advance_to(&ps, hits) != 0) {
                    pascal_free(&ps);
                    return NAN;
                }
            }
            PyFloatSum fs;
            py_fsum_init(&fs);
            for (int k = 0; k < limit; k++) {
                py_fsum_add(&fs, binom_pmf_exact(hits, k, crit, one_minus_crit, ps.row));
            }
            total += py_fsum_result(&fs);
        }
        uses += 1;
    }
    pascal_free(&ps);
    return total;
}

static double whole_uses_impl(
    double first, double use, double life, double hit, double reaches,
    int runs, double crit, double bonus, int rolls
) {
    if (life <= 0.0) {
        return first;
    }
    double uses;
    if (runs) {
        uses = ceil(life / hit - 1e-6);
    } else {
        double ratio = life / hit;
        double rounded = nearbyint(ratio * 1000.0) / 1000.0;
        uses = uses_to_kill_impl(rounded, crit, bonus, rolls);
        if (isnan(uses)) return NAN;
    }
    double r = (reaches > 1.0) ? reaches : 1.0;
    double base = first + (r * uses - 1.0) * use;
    if (runs) {
        return base + (life / hit - uses + 1.0) * use;
    }
    return base;
}

static int hit_and_burn_impl(
    double first, double use, double life, double hit,
    const double *burns, int n_burns,
    double lasts, double reaches, double least,
    double crit_chance, double crit_bonus, int crit_rolls,
    double *out_best, double *out_attack
) {
    if (life <= 0.0) {
        double v = (first > least) ? first : least;
        *out_best = v;
        *out_attack = v;
        return 0;
    }
    if (n_burns <= 0) {
        return -1;
    }
    ensure_comb_table();
    double best = INFINITY;
    double attack = INFINITY;
    double r = (reaches > 1.0) ? reaches : 1.0;
    double top = burns[n_burns - 1];
    double ordinary = hit / (1.0 + crit_chance * crit_bonus) / (double)crit_rolls;
    double min_use_lasts = (use < lasts) ? use : lasts;

    double uses_raw = ceil((life - top * (lasts - use)) / (hit + top * use) - 1e-6);
    int uses = (uses_raw > 1.0) ? (int)uses_raw : 1;

    PyFloatSum burnt_fs;
    py_fsum_init(&burnt_fs);
    int pre_lim = uses - 1;
    if (pre_lim > n_burns) pre_lim = n_burns;
    for (int i = 0; i < pre_lim; i++) {
        py_fsum_add(&burnt_fs, burns[i]);
    }
    double burnt = py_fsum_result(&burnt_fs) * min_use_lasts;

    double one_minus_chance = 1.0 - crit_chance;
    PascalState ps;
    pascal_init(&ps);

    while (uses <= n_burns) {
        double busy = first + (r * (double)uses - 1.0) * use;
        if (busy >= best) {
            break;
        }
        int hits = uses * crit_rolls;
        if (hits > COMB_EXACT_MAX) {
            if (pascal_advance_to(&ps, hits) != 0) {
                pascal_free(&ps);
                return -1;
            }
        }
        double none = binom_pmf_exact(hits, 0, crit_chance, one_minus_chance, ps.row);
        double weakest = burns[uses - 1] * (none + (1.0 - none) / (1.0 + crit_bonus));

        double rem0 = life - (double)hits * ordinary - burnt;
        double wait;
        if (rem0 > 0.0) {
            if (crit_chance > 0.0) {
                double some_sum = 0.0;
                for (int k = 1; k <= hits; k++) {
                    double rem = life - ((double)hits + (double)k * crit_bonus) * ordinary - burnt;
                    if (rem <= 0.0) {
                        break;
                    }
                    double share = binom_pmf_exact(hits, k, crit_chance, one_minus_chance, ps.row);
                    some_sum += share * rem;
                }
                wait = (none * rem0 + some_sum / (1.0 + crit_bonus)) / weakest;
            } else {
                wait = (none * rem0) / weakest;
            }
        } else {
            wait = 0.0;
        }
        if (wait <= lasts) {
            if (busy + wait >= best) {
                break;
            }
            best = busy + wait;
            attack = busy;
        }
        burnt += burns[uses - 1] * min_use_lasts;
        uses += 1;
    }
    pascal_free(&ps);

    if (isinf(best)) {
        double eff_hit = hit + top * use;
        double wu = whole_uses_impl(
            first, use, life, eff_hit, r, 0,
            crit_chance, crit_bonus * hit / eff_hit, crit_rolls
        );
        if (isnan(wu)) return -1;
        best = wu;
        attack = wu;
    }
    if (hit > 0.0) {
        double plain = whole_uses_impl(
            first, use, life, hit, r, 0,
            crit_chance, crit_bonus, crit_rolls
        );
        if (isnan(plain)) return -1;
        if (plain < best) {
            best = plain;
            attack = plain;
        }
    }
    double final_best = (best > least) ? best : least;
    double final_attack = (attack > least) ? attack : least;
    if (final_attack > final_best) final_attack = final_best;
    *out_best = final_best;
    *out_attack = final_attack;
    return 0;
}

SIM_EXPORT double uses_to_kill_c(double life, double crit, double bonus, int32_t rolls) {
    return uses_to_kill_impl(life, crit, bonus, (int)rolls);
}

SIM_EXPORT double whole_uses_c(
    double first, double use, double life, double hit, double reaches,
    int32_t runs, double crit, double bonus, int32_t rolls
) {
    return whole_uses_impl(first, use, life, hit, reaches, (int)runs, crit, bonus, (int)rolls);
}

SIM_EXPORT int32_t hit_and_burn_c(
    double first, double use, double life, double hit,
    const double *burns, int32_t n_burns,
    double lasts, double reaches, double least,
    double crit_chance, double crit_bonus, int32_t crit_rolls,
    double *out_best, double *out_attack
) {
    return (int32_t)hit_and_burn_impl(
        first, use, life, hit, burns, (int)n_burns,
        lasts, reaches, least, crit_chance, crit_bonus, (int)crit_rolls,
        out_best, out_attack
    );
}

/* =========================================================================
 * Shared Combat Helpers
 * ========================================================================= */

typedef struct {
    int32_t mode; /* 0 = max_hit<=1, 1 = linear, 2 = concave armour */
    int32_t _pad;
    double max_hit;
    double pool;
    double armour;
    double armour_ratio;
    double max_pdr;
    double res_mult;
    double other_mult;
} MitigationCurve;

static inline double mitigate_hit(const MitigationCurve *c, double raw) {
    if (raw <= 0.0) return 0.0;
    if (c->mode == 0) return c->pool * 2.0;
    if (c->mode == 1) return (raw / c->max_hit) * c->pool;
    double pdr = c->armour / (c->armour + c->armour_ratio * raw * c->res_mult);
    double eff = (pdr < c->max_pdr) ? pdr : c->max_pdr;
    return raw * (1.0 - eff) * c->other_mult;
}

static inline double apply_hit_damage(
    double dmg_val,
    double *cur_es,
    double *cur_mana,
    double *cur_life,
    double mom_frac,
    int is_chaos,
    int chaos_immune,
    int eternal_life,
    int chaos_not_double_es_damage,
    double chaos_es_mult
) {
    if (dmg_val <= 0.0 || (is_chaos && chaos_immune)) {
        return 0.0;
    }
    double rem;
    if (*cur_es > 0.0) {
        if (is_chaos && !chaos_not_double_es_damage) {
            double scaled = dmg_val * chaos_es_mult;
            double es_loss = (*cur_es < scaled) ? *cur_es : scaled;
            *cur_es -= es_loss;
            rem = dmg_val - es_loss / chaos_es_mult;
            if (rem < 0.0) rem = 0.0;
        } else {
            double es_loss = (*cur_es < dmg_val) ? *cur_es : dmg_val;
            *cur_es -= es_loss;
            rem = dmg_val - es_loss;
            if (rem < 0.0) rem = 0.0;
        }
    } else {
        rem = dmg_val;
    }
    if (rem <= 0.0) {
        return 0.0;
    }
    if (mom_frac > 0.0 && *cur_mana > 0.0) {
        double want = rem * mom_frac;
        double mana_abs = (*cur_mana < want) ? *cur_mana : want;
        *cur_mana -= mana_abs;
        rem -= mana_abs;
    }
    if (rem > 0.0 && !(eternal_life && *cur_es > 0.0)) {
        *cur_life -= rem;
        return rem;
    }
    return 0.0;
}

static inline double recover_life(
    double life,
    double maximum,
    double net_gain,
    double leech,
    int life_leech_overflow,
    int has_paid_overflow_fraction,
    double paid_overflow_fraction,
    double life_leech_full_factor
) {
    double target = life + net_gain;
    if (target <= maximum) {
        return target;
    }
    double base = (maximum > life) ? maximum : life;
    double ordinary = (base < target) ? base : target;
    if (leech <= 0.0 || !life_leech_overflow) {
        return ordinary;
    }
    double cap = 1.5 * maximum;
    if (has_paid_overflow_fraction) {
        double a = leech * paid_overflow_fraction;
        double b = target - ordinary;
        double extra = (a < b) ? a : b;
        double res = ordinary + extra;
        return (cap < res) ? cap : res;
    }
    double b = target - ordinary;
    double extra = (leech < b) ? leech : b;
    double res = ordinary + extra * life_leech_full_factor;
    return (cap < res) ? cap : res;
}

static inline double fresh_boss(double seconds) {
    if (seconds >= 4.25) return 1.0;
    return 0.14 + (1.0 - 0.14) * seconds / 4.25;
}

static inline void corrupted_blood(
    double *life, double max_life, double lost, double *debuff, double inflicted
) {
    double pos_lost = (lost > 0.0) ? lost : 0.0;
    double extra = (*debuff < pos_lost) ? *debuff : pos_lost;
    *life -= extra;
    double next_d = *debuff - extra + inflicted;
    double cap = max_life / 2.0;
    *debuff = (next_d < cap) ? next_d : cap;
}

static inline double flask_fraction(double instant, double duration, double seconds) {
    double s = (seconds > 0.0) ? seconds : 0.0;
    double ratio = s / duration;
    if (ratio > 1.0) ratio = 1.0;
    return instant + (1.0 - instant) * ratio;
}

static inline double cold_clip(double seconds, double gap, double bonus, double window, double clip_cycle_s) {
    if (bonus <= 0.0 || seconds <= 0.0 || gap <= 0.0) {
        return seconds;
    }
    double full = seconds * (1.0 + bonus);
    double b = gap - full;
    double t_share = (sqrt(b * b + 4.0 * (1.0 + bonus) * full * gap) - b) / (2.0 * (1.0 + bonus));
    if (window <= 0.0) {
        return t_share;
    }
    double t_cold;
    if (clip_cycle_s > 0.0) {
        t_cold = (full <= clip_cycle_s) ? full : (clip_cycle_s + (full - clip_cycle_s) / (1.0 + bonus));
    } else {
        t_cold = full;
    }
    if (t_cold <= t_share) {
        return t_share;
    }
    double carry = 1.0 - gap / window;
    if (carry <= 0.0) {
        return t_cold;
    }
    return carry * t_share + (1.0 - carry) * t_cold;
}

static inline double burn_fresh_target(double seconds, double burn_mean, double burn_channel) {
    const double BURN_TICK = 0.075;
    double s = (seconds > 0.0) ? seconds : 0.0;
    double work = s * burn_mean / BURN_TICK;
    double full = nearbyint(burn_channel / BURN_TICK);
    double ignites = ceil((sqrt(1.0 + 8.0 * work) - 1.0) / 2.0 - 1e-9);
    if (ignites <= full) {
        double v = ignites * BURN_TICK;
        return (seconds > v) ? seconds : v;
    }
    double v = burn_channel + (work - full * (full + 1.0) / 2.0) * BURN_TICK / burn_mean;
    return (seconds > v) ? seconds : v;
}

/* =========================================================================
 * 3. Kernel B: Boss Encounter Inner Trial Loop (`boss_trial_loop_c`)
 * ========================================================================= */

#define MAX_SCRIPT_ACTIONS 16
#define MAX_ACTION_HITS    10
#define MAX_SCRIPT_GROUPS  16
#define MAX_LANDING        64
#define MAX_PHASE_BREAKS   16
#define MAX_CLIP_PARTS     16
#define MAX_CLIP_RELOADS   64
#define MAX_STAGGER_ITEMS  256

typedef struct {
    double windup;
    double phys;
    double ele;
    double blood;
    int32_t heavy;
    int32_t sure;
} ScriptMoveC;

typedef struct {
    double busy;
    double cooldown;
    int32_t group_id;
    int32_t n_hits;
    ScriptMoveC hits[MAX_ACTION_HITS];
} ScriptActionC;

typedef struct {
    int32_t count;
    int32_t _pad;
    double windup;
    double spacing;
    double immune;
    double chance;
    double phys;
    double ele;
} ScriptBarrageC;

typedef struct {
    int32_t has_script;
    int32_t n_opening;
    int32_t n_later;
    int32_t beam_index; /* -1 if none */
    int32_t has_corridor;
    int32_t has_chain;
    double downtime;
    double corridor_at;
    double chain_after;
    double away;
    double away_within;
    ScriptBarrageC corridor;
    ScriptBarrageC chain;
    ScriptActionC opening[MAX_SCRIPT_ACTIONS];
    ScriptActionC later[MAX_SCRIPT_ACTIONS];
} BossScriptC;

typedef struct {
    /* Run control */
    int32_t runs;
    int32_t extra_portals;
    int32_t stop_on_death;
    int32_t n_phase_breaks;
    double phase_breaks[MAX_PHASE_BREAKS];
    int32_t scripted_post_phase_attack;
    int32_t has_conv;

    /* Boss profile & timings */
    double dt;
    double boss_hp;
    double boss_timeout_seconds;
    double damage_required;
    double eff_boss_hit_interval;
    double eff_boss_slam_interval;
    double boss_interval_mult;
    double enfeeble_boss_dmg_mult;
    double base_phys_hit;
    double base_ele_hit;
    double base_chaos_hit;
    double slam_phys;
    double slam_ele;
    double slam_chaos;
    double arena_dot_eff_ps;
    double arena_tick;

    /* Player pools & initial run state */
    double max_life;
    double max_es;
    double es_cap;
    double max_mana;
    double pool;
    double mom_frac;
    double chaos_es_mult;

    double init_life;
    double init_es;
    double init_mana;
    double init_life_flask_charges;
    double init_mana_flask_charges;
    double init_es_recharge_delay;
    int32_t init_ghost_shrouds;
    int32_t _pad0;
    double init_conv_cd;
    double init_ghost_shroud_timer;
    double init_ghost_regen_timer;
    double init_conv_uninterruptible;
    double init_ton_timer;

    /* Mitigation & avoidance */
    MitigationCurve phys_taken;
    MitigationCurve ele_taken;
    MitigationCurve chaos_taken;

    double calm_evade;
    double calm_deflect;
    double calm_taken;
    double hit_evade;
    double hit_deflect;
    double hit_taken;

    double block_p;
    double spell_block_p;
    double dmg_taken_on_block;
    double deflect_mult;
    double kite_avoid_p;
    double slam_dodge_p;
    double dodge_pause_s;
    double blink_cooldown;
    double stats_evasion;

    /* Recovery & flasks */
    double rec_m;
    double es_delay_cfg;
    double es_recharge_ps;
    double life_recharge_ps;
    double mana_gain;
    double upkeep;
    double mana_needed;
    double raw_skill_cost;
    double mana_flask_at;
    double life_flask_at;
    double life_flask_total;
    double mana_flask_total;
    double life_flask_rate;
    double mana_flask_rate;

    double lf_capacity;
    double lf_cost;
    double lf_duration;
    double lf_gain;
    double lf_instant;
    double lf_regen;
    int32_t lf_lasts;

    int32_t mf_lasts;
    double mf_capacity;
    double mf_cost;
    double mf_duration;
    double mf_gain;
    double mf_instant;
    double mf_regen;

    double life_regen_tick;
    double es_regen_tick;
    double es_leech_tick;
    double life_gain_tick;
    double leech_tick;
    double life_remnant_gain;
    double life_spend_ps;
    double es_sacrifice_ps;
    double es_sacrifice_pct_on_cast;
    double es_sacrifice_more;
    double es_cost_drain_ps;
    double es_pause;
    double self_ignite_dps;
    double max_infernal_flame;
    double infernal_nuke;

    /* Convalescence */
    double conv_mana_cost;
    double conv_cast_rate;
    double conv_duration;
    double conv_cooldown;

    /* Damage & CC */
    double base_uptime;
    double damage_tick;
    double ailment_tick;
    double flows;
    double cc_duration_s;
    double cc_rate_per_s;

    /* Stagger */
    double stagger_delay_s;
    double stagger_echo_ratio;
    int32_t stagger_is_dot;

    /* Life leech overflow */
    int32_t can_overleech;
    int32_t life_leech_overflow;
    int32_t has_paid_overflow_fraction;
    double paid_overflow_fraction;
    double life_leech_full_factor;

    /* Boolean flags */
    int32_t chaos_immune;
    int32_t normal_chaos_es;
    int32_t eternal_life;
    int32_t blood_magic;
    int32_t has_infernal_flame;
    int32_t no_life_flask_recovery;
    int32_t has_ghost_dance;
    int32_t has_time_of_need;
    int32_t has_alchemist_boon;
    int32_t has_blink;
    int32_t is_passive_dmg;
    int32_t pays_es;

    /* _UseClock config */
    int32_t has_uses;
    int32_t use_ailments;
    double use_rate;
    double use_crit;
    double use_bonus;
    double use_lost;
    double use_chance;
    double use_ordinary;
    double use_rolls;
    double use_many;
    int32_t use_limit;
    int32_t use_steps;
    int32_t use_each;

    /* _ClipClock config */
    int32_t has_clips;
    double clip_size;
    double clip_rate;
    double clip_reload;
    double clip_steady;
    double clip_firing_share;
    int32_t clip_n_parts;
    int32_t _pad1;
    double clip_part_window[MAX_CLIP_PARTS];
    double clip_part_percent[MAX_CLIP_PARTS];

    /* Ghost Dance */
    double ghost_shroud_interval;
    int32_t ghost_shroud_cap;
    int32_t ghost_timer_runs_at_cap;
    int32_t reset_ghost_shrouds;
    int32_t _pad_gd;

    /* Clip clock parity extensions (ABI v4) */
    double clip_consume_factor;
    int32_t clip_head_start;
    int32_t _pad_clip;

    /* ABI v5 extensions (Wave H/I parity) */
    double es_loss_ps;
    double life_flask_instant_amt;
    int32_t conv_early_end_resumes_cd;
    int32_t _pad_v5;
} BossTrialParams;

typedef struct {
    int32_t kills;
    int32_t first_attempt_kills;
    int32_t survivals;
    int32_t one_shot_deaths;
    int32_t attrition_deaths;
    int32_t completed_runs;
    double total_kill_ttk;
    double total_elapsed_all;
    double elapsed_combat;
    double total_realized_dps;
    double total_mana_uptime;
    double total_dmg_progress;
} BossTrialResult;

typedef struct {
    double land_t;
    ScriptMoveC move;
} LandingItem;

typedef struct {
    double t;
    double val;
} StaggerItem;

typedef struct {
    double at;
    double n;
} ClipReloadItem;

typedef struct {
    double size;
    double ammo;
    double rate;
    double reload_t;
    double steady;
    double firing_share;
    double consume_factor;
    double max_window;
    int n_parts;
    const double *part_window;
    const double *part_percent;
    double time;
    double reloading;
    int n_reloads;
    ClipReloadItem reloads[MAX_CLIP_RELOADS];
} ClipClockState;

static inline void clip_clock_prune(ClipClockState *c) {
    int w = 0;
    for (int i = 0; i < c->n_reloads; i++) {
        if (c->time - c->reloads[i].at < c->max_window) {
            c->reloads[w++] = c->reloads[i];
        }
    }
    c->n_reloads = w;
}

static inline void clip_clock_reset(ClipClockState *c, const BossTrialParams *p) {
    c->size = p->clip_size;
    c->ammo = p->clip_size;
    c->rate = p->clip_rate;
    c->reload_t = p->clip_reload;
    c->steady = p->clip_steady;
    c->firing_share = p->clip_firing_share;
    c->consume_factor = (p->clip_consume_factor > 0.0) ? p->clip_consume_factor : 1.0;
    c->n_parts = p->clip_n_parts;
    c->part_window = p->clip_part_window;
    c->part_percent = p->clip_part_percent;
    double mw = 0.0;
    for (int i = 0; i < c->n_parts; i++) {
        if (c->part_window[i] > mw) mw = c->part_window[i];
    }
    c->max_window = (mw > 0.0) ? mw : 8.0;
    c->time = 0.0;
    c->reloading = 0.0;
    if (p->clip_head_start != 0) {
        c->n_reloads = 1;
        c->reloads[0].at = -1.0;
        c->reloads[0].n = c->size;
    } else {
        c->n_reloads = 0;
    }
}

static double clip_clock_advance(ClipClockState *c, double dt, double firing) {
    double total = 0.0;
    const double step_dt = dt / 4.0;
    const double ammo_drain = (firing > 0.0) ? (c->rate * step_dt * firing * c->consume_factor) : 0.0;
    for (int s = 0; s < 4; s++) {
        c->time += step_dt;
        if (c->reloading > 0.0) {
            c->reloading -= step_dt;
            if (c->reloading <= 0.0) {
                if (c->n_reloads >= MAX_CLIP_RELOADS) {
                    clip_clock_prune(c);
                    if (c->n_reloads >= MAX_CLIP_RELOADS) {
                        memmove(&c->reloads[0], &c->reloads[1], (MAX_CLIP_RELOADS - 1) * sizeof(ClipReloadItem));
                        c->n_reloads = MAX_CLIP_RELOADS - 1;
                    }
                }
                c->reloads[c->n_reloads].at = c->time;
                c->reloads[c->n_reloads].n = c->size - c->ammo;
                c->n_reloads++;
                c->ammo = c->size;
            }
            continue;
        }
        if (firing <= 0.0) {
            if (c->ammo < 0.5 * c->size) {
                c->reloading = c->reload_t;
            }
            continue;
        }
        double more = 1.0;
        for (int pi = 0; pi < c->n_parts; pi++) {
            double win = c->part_window[pi];
            double pct = c->part_percent[pi];
            PyFloatSum sum_n;
            py_fsum_init(&sum_n);
            for (int ri = 0; ri < c->n_reloads; ri++) {
                if (c->time - c->reloads[ri].at < win) {
                    py_fsum_add(&sum_n, c->reloads[ri].n);
                }
            }
            more *= 1.0 + pct / 100.0 * py_fsum_result(&sum_n);
        }
        total += more / c->steady / c->firing_share / 4.0;
        c->ammo -= ammo_drain;
        if (c->ammo <= 0.0) {
            c->ammo = 0.0;
            c->reloading = c->reload_t;
        }
    }
    if (c->n_reloads > 0) {
        clip_clock_prune(c);
    }
    return total;
}

typedef struct {
    int new_c;
    int crit_c;
} UseRecentPair;

typedef struct {
    double rate;
    double crit;
    double bonus;
    double lost;
    double dt;
    int ailments;
    double chance;
    double ordinary;
    double rolls;
    double many;
    int limit;
    int steps;
    int each;

    double part;
    int total;
    int critical;
    double now;
    int head;
    UseRecentPair *recent;
} UseClockState;

static inline void use_clock_reset(UseClockState *u) {
    u->part = 0.0;
    u->total = 0;
    u->critical = 0;
    u->now = 0.0;
    u->head = 0;
    if (u->ailments && u->recent != NULL) {
        memset(u->recent, 0, (size_t)u->steps * sizeof(UseRecentPair));
    }
}

static inline double use_clock_strength(const UseClockState *u, double burning, double critical) {
    double more = 1.0;
    if (u->rolls != 0.0 && burning > 1.0) {
        more = 1.0 + u->rolls * (1.0 - 1.0 / burning) / (1.0 - 1.0 / u->many);
    }
    double b_lim = ((double)u->limit < burning) ? (double)u->limit : burning;
    double c_lim = ((double)u->limit < critical) ? (double)u->limit : critical;
    return u->ordinary * more * (b_lim + u->bonus * c_lim);
}

static inline void use_clock_advance(
    UseClockState *u, MTState *use_rng, double share, int target,
    double *out_hits, double *out_burns
) {
    u->part += u->rate * share * u->dt;
    int landed = (int)u->part;
    u->part -= (double)landed;
    double hits = 0.0;
    int new_c = 0;
    int crit_c = 0;
    int n_iter = target ? landed : 0;
    for (int i = 0; i < n_iter; i++) {
        int is_crit = (mt_random_impl(use_rng) < u->crit) ? 1 : 0;
        hits += 1.0 + u->bonus * (double)is_crit;
        if (u->ailments && (u->chance >= 1.0 || mt_random_impl(use_rng) < u->chance)) {
            new_c += u->each;
            crit_c += is_crit * u->each;
        }
    }
    double burns = 0.0;
    if (u->ailments) {
        burns = u->now;
        UseRecentPair gone = u->recent[u->head];
        u->recent[u->head].new_c = new_c;
        u->recent[u->head].crit_c = crit_c;
        u->head++;
        if (u->head >= u->steps) u->head = 0;
        if (new_c || gone.new_c) {
            u->total += new_c - gone.new_c;
            u->critical += crit_c - gone.crit_c;
            u->now = use_clock_strength(u, (double)u->total, (double)u->critical);
        }
        burns = target ? (0.5 * (burns + u->now)) : 0.0;
    }
    *out_hits = hits / (1.0 + u->crit * u->bonus) / (u->rate * u->dt);
    *out_burns = burns;
}

typedef struct {
    int is_later;
    double ready_at[MAX_SCRIPT_GROUPS];
    LandingItem landing[MAX_LANDING];
    int n_landing;
    double next_action;
    double arena_t;
    double corridor_at;
    double chain_at;
    double arena_hit_at;
    double away_at;
    double away_timer;
    int had_corridor;
    ScriptBarrageC barrage;
    ScriptMoveC cur_move;
} ScriptRunState;

static int script_begin_action(
    ScriptRunState *ss, const ScriptActionC *action,
    double active_t, double boss_interval_mult, MTState *rng
) {
    for (int i = 0; i < action->n_hits; i++) {
        if (ss->n_landing >= MAX_LANDING) return -1;
        ss->landing[ss->n_landing].land_t = active_t + action->hits[i].windup * boss_interval_mult;
        ss->landing[ss->n_landing].move = action->hits[i];
        ss->n_landing++;
    }
    double walk = (mt_random_impl(rng) < 0.15) ? mt_uniform_impl(rng, 1.4, 2.2) : 0.0;
    ss->next_action = active_t + (action->busy + walk) * boss_interval_mult;
    return 0;
}

static int script_opening(
    ScriptRunState *ss, const BossScriptC *sc,
    double active_t, double boss_interval_mult, MTState *rng,
    double *next_hit, double *next_slam
) {
    ss->is_later = 0;
    for (int i = 0; i < MAX_SCRIPT_GROUPS; i++) ss->ready_at[i] = 0.0;
    ss->n_landing = 0;
    ss->next_action = active_t;
    if (sc->beam_index >= 0) {
        const ScriptActionC *beam = &sc->opening[sc->beam_index];
        ss->ready_at[beam->group_id] = active_t + beam->cooldown;
        if (script_begin_action(ss, beam, active_t, boss_interval_mult, rng) != 0) return -1;
    }
    *next_hit = INFINITY;
    *next_slam = INFINITY;
    ss->arena_t = 0.0;
    ss->chain_at = INFINITY;
    ss->arena_hit_at = INFINITY;
    ss->away_at = INFINITY;
    ss->away_timer = 0.0;
    ss->had_corridor = (sc->has_corridor && mt_random_impl(rng) < sc->corridor.chance) ? 1 : 0;
    ss->corridor_at = ss->had_corridor ? sc->corridor_at : INFINITY;
    return 0;
}

static inline void script_start_barrage(
    ScriptRunState *ss, const ScriptBarrageC *which, double slam_dodge_p, MTState *rng
) {
    ss->barrage = *which;
    if (mt_random_impl(rng) >= slam_dodge_p) {
        uint32_t idx = mt_randbelow_impl(rng, (uint32_t)which->count);
        ss->arena_hit_at = ss->arena_t + which->windup + which->spacing * (double)idx;
    }
}

static const ScriptActionC *script_choose_action(
    ScriptRunState *ss, const BossScriptC *sc, double active_t, MTState *rng
) {
    const ScriptActionC *acts = ss->is_later ? sc->later : sc->opening;
    int n_acts = ss->is_later ? sc->n_later : sc->n_opening;
    int ready_idx[MAX_SCRIPT_ACTIONS];
    int n_ready = 0;
    for (int i = 0; i < n_acts; i++) {
        if (ss->ready_at[acts[i].group_id] <= active_t) {
            ready_idx[n_ready++] = i;
        }
    }
    if (n_ready == 0) return NULL;
    uint32_t pick = mt_randbelow_impl(rng, (uint32_t)n_ready);
    const ScriptActionC *chosen = &acts[ready_idx[pick]];
    ss->ready_at[chosen->group_id] = active_t + chosen->cooldown;
    return chosen;
}

SIM_EXPORT int32_t boss_trial_loop_c(
    const BossTrialParams *p,
    const BossScriptC *sc,
    MTState *rng,
    MTState *use_rng,
    BossTrialResult *out
) {
    memset(out, 0, sizeof(BossTrialResult));
    const int has_script = (sc != NULL && sc->has_script) ? 1 : 0;
    const double dt = p->dt;
    const double max_life = p->max_life;
    const double max_es = p->max_es;
    const double es_cap = p->es_cap;
    const double max_mana = p->max_mana;
    const double pool = p->pool;
    const double mom_frac = p->mom_frac;
    const double chaos_es_mult = p->chaos_es_mult;

    UseClockState uclock;
    UseRecentPair stack_recent[256];
    UseRecentPair *heap_recent = NULL;
    if (p->has_uses) {
        uclock.rate = p->use_rate;
        uclock.crit = p->use_crit;
        uclock.bonus = p->use_bonus;
        uclock.lost = p->use_lost;
        uclock.dt = dt;
        uclock.ailments = p->use_ailments;
        uclock.chance = p->use_chance;
        uclock.ordinary = p->use_ordinary;
        uclock.rolls = p->use_rolls;
        uclock.many = p->use_many;
        uclock.limit = p->use_limit;
        uclock.steps = p->use_steps;
        uclock.each = p->use_each;
        if (uclock.ailments) {
            if (uclock.steps <= 256) {
                uclock.recent = stack_recent;
            } else {
                heap_recent = (UseRecentPair *)malloc((size_t)uclock.steps * sizeof(UseRecentPair));
                if (!heap_recent) return -1;
                uclock.recent = heap_recent;
            }
        } else {
            uclock.recent = NULL;
        }
    }

    ClipClockState cclock;
    StaggerItem delayed_hits[MAX_STAGGER_ITEMS];
    StaggerItem stagger_dots[MAX_STAGGER_ITEMS];
    ScriptRunState sstate;
    int32_t status = 0;

    for (int32_t run_i = 0; run_i < p->runs; run_i++) {
        double recent_until = -INFINITY;
        out->completed_runs += 1;

        double boss_hp = p->boss_hp;
        double life = p->init_life;
        double es = p->init_es;
        double mana = p->init_mana;
        double life_flask_charges = p->init_life_flask_charges;
        double mana_flask_charges = p->init_mana_flask_charges;
        double es_recharge_delay = p->init_es_recharge_delay;
        int ghost_shrouds = p->init_ghost_shrouds;
        double conv_cd = p->init_conv_cd;

        double infernal_flame = 0.0;
        double infernal_idle_timer = 0.0;
        double life_flask_timer = 0.0;
        double mana_flask_timer = 0.0;
        double corrupted = 0.0;
        int n_delayed = 0;
        int n_sdots = 0;

        double ghost_shroud_timer = p->init_ghost_shroud_timer;
        double ghost_regen_timer = p->init_ghost_regen_timer;
        double conv_uninterruptible = p->init_conv_uninterruptible;
        double conv_cd_pause = p->init_conv_uninterruptible;
        double conv_cast = 0.0;
        double ton_timer = p->init_ton_timer;
        double dodge_pause_timer = 0.0;
        double dodge_ready = 0.0;
        double es_rest = 0.0;

        double cc_buildup = 0.0;
        int cc_procs = 0;
        double cc_threshold = 1.0;
        double boss_cc_timer = 0.0;

        double t = 0.0;
        double active_t = 0.0;
        double next_hit = p->eff_boss_hit_interval * mt_uniform_impl(rng, 0.85, 1.15);
        double next_slam = p->eff_boss_slam_interval * mt_uniform_impl(rng, 0.90, 1.10);

        memset(&sstate, 0, sizeof(ScriptRunState));
        sstate.corridor_at = INFINITY;
        sstate.chain_at = INFINITY;
        sstate.arena_hit_at = INFINITY;
        sstate.away_at = INFINITY;
        if (has_script) {
            sstate.barrage = sc->chain;
            if (script_opening(&sstate, sc, active_t, p->boss_interval_mult, rng, &next_hit, &next_slam) != 0) {
                status = -1;
                break;
            }
        }

        int phase_idx = 0;
        double phase_stall = 0.0;
        int pending_post_phase_scripted = 0;

        int active_ticks = 0;
        int mana_ok_ticks = 0;
        double damage_dealt = 0.0;
        double attempt_from = 0.0;
        double best_attempt = 0.0;
        double met_at = 0.0;
        int dead = 0;
        int had_death = 0;
        int portals_left = p->extra_portals;

        if (p->has_clips) clip_clock_reset(&cclock, p);
        if (p->has_uses) use_clock_reset(&uclock);

        #define PORTAL_RESET() do { \
            if (portals_left > 0) { \
                portals_left -= 1; \
                double cur_attempt = damage_dealt - attempt_from; \
                if (cur_attempt > best_attempt) best_attempt = cur_attempt; \
                attempt_from = damage_dealt; \
                boss_hp = p->boss_hp; \
                phase_idx = 0; \
                phase_stall = 0.0; \
                boss_cc_timer = 0.0; \
                cc_buildup = 0.0; \
                pending_post_phase_scripted = 0; \
                cc_procs = 0; \
                cc_threshold = 1.0; \
                if (has_script) { \
                    if (script_opening(&sstate, sc, active_t, p->boss_interval_mult, rng, &next_hit, &next_slam) != 0) { \
                        status = -1; \
                        dead = 1; \
                        break; \
                    } \
                } \
                if (p->has_clips) clip_clock_reset(&cclock, p); \
                if (p->has_uses) use_clock_reset(&uclock); \
                t += 10.0; \
                met_at = t; \
                life = max_life; \
                es = max_es; \
                mana = max_mana; \
                infernal_flame = 0.0; \
                infernal_idle_timer = 0.0; \
                life_flask_charges = p->no_life_flask_recovery ? 0.0 : p->lf_capacity; \
                mana_flask_charges = p->mf_capacity; \
                life_flask_timer = 0.0; \
                mana_flask_timer = 0.0; \
                es_recharge_delay = 0.0; \
                ghost_shrouds = p->reset_ghost_shrouds; \
                ghost_shroud_timer = 0.0; \
                ghost_regen_timer = 0.0; \
                conv_cast = 0.0; \
                conv_uninterruptible = 0.0; \
                conv_cd_pause = 0.0; \
                es_rest = 0.0; \
                dodge_pause_timer = 0.0; \
                corrupted = 0.0; \
                n_delayed = 0; \
                n_sdots = 0; \
            } else { \
                dead = 1; \
            } \
        } while (0)

        while (t < p->boss_timeout_seconds && boss_hp > 0.0 && !dead) {
            t += dt;
            if (conv_uninterruptible > 0.0) {
                conv_uninterruptible -= dt;
                if (conv_uninterruptible < 0.0) conv_uninterruptible = 0.0;
            }
            if (conv_cd_pause > 0.0) {
                conv_cd_pause -= dt;
                if (conv_cd_pause < 0.0) conv_cd_pause = 0.0;
            } else if (conv_cd > 0.0) {
                conv_cd -= dt;
                if (conv_cd < 0.0) conv_cd = 0.0;
            }

            if (has_script && boss_cc_timer <= 0.0) {
                sstate.arena_t += dt;
                if (sstate.arena_t >= sstate.corridor_at) {
                    sstate.chain_at = sstate.corridor_at + sc->chain_after;
                    sstate.corridor_at = INFINITY;
                    phase_stall += sc->corridor.immune;
                    script_start_barrage(&sstate, &sc->corridor, p->slam_dodge_p, rng);
                } else if (sstate.arena_t >= sstate.chain_at) {
                    sstate.chain_at = INFINITY;
                    if (!sstate.is_later) {
                        phase_stall += sc->chain.immune;
                        script_start_barrage(&sstate, &sc->chain, p->slam_dodge_p, rng);
                    }
                }
            }

            if (p->has_ghost_dance) {
                double gd_int = (p->ghost_shroud_interval > 0.0) ? p->ghost_shroud_interval : 10.1;
                int gd_cap = (p->ghost_shroud_cap > 0) ? p->ghost_shroud_cap : 3;
                if (ghost_shrouds < gd_cap) {
                    ghost_shroud_timer += dt;
                    if (ghost_shroud_timer >= gd_int) {
                        ghost_shroud_timer -= gd_int;
                        ghost_shrouds += 1;
                        if (ghost_shrouds >= gd_cap && !p->ghost_timer_runs_at_cap) {
                            ghost_shroud_timer = 0.0;
                        }
                    }
                } else if (p->ghost_timer_runs_at_cap) {
                    ghost_shroud_timer += dt;
                    if (ghost_shroud_timer >= gd_int) {
                        ghost_shroud_timer -= gd_int;
                    }
                }
            }

            if (p->has_time_of_need && !p->no_life_flask_recovery) {
                ton_timer += dt;
                if (ton_timer >= 8.1) {
                    ton_timer -= 8.1;
                    double cap_l = (max_life > life) ? max_life : life;
                    double nl = life + 628.0 * p->rec_m;
                    life = (cap_l < nl) ? cap_l : nl;
                }
            }

            if (p->lf_regen != 0.0 || p->mf_regen != 0.0) {
                if (!p->no_life_flask_recovery) {
                    double nc = life_flask_charges + p->lf_regen * dt;
                    life_flask_charges = (p->lf_capacity < nc) ? p->lf_capacity : nc;
                }
                double nmc = mana_flask_charges + p->mf_regen * dt;
                mana_flask_charges = (p->mf_capacity < nmc) ? p->mf_capacity : nmc;
            }

            if (life_flask_timer > 0.0 && !p->no_life_flask_recovery) {
                double step = (dt < life_flask_timer) ? dt : life_flask_timer;
                if (life < max_life) {
                    double nl = life + p->life_flask_rate * step;
                    life = (max_life < nl) ? max_life : nl;
                }
                if (life < max_life || p->lf_lasts) {
                    life_flask_timer -= dt;
                    if (life_flask_timer < 0.0) life_flask_timer = 0.0;
                } else {
                    life_flask_timer = 0.0;
                }
            }
            if (mana_flask_timer > 0.0 && !p->blood_magic && !p->has_infernal_flame) {
                double step = (dt < mana_flask_timer) ? dt : mana_flask_timer;
                if (mana < max_mana) {
                    double nm = mana + p->mana_flask_rate * step;
                    mana = (max_mana < nm) ? max_mana : nm;
                }
                if (mana < max_mana || p->mf_lasts) {
                    mana_flask_timer -= dt;
                    if (mana_flask_timer < 0.0) mana_flask_timer = 0.0;
                } else {
                    mana_flask_timer = 0.0;
                }
            }

            if (p->arena_dot_eff_ps > 0.0) {
                if (es <= 0.0 && mom_frac == 0.0) {
                    life -= p->arena_tick;
                } else {
                    apply_hit_damage(
                        p->arena_tick, &es, &mana, &life, mom_frac,
                        0, 0, p->eternal_life, 0, chaos_es_mult
                    );
                }
                if (life <= 0.0) {
                    had_death = 1;
                    out->attrition_deaths += 1;
                    PORTAL_RESET();
                    if (status != 0) break;
                    continue;
                }
            }

            if (p->has_conv && conv_cd <= 0.0 && conv_cast <= 0.0
                    && conv_uninterruptible <= 0.0 && dodge_pause_timer <= 0.0
                    && es < max_es * 0.45 && p->es_recharge_ps > 0.0 && mana >= p->conv_mana_cost) {
                mana -= p->conv_mana_cost;
                conv_cast = 1.0 / p->conv_cast_rate;
            }

            if (phase_stall > 0.0) {
                phase_stall -= dt;
                if (phase_stall < 0.0) phase_stall = 0.0;
                if (p->has_clips) clip_clock_advance(&cclock, dt, 0.0);
                if (p->has_uses) {
                    double uh, ub;
                    use_clock_advance(&uclock, use_rng, 0.0, 0, &uh, &ub);
                }
                if (p->has_infernal_flame) {
                    infernal_idle_timer += dt;
                    if (infernal_idle_timer >= 2.0 && infernal_flame > 0.0) {
                        infernal_flame -= p->max_infernal_flame * 0.25 * dt;
                        if (infernal_flame < 0.0) infernal_flame = 0.0;
                    }
                }
                if (phase_stall <= 0.0 && pending_post_phase_scripted) {
                    pending_post_phase_scripted = 0;
                    if (!has_script) {
                        double target_slam = active_t + 1.0;
                        if (target_slam < next_slam) next_slam = target_slam;
                    }
                }
            } else {
                active_ticks += 1;
                if (boss_cc_timer <= 0.0) {
                    active_t += dt;
                }

                double dodge_dps_scale = 1.0;
                if (dodge_pause_timer > 0.0) {
                    dodge_pause_timer -= dt;
                    if (dodge_pause_timer < 0.0) dodge_pause_timer = 0.0;
                    dodge_dps_scale = p->is_passive_dmg ? 0.90 : 0.0;
                }
                if (conv_cast > 0.0) {
                    dodge_dps_scale = 0.0;
                }
                int away = 0;
                if (has_script) {
                    sstate.away_at -= dt;
                    if (sstate.away_at <= 0.0) {
                        sstate.away_at = INFINITY;
                        sstate.away_timer = sc->away;
                    }
                    if (sstate.away_timer > 0.0) {
                        sstate.away_timer -= dt;
                        dodge_dps_scale = 0.0;
                        away = 1;
                    }
                }

                if (p->mana_gain < 0.0) {
                    mana += p->mana_gain;
                    if (mana < 0.0) mana = 0.0;
                } else if (mana < max_mana) {
                    mana += p->mana_gain;
                    if (mana >= max_mana) mana = max_mana;
                }

                if (p->life_remnant_gain != 0.0 && dodge_dps_scale > 0.0) {
                    double cap_l = max_life * 1.5;
                    if (life > cap_l) cap_l = life;
                    double nl = life + p->life_remnant_gain;
                    life = (cap_l < nl) ? cap_l : nl;
                }

                if (!p->blood_magic && !p->has_infernal_flame
                        && (p->mana_needed > 0.1 || p->upkeep > 0.0)
                        && mana < p->mana_flask_at
                        && mana_flask_timer <= 0.0
                        && mana_flask_charges >= p->mf_cost) {
                    mana_flask_charges -= p->mf_cost;
                    mana_flask_timer = p->mf_duration;
                    double nm = mana + p->mf_instant * p->mana_flask_total;
                    mana = (max_mana < nm) ? max_mana : nm;
                    double step = (dt < mana_flask_timer) ? dt : mana_flask_timer;
                    nm = mana + p->mana_flask_rate * step;
                    mana = (max_mana < nm) ? max_mana : nm;
                    if (mana < max_mana || p->mf_lasts) {
                        mana_flask_timer -= dt;
                        if (mana_flask_timer < 0.0) mana_flask_timer = 0.0;
                    } else {
                        mana_flask_timer = 0.0;
                    }
                }

                double ramp = fresh_boss(t - met_at);
                double working_share = 0.0;
                int es_sac_paid = (p->es_sacrifice_ps > 0.0 && es >= max_es * p->es_sacrifice_pct_on_cast / 100.0) ? 1 : 0;
                if (p->es_sacrifice_ps > 0.0 && !es_sac_paid) {
                    ramp /= 1.0 + p->es_sacrifice_more / 100.0;
                }

                if (p->has_clips) {
                    ramp *= clip_clock_advance(&cclock, dt, away ? 0.0 : (p->base_uptime * dodge_dps_scale));
                }
                if (p->pays_es) {
                    if (es_rest > 0.0) {
                        es_rest = (es < max_es) ? (es_rest - dt) : 0.0;
                        dodge_dps_scale = 0.0;
                    } else if (es < p->es_cost_drain_ps * dt) {
                        es_rest = p->es_pause;
                        dodge_dps_scale = 0.0;
                    }
                }

                if (dodge_dps_scale <= 0.0) {
                    mana_ok_ticks += 1;
                } else if (mana >= p->mana_needed || p->mana_needed <= 0.1) {
                    if (p->mana_needed > 0.0) {
                        mana -= p->mana_needed;
                        if (mana < 0.0) mana = 0.0;
                    }
                    mana_ok_ticks += 1;
                    double uptime = p->base_uptime * dodge_dps_scale;
                    if (p->life_spend_ps > 0.0 && p->eternal_life && es > 0.0) {
                        /* cannot pay Life cost while Eternal Life locks Life above 0 ES */
                    } else {
                        working_share = uptime;
                        double dmg = p->flows * p->damage_tick * uptime * ramp * mt_uniform_impl(rng, 0.92, 1.08);
                        boss_hp -= dmg;
                        damage_dealt += dmg;
                        if (p->life_spend_ps > 0.0) {
                            life -= p->life_spend_ps * dt * uptime;
                        }
                    }
                    if (es_sac_paid) {
                        es -= p->es_sacrifice_ps * dt * uptime;
                        if (es < 0.0) es = 0.0;
                    }
                    if (p->es_loss_ps > 0.0) {
                        es -= p->es_loss_ps * dt * uptime;
                        if (es < 0.0) es = 0.0;
                    }
                    if (p->es_cost_drain_ps > 0.0 && es > 0.0) {
                        es -= p->es_cost_drain_ps * dt * uptime;
                        if (es < 0.0) es = 0.0;
                        if (p->pays_es) {
                            es_recharge_delay = p->es_delay_cfg;
                        }
                    }
                    if (p->self_ignite_dps > 0.0) {
                        apply_hit_damage(
                            p->self_ignite_dps * dt, &es, &mana, &life, mom_frac,
                            0, 0, p->eternal_life, 0, chaos_es_mult
                        );
                    }
                    if (p->has_infernal_flame) {
                        double flame_gain = p->raw_skill_cost * uptime;
                        if (flame_gain > 0.0) {
                            infernal_flame += flame_gain;
                            infernal_idle_timer = 0.0;
                            if (infernal_flame >= p->max_infernal_flame) {
                                infernal_flame = 0.0;
                                apply_hit_damage(
                                    p->infernal_nuke, &es, &mana, &life, mom_frac,
                                    0, 0, p->eternal_life, 0, chaos_es_mult
                                );
                            }
                        } else {
                            infernal_idle_timer += dt;
                            if (infernal_idle_timer >= 2.0 && infernal_flame > 0.0) {
                                infernal_flame -= p->max_infernal_flame * 0.25 * dt;
                                if (infernal_flame < 0.0) infernal_flame = 0.0;
                            }
                        }
                    }
                    if (p->can_overleech) {
                        life = recover_life(
                            life, max_life, p->life_gain_tick * uptime, p->leech_tick * uptime,
                            p->life_leech_overflow, p->has_paid_overflow_fraction,
                            p->paid_overflow_fraction, p->life_leech_full_factor
                        );
                    } else if (life < max_life) {
                        life += p->life_gain_tick * uptime;
                        if (life > max_life) life = max_life;
                    }
                    if (max_es > 0.0 && p->es_leech_tick > 0.0) {
                        double ne = es + p->es_leech_tick * uptime;
                        es = (es_cap < ne) ? es_cap : ne;
                    }
                } else {
                    double denom_m = (p->mana_needed > 1e-6) ? p->mana_needed : 1e-6;
                    double ratio = mana / denom_m;
                    mana = 0.0;
                    double cap_up = (p->base_uptime < 0.65) ? p->base_uptime : 0.65;
                    double uptime = cap_up * ratio * dodge_dps_scale;
                    working_share = uptime;
                    double dmg = p->flows * p->damage_tick * uptime * ramp;
                    boss_hp -= dmg;
                    damage_dealt += dmg;
                    life = recover_life(
                        life, max_life, p->life_gain_tick * uptime, p->leech_tick * uptime,
                        p->life_leech_overflow, p->has_paid_overflow_fraction,
                        p->paid_overflow_fraction, p->life_leech_full_factor
                    );
                }

                if (p->has_uses) {
                    double uh, ub;
                    use_clock_advance(&uclock, use_rng, working_share, !away, &uh, &ub);
                    double dmg = ((1.0 - p->flows) * p->damage_tick * uh + p->ailment_tick * ub) * ramp;
                    boss_hp -= dmg;
                    damage_dealt += dmg;
                }

                if (p->cc_rate_per_s > 0.0 && boss_cc_timer <= 0.0 && boss_hp > 0.0 && working_share > 0.0) {
                    cc_buildup += (p->cc_rate_per_s * dt) * working_share;
                    if (cc_buildup >= cc_threshold) {
                        cc_buildup = 0.0;
                        boss_cc_timer = p->cc_duration_s;
                        cc_procs += 1;
                        cc_threshold = 1.0 + 5.0 * (double)cc_procs;
                    }
                } else if (boss_cc_timer > 0.0) {
                    boss_cc_timer -= dt;
                    if (boss_cc_timer < 0.0) boss_cc_timer = 0.0;
                }

                while (phase_idx < p->n_phase_breaks && boss_hp <= p->phase_breaks[phase_idx]) {
                    phase_idx += 1;
                    phase_stall = 2.5;
                    if (has_script) {
                        boss_hp = p->boss_hp;
                        phase_stall = sc->downtime;
                        boss_cc_timer = 0.0;
                        sstate.is_later = 1;
                        for (int gi = 0; gi < MAX_SCRIPT_GROUPS; gi++) sstate.ready_at[gi] = 0.0;
                        sstate.n_landing = 0;
                        sstate.next_action = active_t;
                        sstate.away_at = (sc->away != 0.0) ? mt_uniform_impl(rng, 0.0, sc->away_within) : INFINITY;
                        if (sc->has_chain && !sstate.had_corridor && mt_random_impl(rng) < sc->chain.chance) {
                            script_start_barrage(&sstate, &sc->chain, p->slam_dodge_p, rng);
                        }
                    }
                    if (p->scripted_post_phase_attack && phase_idx >= p->n_phase_breaks) {
                        pending_post_phase_scripted = 1;
                    }
                }
            }

            /* Passive recovery */
            if (life < max_life) {
                life += p->life_regen_tick;
                if (life >= max_life) life = max_life;
            }
            if (p->life_recharge_ps > 0.0 && es_recharge_delay <= 0.0) {
                double cap_l = (max_life > life) ? max_life : life;
                double nl = life + p->life_recharge_ps * dt;
                life = (cap_l < nl) ? cap_l : nl;
            }
            if (max_es > 0.0) {
                if (p->es_regen_tick > 0.0) {
                    double ne = es + p->es_regen_tick;
                    es = (es_cap < ne) ? es_cap : ne;
                }
                if (ghost_regen_timer > 0.0) {
                    double step = (dt < ghost_regen_timer) ? dt : ghost_regen_timer;
                    double ne = es + (p->stats_evasion * 0.02) * p->rec_m * step;
                    es = (es_cap < ne) ? es_cap : ne;
                    ghost_regen_timer -= dt;
                    if (ghost_regen_timer < 0.0) ghost_regen_timer = 0.0;
                }
                if (es_recharge_delay > 0.0 && conv_uninterruptible <= 0.0) {
                    es_recharge_delay -= dt;
                } else if (p->es_recharge_ps > 0.0) {
                    double ne = es + p->es_recharge_ps * dt;
                    es = (max_es < ne) ? max_es : ne;
                }
                if (conv_cast > 0.0) {
                    conv_cast -= dt;
                    if (conv_cast < 0.0) conv_cast = 0.0;
                    if (conv_cast <= 0.0 && p->has_conv) {
                        conv_cd = p->conv_cooldown;
                        conv_uninterruptible = p->conv_duration;
                        conv_cd_pause = p->conv_duration;
                        es_recharge_delay = 0.0;
                    }
                }
                if (es >= max_es) {
                    conv_uninterruptible = 0.0;
                    if (p->conv_early_end_resumes_cd) {
                        conv_cd_pause = 0.0;
                    }
                }
            } else if (es_recharge_delay > 0.0) {
                es_recharge_delay -= dt;
            }

            /* Resolve due delayed-damage stagger hits & DoTs */
            if (n_delayed > 0) {
                int kept = 0;
                for (int i = 0; i < n_delayed; i++) {
                    if (t >= delayed_hits[i].t) {
                        if (conv_uninterruptible <= 0.0) {
                            es_recharge_delay = p->es_delay_cfg;
                        }
                        apply_hit_damage(
                            delayed_hits[i].val, &es, &mana, &life, mom_frac,
                            0, 0, p->eternal_life, 0, chaos_es_mult
                        );
                    } else {
                        delayed_hits[kept++] = delayed_hits[i];
                    }
                }
                n_delayed = kept;
            }
            if (n_sdots > 0) {
                int kept = 0;
                double dot_tick = 0.0;
                for (int i = 0; i < n_sdots; i++) {
                    if (t <= stagger_dots[i].t) {
                        dot_tick += stagger_dots[i].val * dt;
                        stagger_dots[kept++] = stagger_dots[i];
                    }
                }
                n_sdots = kept;
                if (dot_tick > 0.0 && !(p->eternal_life && es > 0.0)) {
                    if (mom_frac > 0.0 && mana > 0.0) {
                        double want = dot_tick * mom_frac;
                        double mana_abs = (mana < want) ? mana : want;
                        mana -= mana_abs;
                        dot_tick -= mana_abs;
                    }
                    life -= dot_tick;
                }
            }
            if (life <= 0.0) {
                had_death = 1;
                out->attrition_deaths += 1;
                PORTAL_RESET();
                if (status != 0) break;
                continue;
            }

            /* Emergency life flask */
            if (!p->no_life_flask_recovery
                    && life < p->life_flask_at
                    && life_flask_timer <= 0.0
                    && life_flask_charges >= p->lf_cost) {
                life_flask_charges -= p->lf_cost;
                life_flask_timer = p->lf_duration;
                double cap_l = (max_life > life) ? max_life : life;
                double nl = life + p->life_flask_instant_amt;
                life = (cap_l < nl) ? cap_l : nl;
            }

            /* Incoming normal boss hit */
            if (has_script) {
                next_hit = INFINITY;
                next_slam = INFINITY;
                int able = (boss_hp > 0.0 && phase_stall <= 0.0 && boss_cc_timer <= 0.0) ? 1 : 0;
                if (able && active_t >= sstate.next_action) {
                    const ScriptActionC *act = script_choose_action(&sstate, sc, active_t, rng);
                    if (act != NULL) {
                        if (script_begin_action(&sstate, act, active_t, p->boss_interval_mult, rng) != 0) {
                            status = -1;
                            break;
                        }
                    }
                }
                if (able && sstate.n_landing > 0) {
                    int min_i = 0;
                    for (int li = 1; li < sstate.n_landing; li++) {
                        if (sstate.landing[li].land_t < sstate.landing[min_i].land_t) {
                            min_i = li;
                        }
                    }
                    if (sstate.landing[min_i].land_t <= active_t) {
                        sstate.cur_move = sstate.landing[min_i].move;
                        for (int li = min_i; li < sstate.n_landing - 1; li++) {
                            sstate.landing[li] = sstate.landing[li + 1];
                        }
                        sstate.n_landing--;
                        if (sstate.cur_move.heavy) {
                            next_slam = active_t;
                        } else {
                            next_hit = active_t;
                        }
                    }
                }
            }

            if (active_t >= next_hit && boss_hp > 0.0 && phase_stall <= 0.0 && boss_cc_timer <= 0.0) {
                next_hit = active_t + p->eff_boss_hit_interval * mt_uniform_impl(rng, 0.85, 1.15);
                double evade_p, deflect_p, state_taken;
                if (active_t < recent_until) {
                    evade_p = p->hit_evade;
                    deflect_p = p->hit_deflect;
                    state_taken = p->hit_taken;
                } else {
                    evade_p = p->calm_evade;
                    deflect_p = p->calm_deflect;
                    state_taken = p->calm_taken;
                }
                if (mt_random_impl(rng) > p->kite_avoid_p && mt_random_impl(rng) > evade_p) {
                    recent_until = active_t + 4.0;
                    double roll = has_script ? (sstate.cur_move.phys != 0.0 ? 0.0 : 0.5) : mt_random_impl(rng);
                    int is_phys_hit = (roll < 0.45) ? 1 : 0;
                    int is_ele_hit = (roll >= 0.45 && roll < 0.85) ? 1 : 0;
                    int is_chaos_hit = (roll >= 0.85) ? 1 : 0;
                    double eff_block_p = is_phys_hit ? p->block_p : p->spell_block_p;
                    double block_mult = 1.0;
                    if (eff_block_p > 0.0 && mt_random_impl(rng) < eff_block_p) {
                        block_mult = p->dmg_taken_on_block;
                    }
                    if (block_mult > 0.0) {
                        double raw_hit;
                        if (has_script) {
                            raw_hit = (sstate.cur_move.phys + sstate.cur_move.ele) * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.8, 1.2) * block_mult;
                        } else if (is_phys_hit) {
                            raw_hit = p->base_phys_hit * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.8, 1.2) * block_mult;
                        } else if (is_ele_hit) {
                            raw_hit = p->base_ele_hit * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.8, 1.2) * block_mult;
                        } else {
                            raw_hit = p->chaos_immune ? 0.0 : (p->base_chaos_hit * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.8, 1.2) * block_mult);
                        }
                        if (raw_hit > 0.0 && deflect_p > 0.0 && mt_random_impl(rng) < deflect_p) {
                            raw_hit *= p->deflect_mult;
                        }
                        double hit_dmg;
                        if (raw_hit <= 0.0) {
                            hit_dmg = 0.0;
                        } else if (has_script && sstate.cur_move.phys > 0.0 && sstate.cur_move.ele > 0.0) {
                            double scale = raw_hit / (sstate.cur_move.phys + sstate.cur_move.ele);
                            hit_dmg = mitigate_hit(&p->phys_taken, sstate.cur_move.phys * scale)
                                    + mitigate_hit(&p->ele_taken, sstate.cur_move.ele * scale);
                        } else if (is_phys_hit) {
                            hit_dmg = mitigate_hit(&p->phys_taken, raw_hit);
                        } else if (is_ele_hit) {
                            hit_dmg = mitigate_hit(&p->ele_taken, raw_hit);
                        } else {
                            hit_dmg = mitigate_hit(&p->chaos_taken, raw_hit);
                        }
                        hit_dmg *= state_taken;
                        if (hit_dmg > 0.0) {
                            if (conv_uninterruptible <= 0.0) {
                                es_recharge_delay = p->es_delay_cfg;
                            }
                            double life_loss = apply_hit_damage(
                                hit_dmg, &es, &mana, &life, mom_frac,
                                is_chaos_hit, p->chaos_immune, p->eternal_life,
                                p->normal_chaos_es, chaos_es_mult
                            );
                            if (has_script) {
                                corrupted_blood(&life, max_life, life_loss, &corrupted, sstate.cur_move.blood * hit_dmg);
                            }
                            if (life > 0.0 && p->stagger_echo_ratio > 0.0) {
                                if (p->stagger_is_dot && life_loss > 0.0) {
                                    if (n_sdots >= MAX_STAGGER_ITEMS) { status = -1; break; }
                                    stagger_dots[n_sdots].t = t + p->stagger_delay_s;
                                    stagger_dots[n_sdots].val = (life_loss * p->stagger_echo_ratio) / p->stagger_delay_s;
                                    n_sdots++;
                                } else if (!p->stagger_is_dot) {
                                    if (n_delayed >= MAX_STAGGER_ITEMS) { status = -1; break; }
                                    delayed_hits[n_delayed].t = t + p->stagger_delay_s;
                                    delayed_hits[n_delayed].val = hit_dmg * p->stagger_echo_ratio;
                                    n_delayed++;
                                }
                            }
                            if (life > 0.0 && p->has_ghost_dance && ghost_shrouds > 0 && max_es > 0.0) {
                                ghost_shrouds -= 1;
                                ghost_regen_timer = 4.0;
                            }
                        }
                        if (life <= 0.0) {
                            had_death = 1;
                            if (hit_dmg >= pool * 0.85) {
                                out->one_shot_deaths += 1;
                            } else {
                                out->attrition_deaths += 1;
                            }
                            PORTAL_RESET();
                            if (status != 0) break;
                        }
                    }
                }
            }

            /* Incoming telegraphed heavy slam */
            int arena_due = (boss_hp > 0.0 && sstate.arena_t >= sstate.arena_hit_at) ? 1 : 0;
            if (!dead && (arena_due || (active_t >= next_slam && boss_hp > 0.0 && phase_stall <= 0.0
                                        && boss_cc_timer <= 0.0))) {
                next_slam = active_t + p->eff_boss_slam_interval * mt_uniform_impl(rng, 0.90, 1.15);
                if (arena_due) {
                    sstate.arena_hit_at = INFINITY;
                    sstate.cur_move.phys = sstate.barrage.phys;
                    sstate.cur_move.ele = sstate.barrage.ele;
                    sstate.cur_move.blood = 0.0;
                    sstate.cur_move.sure = 0;
                    sstate.cur_move.heavy = 1;
                }
                /* Match exact Python short-circuit evaluation order:
                 * `not arena_due and active_t >= dodge_ready and rng.random() < slam_dodge_p and not (script and move.sure)` */
                int dodged = 0;
                if (!arena_due && active_t >= dodge_ready) {
                    if (mt_random_impl(rng) < p->slam_dodge_p && !(has_script && sstate.cur_move.sure)) {
                        dodged = 1;
                    }
                }
                if (dodged) {
                    if (p->has_blink) {
                        dodge_ready = active_t + p->blink_cooldown;
                    }
                    if (p->dodge_pause_s > dodge_pause_timer) {
                        dodge_pause_timer = p->dodge_pause_s;
                    }
                    if (p->has_uses) {
                        uclock.part *= 1.0 - uclock.lost;
                    }
                } else {
                    double deflect_p, state_taken;
                    if (active_t < recent_until) {
                        deflect_p = p->hit_deflect;
                        state_taken = p->hit_taken;
                    } else {
                        deflect_p = p->calm_deflect;
                        state_taken = p->calm_taken;
                    }
                    recent_until = active_t + 4.0;
                    double sroll = mt_random_impl(rng);
                    int is_phys_slam = (sroll < 0.45) ? 1 : 0;
                    int is_ele_slam = (sroll >= 0.45 && sroll < 0.85) ? 1 : 0;
                    int is_chaos_slam = (sroll >= 0.85) ? 1 : 0;
                    double raw_slam;
                    if (has_script) {
                        is_chaos_slam = 0;
                        raw_slam = (sstate.cur_move.phys + sstate.cur_move.ele) * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.8, 1.2);
                    } else if (is_phys_slam) {
                        raw_slam = p->slam_phys * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.85, 1.15);
                    } else if (is_ele_slam) {
                        raw_slam = p->slam_ele * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.85, 1.15);
                    } else {
                        raw_slam = p->chaos_immune ? 0.0 : (p->slam_chaos * p->enfeeble_boss_dmg_mult * mt_uniform_impl(rng, 0.85, 1.15));
                    }
                    if (raw_slam > 0.0 && deflect_p > 0.0 && mt_random_impl(rng) < deflect_p) {
                        raw_slam *= p->deflect_mult;
                    }
                    double slam_dmg;
                    if (raw_slam <= 0.0) {
                        slam_dmg = 0.0;
                    } else if (has_script) {
                        double scale = raw_slam / (sstate.cur_move.phys + sstate.cur_move.ele);
                        slam_dmg = mitigate_hit(&p->phys_taken, sstate.cur_move.phys * scale)
                                   + mitigate_hit(&p->ele_taken, sstate.cur_move.ele * scale);
                    } else if (is_phys_slam) {
                        slam_dmg = mitigate_hit(&p->phys_taken, raw_slam);
                    } else if (is_ele_slam) {
                        slam_dmg = mitigate_hit(&p->ele_taken, raw_slam);
                    } else {
                        slam_dmg = mitigate_hit(&p->chaos_taken, raw_slam);
                    }
                    slam_dmg *= state_taken;
                    if (slam_dmg > 0.0) {
                        if (conv_uninterruptible <= 0.0) {
                            es_recharge_delay = p->es_delay_cfg;
                        }
                        double slam_life_loss = apply_hit_damage(
                            slam_dmg, &es, &mana, &life, mom_frac,
                            is_chaos_slam, p->chaos_immune, p->eternal_life,
                            p->normal_chaos_es, chaos_es_mult
                        );
                        if (has_script) {
                            corrupted_blood(&life, max_life, slam_life_loss, &corrupted, sstate.cur_move.blood * slam_dmg);
                        }
                        if (life > 0.0 && p->stagger_echo_ratio > 0.0) {
                            if (p->stagger_is_dot && slam_life_loss > 0.0) {
                                if (n_sdots >= MAX_STAGGER_ITEMS) { status = -1; break; }
                                stagger_dots[n_sdots].t = t + p->stagger_delay_s;
                                stagger_dots[n_sdots].val = (slam_life_loss * p->stagger_echo_ratio) / p->stagger_delay_s;
                                n_sdots++;
                            } else if (!p->stagger_is_dot) {
                                if (n_delayed >= MAX_STAGGER_ITEMS) { status = -1; break; }
                                delayed_hits[n_delayed].t = t + p->stagger_delay_s;
                                delayed_hits[n_delayed].val = slam_dmg * p->stagger_echo_ratio;
                                n_delayed++;
                            }
                        }
                        if (life > 0.0 && p->has_ghost_dance && ghost_shrouds > 0 && max_es > 0.0) {
                            ghost_shrouds -= 1;
                            ghost_regen_timer = 4.0;
                        }
                    }
                    if (life <= 0.0) {
                        had_death = 1;
                        if (slam_dmg >= pool * 0.75) {
                            out->one_shot_deaths += 1;
                        } else {
                            out->attrition_deaths += 1;
                        }
                        PORTAL_RESET();
                        if (status != 0) break;
                    }
                }
            }
        } /* end tick loop */

        #undef PORTAL_RESET

        if (status != 0) break;

        if (!dead && !had_death) {
            out->survivals += 1;
        }
        if (boss_hp <= 0.0 && !dead) {
            out->kills += 1;
            if (!had_death) {
                out->first_attempt_kills += 1;
            }
            out->total_kill_ttk += t;
            out->total_elapsed_all += t + 6.0;
        } else {
            double mt_t = (t > 25.0) ? t : 25.0;
            out->total_elapsed_all += mt_t + 15.0;
        }

        out->elapsed_combat += t;
        double denom_t = (dt > t) ? dt : t;
        out->total_realized_dps += damage_dealt / denom_t;
        int denom_ticks = (active_ticks > 1) ? active_ticks : 1;
        out->total_mana_uptime += (double)mana_ok_ticks / (double)denom_ticks;
        double attempt_dmg = damage_dealt - attempt_from;
        double best_dmg = (best_attempt > attempt_dmg) ? best_attempt : attempt_dmg;
        double req = (p->damage_required > 1.0) ? p->damage_required : 1.0;
        double prog = best_dmg / req;
        if (prog > 1.0) prog = 1.0;
        out->total_dmg_progress += prog;

        if (p->stop_on_death && had_death) {
            break;
        }
    }

    if (heap_recent != NULL) free(heap_recent);
    return status;
}

/* =========================================================================
 * 4. Kernel C: Map Packs + Rares Loop (`map_run_packs_and_rares_c`)
 * ========================================================================= */

#define MAX_FRESH_BURNS 64
#define MAX_GL_PAIRS    64

typedef struct {
    int32_t count;
    int32_t magic;
    double gap;
    int32_t has_next;
    int32_t next_magic;
    int32_t next_count;
    int32_t _pad;
    double next_gap;
    double next_contact;
} MapPlanPackC;

typedef struct {
    int32_t count;
    int32_t magic;
    int32_t has_next;
    int32_t next_magic;
    int32_t next_count;
    int32_t next_gl_idx;
    double gap;
    double next_gap;
} SuitePackC;

typedef struct {
    /* Map & scenario geometry */
    int32_t eff_num_packs;
    int32_t mobs_per_pack;
    int32_t num_rares;
    int32_t has_map_plan;
    int32_t has_device;
    int32_t init_portals_left;
    int32_t init_ghost_shrouds;
    int32_t has_conv;

    double mob_hp;
    double rare_hp;
    double pack_hit;
    double rare_burst_hit;
    double boss_timeout_seconds;
    double eff_pack_dist;
    double move_mps;
    double travel_scale;
    double coverage;

    double sc_mspd;
    double sc_mdmg;
    double sc_rare_hp;
    double sc_rec;
    double sc_shock_p;
    double sc_ambush_p;
    double sc_ground_p;

    /* Player pools & recovery */
    double max_life;
    double max_es;
    double es_cap;
    double max_mana;
    double mom_frac;
    double chaos_es_mult;
    double stats_evasion;
    double stats_armour;
    double stats_speed;
    double stats_hits_per_use;
    double stats_mana_cost;
    double stats_clip_bonus;
    double stats_ailment_seconds;
    double stats_es_sacrifice_pct_on_cast;
    double stats_es_sacrifice_more;
    double stats_life_leech_rate;
    double stats_life_on_hit_rate;
    double stats_mana_leech_rate;

    /* Mitigation curves & hit avoidance */
    MitigationCurve phys_damage;
    MitigationCurve ele_damage;
    MitigationCurve chaos_damage;

    double calm_evade;
    double calm_deflect;
    double calm_taken;
    double hit_evade;
    double hit_deflect;
    double hit_taken;

    double block_p;
    double spell_block_p;
    double dmg_taken_on_block;
    double deflect_mult;

    /* Device modifiers */
    double pressure_mult;
    double crit_chance;
    double crit_mult;
    double break_armour;
    double ele_amp;
    double ele_extra;
    double phys_extra;
    double chaos_extra;
    double ele_res_mult;
    double chaos_res_mult;

    /* Pack combat & recovery */
    double eff_dps;
    double pack_curse_factor;
    double pack_base_dps;
    double pack_min_clear_s;
    double first_hit_s;
    double neutralize_rate;
    double cc_pack_frac;
    double eff_range_buf;
    double single_mob_raw;
    double use_setup_s;
    double pack_use_s;
    double pack_use_hit;
    int32_t pack_runs;
    int32_t pack_crit_rolls;
    double pack_crit_chance;
    double pack_crit_bonus;
    int32_t has_pack_fresh;
    int32_t n_pack_fresh_burns;
    double pack_fresh_hit_share;
    double pack_fresh_hit;
    double pack_fresh_burns[MAX_FRESH_BURNS];

    int32_t has_pack_burn;
    int32_t _pad0;
    double pack_burn_mean;
    double pack_burn_channel;

    double mana_drain_ps_map;
    double pack_upfront;
    double pack_life_drain;
    double pack_sacrifice;
    double pack_es_drain;
    int32_t pack_pays_es;
    int32_t uses_mana;

    double mana_regen;
    double mana_kill;
    double pack_mana_income;
    double passive_life_regen;
    double life_kill;
    double es_regen;
    double es_leech;
    double es_kill;
    double es_delay_cfg;
    double es_recharge_map_ps;
    double life_recharge_map_ps;
    double remnants_ps;

    /* Pack/rare running leech */
    int32_t pack_leech_runs;
    int32_t rare_leech_runs;
    double pack_leech_hit;
    double pack_leech_rate_life;
    double pack_leech_left_life;
    double pack_leech_rate_es;
    double pack_leech_left_es;
    double pack_leech_rate_mana;
    double pack_leech_left_mana;

    double rare_leech_rate_life;
    double rare_leech_left_life;
    double rare_leech_rate_es;
    double rare_leech_left_es;
    double rare_leech_rate_mana;
    double rare_leech_left_mana;

    /* Flasks */
    double flask_mult;
    double flask_gain_default;
    int32_t mana_charge_loss;
    int32_t life_charge_loss;

    double lf_capacity;
    double lf_cost;
    double lf_duration;
    double lf_gain;
    double lf_instant;
    double lf_regen;
    int32_t lf_lasts;
    double life_flask_total;

    double mf_capacity;
    double mf_cost;
    double mf_duration;
    double mf_gain;
    double mf_instant;
    double mf_regen;
    int32_t mf_lasts;
    double mana_flask_total;

    /* Rare combat & recovery */
    double rare_dps;
    double rare_drain;
    double rare_income;
    double rare_range_buffer;
    double rare_first_hit;
    double cc_rare_frac;
    double rare_dodge;
    double rare_pause;
    double rare_inc_dmg_mult;
    double rare_upfront;
    double rare_life_drain;
    double rare_es_drain;
    int32_t rare_pays_es;
    int32_t rare_crit_rolls;
    double rare_clip_bonus;
    double rare_use_s;
    double rare_ailment_seconds;
    double rare_crit_chance;
    double rare_crit_bonus;
    int32_t has_rare_fresh;
    int32_t n_rare_fresh_burns;
    double rare_fresh_hit_share;
    double rare_fresh_burns[MAX_FRESH_BURNS];

    int32_t has_rare_burn;
    int32_t _pad1;
    double rare_burn_mean;
    double rare_burn_channel;

    double rare_life_income;
    double rare_es_leech;
    double rare_mana_regen;
    double rare_life_leech_rate;
    double rare_life_on_kill;
    double rare_es_on_kill;
    double rare_mana_on_kill;

    /* Life leech overflow (pack & rare) */
    int32_t pack_ll_overflow;
    int32_t pack_has_paid_ov;
    double pack_paid_ov;
    double pack_ll_full_factor;

    int32_t rare_ll_overflow;
    int32_t rare_has_paid_ov;
    double rare_paid_ov;
    double rare_ll_full_factor;

    /* Convalescence */
    double conv_mana_cost;
    double conv_cast_rate;
    double conv_duration;
    double conv_cooldown;

    /* Stagger */
    int32_t has_stagger;
    int32_t stagger_is_dot;
    double prevented_ratio;
    double stagger_seconds;

    /* Flags */
    int32_t life_only;
    int32_t chaos_immune;
    int32_t normal_chaos_es;
    int32_t eternal_life;
    int32_t no_life_flask_recovery;
    int32_t has_ghost_dance;
    int32_t has_time_of_need;
    int32_t ghost_shroud_cap;
    double ghost_shroud_interval;
    int32_t ghost_timer_runs_at_cap;
    int32_t _pad_gd;

    /* Clip window / cycle parity (ABI v4) */
    double stats_clip_window;
    double stats_clip_cycle_s;
    double rare_clip_window;
    double rare_clip_cycle_s;

    /* ABI v5 extensions (Wave H/I parity) */
    double rare_sacrifice;
    double rare_es_sac_thresh;
    double rare_es_sac_div;
    int32_t conv_early_end_resumes_cd;
    int32_t flask_carry_fractions;
} MapRunParams;

typedef struct {
    double life;
    double es;
    double mana;
    double life_flask_charges;
    double mana_flask_charges;
    double es_recharge_delay;
    int32_t ghost_shrouds;
    int32_t map_portals_left;
    double ghost_shroud_timer;
    double ghost_regen_timer;
    double conv_cd_map;
    double conv_active;
    double ton_timer_map;

    double travel_t;
    double pack_t;
    double portal_penalty_t;
    int32_t dead;
    int32_t had_death;
    int32_t mana_starved_contacts;
    int32_t first_failure_code; /* 0=none, 1=pack, 2=ground, 3=rare, 4=boss_timeout */
} MapRunResult;

static inline double with_life_remnants(
    double life, double maximum, double rate, double seconds, double kills, double recovery
) {
    double a = rate * seconds;
    double b = 0.25 * kills;
    double picked = (a < b) ? a : b;
    double cap = 1.5 * maximum;
    if (life > cap) cap = life;
    double nl = life + 410.0 * recovery * picked;
    return (cap < nl) ? cap : nl;
}

static inline int pools_run_low(double es, double max_es, double life, double max_life) {
    double pos_l = (life > 0.0) ? life : 0.0;
    double clamped_l = (max_life < pos_l) ? max_life : pos_l;
    return (es + clamped_l < 0.45 * (max_es + max_life)) ? 1 : 0;
}

static inline double pack_attacks(double monsters, double melee_s, double ranged_s) {
    const double MONSTER_ATTACKS = 0.8 / 1.56;
    const double MELEE_SHARE = 0.64;
    return sqrt(8.0 * monsters) * MONSTER_ATTACKS * (MELEE_SHARE * melee_s + (1.0 - MELEE_SHARE) * ranged_s);
}

static inline double attackers_left(double first_hit, double seconds, double reaches) {
    if (reaches <= 1.0 || seconds <= first_hit) return 1.0;
    return 1.0 - (0.5 - 0.5 / reaches) * (1.0 - first_hit / seconds);
}

typedef struct {
    double life;
    double es;
    double mana;
    int ghost_shrouds;
    double ghost_shroud_timer;
    double ghost_regen_timer;
    double conv_cd_map;
    double conv_active;
    double conv_cd_pause_map;
    double es_recharge_delay;
    double ton_timer_map;
    double life_flask_charges;
    double mana_flask_charges;
    double owed;
    double stagger_rem[64];
    double stagger_rate[64];
    int stagger_n;
    double recent_until;
    double hit_clock;
    int dead;
    int had_death;
    int map_portals_left;
    double portal_penalty_t;
    int first_failure_code;
} MapLiveState;

static void map_apply_discrete_hit(
    const MapRunParams *p, MapLiveState *st, MTState *rng,
    double raw_base, int is_phys, int is_ele, int is_chaos, double shock_mult
) {
    double es_before = st->es;
    double mana_before = st->mana;
    double life_before = st->life;

    double evade_p, deflect_p, state_taken;
    if (st->hit_clock < st->recent_until) {
        evade_p = p->hit_evade;
        deflect_p = p->hit_deflect;
        state_taken = p->hit_taken;
    } else {
        evade_p = p->calm_evade;
        deflect_p = p->calm_deflect;
        state_taken = p->calm_taken;
    }
    if (mt_random_impl(rng) < evade_p) {
        return;
    }
    st->recent_until = st->hit_clock + 4.0;
    double blk_p = is_phys ? p->block_p : p->spell_block_p;
    double blk_m = (blk_p > 0.0 && mt_random_impl(rng) < blk_p) ? p->dmg_taken_on_block : 1.0;
    if (blk_m <= 0.0) {
        return;
    }
    double raw_h = raw_base * shock_mult * blk_m;
    if (p->has_device && mt_random_impl(rng) < p->crit_chance) {
        raw_h *= p->crit_mult;
    }
    if (!p->has_device && is_chaos && p->chaos_immune) {
        raw_h = 0.0;
    }
    if (raw_h <= 0.0) {
        return;
    }
    if (deflect_p > 0.0 && mt_random_impl(rng) < deflect_p) {
        raw_h *= p->deflect_mult;
    }
    const MitigationCurve *mc = is_phys ? &p->phys_damage : (is_ele ? &p->ele_damage : &p->chaos_damage);
    double mit_h = mitigate_hit(mc, raw_h) * state_taken;
    if (p->has_device) {
        if (is_phys && p->break_armour != 0.0) {
            mit_h *= 1.0 + p->break_armour / (p->stats_armour + 10.0 * raw_h);
        }
        if (is_ele) {
            mit_h *= p->ele_amp;
        }
        double base_chaos = (is_chaos && !p->chaos_immune) ? mit_h : 0.0;
        if (is_chaos) {
            mit_h = 0.0;
        }
        mit_h += raw_h * (is_phys ? p->phys_extra : p->ele_extra);
        double chaos_part = base_chaos + raw_h * p->chaos_extra * p->chaos_res_mult;
        if (chaos_part > 0.0) {
            st->es_recharge_delay = p->es_delay_cfg;
        }
        if (chaos_part > 0.0 && p->life_only) {
            st->life -= chaos_part;
        } else if (chaos_part > 0.0) {
            apply_hit_damage(
                chaos_part, &st->es, &st->mana, &st->life, p->mom_frac,
                1, p->chaos_immune, p->eternal_life, p->normal_chaos_es, p->chaos_es_mult
            );
        }
    }
    if (mit_h > 0.0) {
        if (p->life_only) {
            st->life -= mit_h;
            st->es_recharge_delay = p->es_delay_cfg;
        } else {
            st->es_recharge_delay = p->es_delay_cfg;
            apply_hit_damage(
                mit_h, &st->es, &st->mana, &st->life, p->mom_frac,
                (is_chaos && !p->has_device) ? 1 : 0, p->chaos_immune,
                p->eternal_life, p->normal_chaos_es, p->chaos_es_mult
            );
            if (st->life > 0.0 && p->has_ghost_dance && st->ghost_shrouds > 0 && p->max_es > 0.0) {
                st->ghost_shrouds -= 1;
                st->ghost_regen_timer = 4.0;
            }
        }
    }

    if (p->has_stagger) {
        double lost = life_before - st->life;
        if (!p->stagger_is_dot) {
            lost += (es_before - st->es) + (mana_before - st->mana);
        }
        if (lost > 0.0 && st->life > 0.0) {
            double amt = lost * p->prevented_ratio;
            double rate = amt / p->stagger_seconds;
            if (st->stagger_n < 64) {
                st->stagger_rem[st->stagger_n] = p->stagger_seconds;
                st->stagger_rate[st->stagger_n] = rate;
                st->stagger_n++;
            } else {
                st->stagger_rate[63] += amt / st->stagger_rem[63];
            }
            st->owed += amt;
        }
    }
}

static inline void map_pay_prevented(const MapRunParams *p, MapLiveState *st, double seconds) {
    double due = 0.0;
    int kept_n = 0;
    double rem_total = 0.0;
    for (int si = 0; si < st->stagger_n; si++) {
        double r = st->stagger_rem[si];
        double rt = st->stagger_rate[si];
        double take = (seconds < r) ? seconds : r;
        due += rt * take;
        double rem = r - take;
        if (rem > 1e-9) {
            st->stagger_rem[kept_n] = rem;
            st->stagger_rate[kept_n] = rt;
            kept_n++;
            rem_total += rt * rem;
        }
    }
    st->stagger_n = kept_n;
    st->owed = (kept_n > 0) ? rem_total : 0.0;
    if (p->stagger_is_dot && p->eternal_life && st->es > 0.0) {
        return;
    }
    double kept = p->stagger_is_dot ? 0.0 : st->es;
    double energy = p->stagger_is_dot ? st->es : 0.0;
    apply_hit_damage(
        due, &kept, &st->mana, &st->life, p->mom_frac,
        0, 0, p->eternal_life, 0, p->chaos_es_mult
    );
    st->es = kept + energy;
}

static inline int map_needs_rest(const MapRunParams *p, const MapLiveState *st) {
    return (p->es_recharge_map_ps > 0.0 && st->es < p->max_es
            && p->max_es >= p->max_life * 0.8
            && pools_run_low(st->es, p->max_es, st->life, p->max_life)) ? 1 : 0;
}

static inline int map_handle_death(const MapRunParams *p, MapLiveState *st, int cause_code) {
    if (!st->had_death) {
        st->first_failure_code = cause_code;
    }
    st->had_death = 1;
    st->owed = 0.0;
    st->stagger_n = 0;
    if (st->map_portals_left > 0) {
        st->map_portals_left -= 1;
        st->portal_penalty_t += 12.0;
        st->life = p->max_life;
        st->es = p->max_es;
        st->mana = p->max_mana;
        st->life_flask_charges = p->no_life_flask_recovery ? 0.0 : p->lf_capacity;
        st->mana_flask_charges = p->mf_capacity;
        st->es_recharge_delay = 0.0;
        st->ghost_shrouds = p->init_ghost_shrouds;
        st->ghost_shroud_timer = 0.0;
        st->ghost_regen_timer = 0.0;
        st->conv_active = 0.0;
        st->conv_cd_pause_map = 0.0;
        return 1;
    }
    st->dead = 1;
    return 0;
}

static inline double running_leech_after_pack(
    int runs, double rate, double left, double step_travel, double use_setup_s, int uses
) {
    if (!runs || left <= 0.0) return 0.0;
    if (use_setup_s == 0.0) {
        double g = (left < step_travel) ? left : step_travel;
        return rate * g;
    }
    PyFloatSum fs;
    py_fsum_init(&fs);
    double g0 = step_travel + use_setup_s;
    py_fsum_add(&fs, (left < g0) ? left : g0);
    double m = (left < use_setup_s) ? left : use_setup_s;
    for (int i = 0; i < uses - 1; i++) {
        py_fsum_add(&fs, m);
    }
    return rate * py_fsum_result(&fs);
}

static inline double running_leech_after_one(int runs, double rate, double left, double gap) {
    if (!runs || left <= 0.0) return 0.0;
    double g = (left < gap) ? left : gap;
    return rate * g;
}

static void map_advance_rare(
    const MapRunParams *p, MapLiveState *st, double until,
    double *elapsed, double pause_until, double attack_fraction,
    double extra_life_ps, double net_mana, double *flask_left
) {
    double dt = until - *elapsed;
    double rem_pause = pause_until - *elapsed;
    if (rem_pause < 0.0) rem_pause = 0.0;
    double resting = (dt < rem_pause) ? dt : rem_pause;
    double attacking = dt - resting;
    *elapsed = until;

    if (p->rare_es_drain > 0.0 && attacking > 0.0 && p->max_es > 0.0) {
        st->es -= p->rare_es_drain * attacking * attack_fraction;
        if (st->es < 0.0) st->es = 0.0;
        if (p->rare_pays_es) {
            if (p->es_delay_cfg > st->es_recharge_delay) {
                st->es_recharge_delay = p->es_delay_cfg;
            }
        }
    }
    double recharge_s = dt - st->es_recharge_delay;
    if (recharge_s < 0.0) recharge_s = 0.0;
    st->es_recharge_delay -= dt;
    if (st->es_recharge_delay < 0.0) st->es_recharge_delay = 0.0;

    double cd_step = dt - st->conv_cd_pause_map;
    if (cd_step > 0.0) {
        st->conv_cd_map -= cd_step;
        if (st->conv_cd_map < 0.0) st->conv_cd_map = 0.0;
    }
    st->conv_cd_pause_map -= dt;
    if (st->conv_cd_pause_map < 0.0) st->conv_cd_pause_map = 0.0;
    st->conv_active -= dt;
    if (st->conv_active < 0.0) st->conv_active = 0.0;

    if (p->has_ghost_dance) {
        double gd_int = (p->ghost_shroud_interval > 0.0) ? p->ghost_shroud_interval : 10.1;
        int gd_cap = (p->ghost_shroud_cap > 0) ? p->ghost_shroud_cap : 3;
        if (st->ghost_shrouds < gd_cap) {
            st->ghost_shroud_timer += dt;
            while (st->ghost_shroud_timer >= gd_int) {
                st->ghost_shroud_timer -= gd_int;
                if (st->ghost_shrouds < gd_cap) {
                    st->ghost_shrouds += 1;
                    if (st->ghost_shrouds >= gd_cap && !p->ghost_timer_runs_at_cap) {
                        st->ghost_shroud_timer = 0.0;
                        break;
                    }
                }
            }
        } else if (p->ghost_timer_runs_at_cap) {
            st->ghost_shroud_timer += dt;
            while (st->ghost_shroud_timer >= gd_int) {
                st->ghost_shroud_timer -= gd_int;
            }
        }
    }

    if (!p->chaos_immune) {
        double life_gain = p->rare_life_income * attacking * attack_fraction;
        life_gain += p->life_recharge_map_ps * recharge_s;
        double inst_gain = 0.0;
        if (!p->no_life_flask_recovery) {
            life_gain += p->passive_life_regen * dt;
            if (p->has_time_of_need) {
                st->ton_timer_map += dt;
                while (st->ton_timer_map >= 8.1) {
                    st->ton_timer_map -= 8.1;
                    life_gain += 628.0;
                }
            }
            if (st->life < p->max_life * 0.65 && st->life_flask_charges >= p->lf_cost && *flask_left <= 0.0) {
                st->life_flask_charges -= p->lf_cost;
                *flask_left = p->lf_duration;
                inst_gain += p->life_flask_total * p->lf_instant;
            }
            double fstep = (dt < *flask_left) ? dt : *flask_left;
            life_gain += p->life_flask_total * (1.0 - p->lf_instant) * fstep / p->lf_duration;
            *flask_left -= dt;
            if (*flask_left < 0.0) *flask_left = 0.0;
        }
        double nl = recover_life(
            st->life, p->max_life,
            inst_gain + life_gain * p->sc_rec - extra_life_ps * attacking,
            p->rare_life_leech_rate * attacking * attack_fraction * p->sc_rec,
            p->rare_ll_overflow, p->rare_has_paid_ov, p->rare_paid_ov, p->rare_ll_full_factor
        );
        st->life = (nl > 1.0) ? nl : 1.0;
        if (st->life >= p->max_life && !p->lf_lasts) {
            *flask_left = 0.0;
        }
    }

    if (p->max_es > 0.0) {
        double es_gain = p->es_regen * dt + p->rare_es_leech * attacking * attack_fraction;
        double gstep = (dt < st->ghost_regen_timer) ? dt : st->ghost_regen_timer;
        es_gain += p->stats_evasion * 0.02 * gstep;
        st->ghost_regen_timer -= dt;
        if (st->ghost_regen_timer < 0.0) st->ghost_regen_timer = 0.0;
        double ne = st->es + (es_gain + p->es_recharge_map_ps * recharge_s) * p->sc_rec;
        st->es = (p->es_cap < ne) ? p->es_cap : ne;
        if (st->es >= p->es_cap) {
            st->conv_active = 0.0;
            if (p->conv_early_end_resumes_cd) {
                st->conv_cd_pause_map = 0.0;
            }
        }
    }

    if (p->max_mana > 0.0) {
        double nm = st->mana + net_mana * attacking + p->rare_mana_regen * resting;
        if (nm < 0.0) nm = 0.0;
        st->mana = (p->max_mana < nm) ? p->max_mana : nm;
    }

    if (st->owed > 0.0) {
        map_pay_prevented(p, st, dt);
    }
}

static int32_t map_run_packs_and_rares_impl(
    const MapRunParams *p,
    const MapPlanPackC *plan_packs,
    const SuitePackC *suite_packs,
    int32_t n_plan_packs,
    const double *next_contact_base,
    double sc_range_comp,
    MTState *rng,
    MapRunResult *out
) {
    const double MAGIC_LIFE = 2.48;
    const double PHYSICAL_SHARE = 0.85;
    const double ELEMENTAL_SHARE = 0.13;
    const double ELEMENTAL_HIT = 1.84;
    const double FLASK_NORMAL = 0.5;
    const double FLASK_MAGIC = 2.0;
    const double FLASK_RARE = 10.0;

    MapLiveState st;
    st.life = p->max_life;
    st.es = p->max_es;
    st.mana = p->max_mana;
    st.ghost_shrouds = p->init_ghost_shrouds;
    st.ghost_shroud_timer = 0.0;
    st.ghost_regen_timer = 0.0;
    st.conv_cd_map = 0.0;
    st.conv_active = 0.0;
    st.conv_cd_pause_map = 0.0;
    st.es_recharge_delay = 0.0;
    st.ton_timer_map = 0.0;
    st.life_flask_charges = p->no_life_flask_recovery ? 0.0 : p->lf_capacity;
    st.mana_flask_charges = p->mf_capacity;
    st.owed = 0.0;
    st.stagger_n = 0;
    st.recent_until = -INFINITY;
    st.hit_clock = 0.0;
    st.dead = 0;
    st.had_death = 0;
    st.map_portals_left = p->init_portals_left;
    st.portal_penalty_t = 0.0;
    st.first_failure_code = 0;

    double step_travel = p->eff_pack_dist / p->move_mps;
    double travel_t = 0.0;
    double pack_t = 0.0;
    double carry = 0.0;
    int mobs = p->mobs_per_pack;
    double pressure = 1.0;
    double flask_gain = p->flask_gain_default;
    int mana_starved = 0;

    /* 2. Pack clearing */
    for (int idx = 0; idx < p->eff_num_packs; idx++) {
        double quality = 1.0;
        double contact = 0.0;
        int has_next_pack = 0;
        int next_pack_magic = 0;
        int next_pack_count = 0;
        if (p->has_map_plan) {
            if (idx >= n_plan_packs) return -1;
            if (suite_packs != NULL) {
                const SuitePackC *sq = &suite_packs[idx];
                mobs = sq->count;
                step_travel = p->eff_pack_dist * sq->gap / p->travel_scale;
                quality = sq->magic ? MAGIC_LIFE : 1.0;
                flask_gain = p->flask_mult * (sq->magic ? FLASK_MAGIC : FLASK_NORMAL);
                pressure = sq->magic ? 1.25 : 1.0;
                pressure *= p->pressure_mult;
                if (sq->has_next) {
                    has_next_pack = 1;
                    next_pack_magic = sq->next_magic;
                    next_pack_count = sq->next_count;
                    contact = next_contact_base[sq->next_gl_idx] * sc_range_comp;
                    double proximity = (7.0 - sq->next_gap) / 7.0;
                    double mval = (contact > proximity) ? contact : proximity;
                    pressure += 0.5 * mval * (double)sq->next_count / 8.0;
                }
            } else {
                const MapPlanPackC *q = &plan_packs[idx];
                mobs = q->count;
                step_travel = p->eff_pack_dist * q->gap / p->travel_scale;
                quality = q->magic ? MAGIC_LIFE : 1.0;
                flask_gain = p->flask_mult * (q->magic ? FLASK_MAGIC : FLASK_NORMAL);
                pressure = q->magic ? 1.25 : 1.0;
                pressure *= p->pressure_mult;
                if (q->has_next) {
                    has_next_pack = 1;
                    next_pack_magic = q->next_magic;
                    next_pack_count = q->next_count;
                    contact = q->next_contact;
                    double proximity = (7.0 - q->next_gap) / 7.0;
                    double mval = (contact > proximity) ? contact : proximity;
                    pressure += 0.5 * mval * (double)q->next_count / 8.0;
                }
            }
        }
        travel_t += step_travel;
        double cov_eff = ((double)mobs < p->coverage) ? (double)mobs : p->coverage;
        double effective_pack_dps = p->pack_base_dps * cov_eff;
        if (p->pack_sacrifice > 0.0 && st.es < p->max_es * p->stats_es_sacrifice_pct_on_cast / 100.0) {
            effective_pack_dps /= 1.0 + p->stats_es_sacrifice_more / 100.0;
        }
        double pack_hp = p->mob_hp * (double)mobs * quality * (0.85 + (1.15 - 0.85) * mt_random_impl(rng)) - carry;
        if (pack_hp < 0.0) pack_hp = 0.0;
        carry = 0.0;

        double clear_s = cold_clip(pack_hp / effective_pack_dps, step_travel, p->stats_clip_bonus,
                                   p->stats_clip_window, p->stats_clip_cycle_s);
        if (p->has_pack_burn) {
            clear_s = burn_fresh_target(clear_s, p->pack_burn_mean, p->pack_burn_channel);
        }
        double est_clear = (clear_s > p->pack_min_clear_s) ? clear_s : p->pack_min_clear_s;
        int has_attack_s = 0;
        double attack_s = 0.0;
        if (p->has_pack_fresh) {
            if (hit_and_burn_impl(
                    p->pack_min_clear_s, p->pack_use_s, pack_hp / (double)mobs,
                    p->pack_fresh_hit, p->pack_fresh_burns, p->n_pack_fresh_burns,
                    p->stats_ailment_seconds, (double)mobs / p->coverage,
                    est_clear * p->pack_fresh_hit_share,
                    p->pack_crit_chance, p->pack_crit_bonus, p->pack_crit_rolls,
                    &est_clear, &attack_s
                ) != 0) {
                return -1;
            }
            has_attack_s = 1;
        } else if (p->pack_use_s != 0.0) {
            double whole = whole_uses_impl(
                p->pack_min_clear_s, p->pack_use_s, pack_hp / (double)mobs,
                p->pack_use_hit, (double)mobs / p->coverage, p->pack_runs,
                p->pack_crit_chance, p->pack_crit_bonus, p->pack_crit_rolls
            );
            if (isnan(whole)) return -1;
            if (whole > est_clear) est_clear = whole;
        }
        if (!has_attack_s) {
            attack_s = est_clear;
        }
        int uses = 0;
        if (p->use_setup_s != 0.0) {
            double strikes = (attack_s - p->pack_min_clear_s) * p->stats_speed + 1.0;
            uses = (int)ceil(strikes / p->stats_hits_per_use - 1e-6);
            if (uses < 1) uses = 1;
            est_clear += (double)uses * p->use_setup_s;
        }

        double leeched = 1.0;
        if (p->pack_leech_hit > 0.0) {
            double share = (pack_hp / (double)mobs) / p->pack_leech_hit;
            leeched = (share < 1.0) ? share : 1.0;
        }

        double t_clear = est_clear;
        if (p->uses_mana) {
            double mana_need = (p->use_setup_s != 0.0) ? ((double)uses * p->stats_mana_cost) : (p->mana_drain_ps_map * attack_s);
            double mana_avail = st.mana + (p->pack_mana_income - (1.0 - leeched) * p->stats_mana_leech_rate) * est_clear;
            if (mana_need > mana_avail && st.mana_flask_charges >= p->mf_cost) {
                st.mana_flask_charges -= p->mf_cost;
                mana_avail += p->mana_flask_total * flask_fraction(p->mf_instant, p->mf_duration, est_clear + step_travel);
            }
            if (mana_need > mana_avail + 1e-6) {
                mana_starved += 1;
                double denom_n = (mana_need > 1e-6) ? mana_need : 1e-6;
                double throttle = mana_avail / denom_n;
                if (throttle < 0.28) throttle = 0.28;
                t_clear = est_clear / throttle;
                st.mana = 0.0;
            } else {
                double rem_m = mana_avail - mana_need;
                if (rem_m < 0.0) rem_m = 0.0;
                st.mana = (p->max_mana < rem_m) ? p->max_mana : rem_m;
            }
        }

        if (t_clear > p->boss_timeout_seconds) {
            st.dead = 1;
            if (!st.had_death) st.first_failure_code = 4;
            pack_t += p->boss_timeout_seconds;
            break;
        }

        if (contact != 0.0 && has_next_pack) {
            double nxt_hp_cap = p->mob_hp * (next_pack_magic ? (MAGIC_LIFE * 0.85) : 0.85);
            double dealt_cap = attack_s * p->eff_dps * p->pack_curse_factor;
            double mn = (nxt_hp_cap < dealt_cap) ? nxt_hp_cap : dealt_cap;
            carry = contact * (double)next_pack_count * mn;
        }

        if (p->pack_upfront != 0.0 || st.life < 1.0) {
            double nl = st.life - p->pack_upfront;
            st.life = (nl > 1.0) ? nl : 1.0;
        }
        double extra_spend = 0.0;
        if (p->pack_life_drain != 0.0) {
            extra_spend = p->pack_life_drain * attack_s - p->pack_upfront;
            if (extra_spend < 0.0) extra_spend = 0.0;
        }
        if (p->use_setup_s != 0.0) {
            extra_spend = (double)(uses - 1) * p->pack_upfront;
        }
        pack_t += t_clear;
        double shock_m = (p->sc_shock_p > 0.0 && mt_random_impl(rng) < p->sc_shock_p) ? 1.20 : 1.0;

        double cc_active_p = (mt_random_impl(rng) < 0.14) ? 0.0 : p->cc_pack_frac;
        double neutralize_s = p->first_hit_s + p->neutralize_rate * t_clear;
        double tail = (t_clear > neutralize_s) ? (t_clear - neutralize_s) : 0.0;
        double melee_start = ((t_clear < neutralize_s) ? t_clear : neutralize_s) - p->eff_range_buf;
        double ranged_start = neutralize_s * 0.75;
        if (ranged_start > t_clear) ranged_start = t_clear;
        double closing = (neutralize_s > p->eff_range_buf) ? neutralize_s : p->eff_range_buf;
        double melee_tail = (t_clear > closing) ? (t_clear - closing) : 0.0;
        double melee_win = ((melee_start > 0.0) ? melee_start : 0.0) + melee_tail * (1.0 - cc_active_p);
        double ranged_win = ((ranged_start > 0.0) ? ranged_start : 0.0) + tail * (1.0 - cc_active_p * 0.85);

        double exp_hits = pack_attacks((double)mobs, melee_win, ranged_win) * p->sc_mspd * pressure;
        if ((double)mobs > p->coverage) {
            exp_hits *= attackers_left(p->first_hit_s, t_clear, (double)mobs / p->coverage);
        }
        int n_hits = (int)exp_hits;
        if (mt_random_impl(rng) < exp_hits - (double)n_hits) n_hits += 1;
        if (mt_random_impl(rng) < 0.055) n_hits += 1;
        if (mt_random_impl(rng) < p->sc_ambush_p) {
            n_hits += 1 + ((mt_random_impl(rng) < 0.35) ? 1 : 0);
        }
        if (n_hits > 9) n_hits = 9;

        double before = t_clear / (double)(n_hits + 1);
        if (before > st.es_recharge_delay && !p->pack_pays_es) {
            double gain_s = (before - st.es_recharge_delay) * p->sc_rec;
            double ne = st.es + p->es_recharge_map_ps * gain_s;
            st.es = (p->es_cap < ne) ? p->es_cap : ne;
            if (p->life_recharge_map_ps > 0.0 && !p->chaos_immune) {
                double nl = st.life + p->life_recharge_map_ps * gain_s;
                double capped = (p->max_life < nl) ? p->max_life : nl;
                if (capped > st.life) st.life = capped;
            }
        }
        double waiting = (st.es_recharge_delay > before) ? (st.es_recharge_delay - before) : 0.0;
        st.es_recharge_delay = -1.0;
        for (int h = 0; h < n_hits; h++) {
            st.hit_clock = travel_t + pack_t - t_clear + before * (double)(h + 1);
            double hroll = mt_random_impl(rng);
            int is_p = (hroll < PHYSICAL_SHARE) ? 1 : 0;
            int is_e = (hroll >= PHYSICAL_SHARE && hroll < PHYSICAL_SHARE + ELEMENTAL_SHARE) ? 1 : 0;
            int is_c = (hroll >= PHYSICAL_SHARE + ELEMENTAL_SHARE) ? 1 : 0;
            double raw_h = p->single_mob_raw * (is_e ? ELEMENTAL_HIT : 1.0) * (0.75 + (1.30 - 0.75) * mt_random_impl(rng));
            map_apply_discrete_hit(p, &st, rng, raw_h, is_p, is_e, is_c, shock_m);
            if (st.life <= 0.0) {
                if (!map_handle_death(p, &st, 1)) {
                    break;
                }
            }
        }
        if (st.dead) break;

        double quiet = before;
        if (st.es_recharge_delay < 0.0) {
            st.es_recharge_delay = waiting;
            quiet = t_clear - before;
        }

        if (mt_random_impl(rng) < p->sc_ground_p) {
            double g_raw = (p->pack_hit * 1.2) * p->sc_mdmg * shock_m * (0.65 * p->ele_res_mult + 0.35 * p->chaos_res_mult) * 1.35;
            if (g_raw > 0.0) {
                st.es_recharge_delay = p->es_delay_cfg;
                quiet = 0.0;
                apply_hit_damage(
                    g_raw, &st.es, &st.mana, &st.life, p->mom_frac,
                    0, p->chaos_immune, p->eternal_life, 0, p->chaos_es_mult
                );
                if (st.life <= 0.0) {
                    if (!map_handle_death(p, &st, 2)) {
                        break;
                    }
                }
            }
        }
        if (st.dead) break;

        if (p->pack_es_drain > 0.0 && p->max_es > 0.0) {
            st.es -= p->pack_es_drain * attack_s;
            if (st.es < 0.0) st.es = 0.0;
            if (p->pack_pays_es) {
                st.es_recharge_delay = p->es_delay_cfg;
                quiet = 0.0;
            }
        }

        double dt_step = t_clear + step_travel;
        if (p->uses_mana) {
            if (st.mana_flask_charges < p->mf_capacity || p->mana_charge_loss) {
                double m_inc = p->mf_gain * (double)mobs * flask_gain;
                if (!p->flask_carry_fractions) m_inc = floor(m_inc);
                double nmc = st.mana_flask_charges + m_inc + p->mf_regen * dt_step;
                st.mana_flask_charges = (p->mf_capacity < nmc) ? p->mf_capacity : nmc;
            }
            if (st.mana < p->max_mana) {
                double mana_gain = p->mana_regen * step_travel + p->mana_kill * (double)mobs
                    + leeched * running_leech_after_pack(
                        p->pack_leech_runs, p->pack_leech_rate_mana, p->pack_leech_left_mana,
                        step_travel, p->use_setup_s, uses
                    );
                double nm = st.mana + mana_gain;
                st.mana = (p->max_mana < nm) ? p->max_mana : nm;
            }
        }
        if (p->has_ghost_dance) {
            double gd_int = (p->ghost_shroud_interval > 0.0) ? p->ghost_shroud_interval : 10.1;
            int gd_cap = (p->ghost_shroud_cap > 0) ? p->ghost_shroud_cap : 3;
            if (st.ghost_shrouds < gd_cap) {
                st.ghost_shroud_timer += dt_step;
                while (st.ghost_shroud_timer >= gd_int) {
                    st.ghost_shroud_timer -= gd_int;
                    if (st.ghost_shrouds < gd_cap) {
                        st.ghost_shrouds += 1;
                        if (st.ghost_shrouds >= gd_cap && !p->ghost_timer_runs_at_cap) {
                            st.ghost_shroud_timer = 0.0;
                            break;
                        }
                    }
                }
            } else if (p->ghost_timer_runs_at_cap) {
                st.ghost_shroud_timer += dt_step;
                while (st.ghost_shroud_timer >= gd_int) {
                    st.ghost_shroud_timer -= gd_int;
                }
            }
        }
        if (p->has_time_of_need && !p->no_life_flask_recovery) {
            st.ton_timer_map += dt_step;
            while (st.ton_timer_map >= 8.1) {
                st.ton_timer_map -= 8.1;
                double cap_l = (p->max_life > st.life) ? p->max_life : st.life;
                double nl = st.life + 628.0 * p->sc_rec;
                st.life = (cap_l < nl) ? cap_l : nl;
            }
        }
        double cd_w = dt_step - st.conv_cd_pause_map;
        if (cd_w > 0.0 && st.conv_cd_map > 0.0) {
            st.conv_cd_map -= cd_w;
            if (st.conv_cd_map < 0.0) st.conv_cd_map = 0.0;
        }
        if (st.conv_cd_pause_map > 0.0) {
            st.conv_cd_pause_map -= dt_step;
            if (st.conv_cd_pause_map < 0.0) st.conv_cd_pause_map = 0.0;
        }
        if (st.conv_active > 0.0) {
            st.conv_active -= dt_step;
            if (st.conv_active < 0.0) st.conv_active = 0.0;
        }

        double rech_win_step = quiet + step_travel - st.es_recharge_delay;
        if (rech_win_step < 0.0) rech_win_step = 0.0;
        st.es_recharge_delay = st.es_recharge_delay - quiet - step_travel;
        if (st.es_recharge_delay < 0.0) st.es_recharge_delay = 0.0;

        if (!p->chaos_immune) {
            double life_leech = leeched * (
                p->stats_life_leech_rate * attack_s
                + running_leech_after_pack(
                    p->pack_leech_runs, p->pack_leech_rate_life, p->pack_leech_left_life,
                    step_travel, p->use_setup_s, uses
                )
            );
            double life_gain = (
                p->passive_life_regen * (t_clear + step_travel * 0.65)
                + p->stats_life_on_hit_rate * attack_s + life_leech
                + p->life_kill * (double)mobs
                + p->life_recharge_map_ps * rech_win_step
            ) * p->sc_rec;
            double nl = recover_life(
                st.life, p->max_life, life_gain - extra_spend, life_leech * p->sc_rec,
                p->pack_ll_overflow, p->pack_has_paid_ov, p->pack_paid_ov, p->pack_ll_full_factor
            );
            st.life = (nl > 1.0) ? nl : 1.0;
            if (p->remnants_ps != 0.0) {
                st.life = with_life_remnants(st.life, p->max_life, p->remnants_ps, dt_step, (double)mobs, p->sc_rec);
            }
            if (!p->no_life_flask_recovery) {
                if (st.life_flask_charges < p->lf_capacity || p->life_charge_loss) {
                    double l_inc = p->lf_gain * (double)mobs * flask_gain;
                    if (!p->flask_carry_fractions) l_inc = floor(l_inc);
                    double nlc = st.life_flask_charges + l_inc + p->lf_regen * dt_step;
                    st.life_flask_charges = (p->lf_capacity < nlc) ? p->lf_capacity : nlc;
                }
                if (st.life < p->max_life * 0.65 && st.life_flask_charges >= p->lf_cost) {
                    st.life_flask_charges -= p->lf_cost;
                    double cap_l = (p->max_life > st.life) ? p->max_life : st.life;
                    double grad_f = (dt_step < p->lf_duration) ? (dt_step / p->lf_duration) : 1.0;
                    double lf_heal = p->life_flask_total * p->lf_instant + p->life_flask_total * (1.0 - p->lf_instant) * grad_f * p->sc_rec;
                    double fheal = st.life + lf_heal;
                    st.life = (cap_l < fheal) ? cap_l : fheal;
                }
            }
            if (st.life < p->max_life * 0.40 && p->life_recharge_map_ps > 0.0) {
                double stall_l = ((st.es_recharge_delay > 0.0) ? st.es_recharge_delay : 0.0) + 1.0;
                travel_t += stall_l;
                st.es_recharge_delay = 0.0;
                double cap_l = (p->max_life > st.life) ? p->max_life : st.life;
                double rl = st.life + p->life_recharge_map_ps * p->sc_rec * 1.0;
                st.life = (cap_l < rl) ? cap_l : rl;
            }
        }

        if (p->max_es > 0.0) {
            double gstep = (dt_step < st.ghost_regen_timer) ? dt_step : st.ghost_regen_timer;
            double es_gain = (
                p->stats_evasion * 0.02 * gstep
                + p->es_regen * dt_step
                + leeched * (
                    p->es_leech * attack_s
                    + running_leech_after_pack(
                        p->pack_leech_runs, p->pack_leech_rate_es, p->pack_leech_left_es,
                        step_travel, p->use_setup_s, uses
                    )
                )
                + p->es_kill * (double)mobs
                + p->es_recharge_map_ps * rech_win_step
            ) * p->sc_rec;
            double ne = st.es + es_gain;
            st.es = (p->es_cap < ne) ? p->es_cap : ne;
            st.ghost_regen_timer -= dt_step;
            if (st.ghost_regen_timer < 0.0) st.ghost_regen_timer = 0.0;
            if (map_needs_rest(p, &st)) {
                double stall_es = ((st.es_recharge_delay > 0.0) ? st.es_recharge_delay : 0.0) + 2.2;
                travel_t += stall_es;
                st.es_recharge_delay = 0.0;
                double ne2 = st.es + p->es_recharge_map_ps * p->sc_rec * 2.2;
                st.es = (p->es_cap < ne2) ? p->es_cap : ne2;
            }
        }

        if (st.owed > 0.0) {
            map_pay_prevented(p, &st, dt_step);
            if (st.life <= 0.0 && !map_handle_death(p, &st, 1)) {
                break;
            }
        }
    }

    /* 3. Rare monsters */
    if (!st.dead) {
        int denom_packs = (p->eff_num_packs > 1) ? p->eff_num_packs : 1;
        for (int r_idx = 0; r_idx < p->num_rares; r_idx++) {
            double r_hp = p->rare_hp * p->sc_rare_hp * mt_uniform_impl(rng, 0.85, 1.25);
            double eff_rare_dps = p->rare_dps;
            if (p->rare_sacrifice > 0.0 && p->rare_es_sac_div > 1.0 && st.es < p->rare_es_sac_thresh) {
                eff_rare_dps = eff_rare_dps / p->rare_es_sac_div;
                if (eff_rare_dps < 1.0) eff_rare_dps = 1.0;
            }
            double est_rare = cold_clip(r_hp / eff_rare_dps, travel_t / (double)denom_packs, p->rare_clip_bonus,
                                        p->rare_clip_window, p->rare_clip_cycle_s);
            if (p->has_rare_burn) {
                est_rare = burn_fresh_target(est_rare, p->rare_burn_mean, p->rare_burn_channel);
            }
            if (p->has_rare_fresh) {
                double hb_best, hb_atk;
                double r_scale = (p->rare_dps > 0.0) ? (eff_rare_dps / p->rare_dps) : 1.0;
                double rf_hit = (p->rare_dps * p->rare_use_s * p->rare_fresh_hit_share) * r_scale;
                double scaled_burns[MAX_FRESH_BURNS];
                const double *burns_ptr = p->rare_fresh_burns;
                if (r_scale != 1.0) {
                    for (int bi = 0; bi < p->n_rare_fresh_burns; bi++) {
                        scaled_burns[bi] = p->rare_fresh_burns[bi] * r_scale;
                    }
                    burns_ptr = scaled_burns;
                }
                if (hit_and_burn_impl(
                        0.35, p->rare_use_s, r_hp,
                        rf_hit,
                        burns_ptr, p->n_rare_fresh_burns,
                        p->rare_ailment_seconds, 1.0, 0.0,
                        p->rare_crit_chance, p->rare_crit_bonus, p->rare_crit_rolls,
                        &hb_best, &hb_atk
                    ) != 0) {
                    return -1;
                }
                if (hb_best > est_rare) est_rare = hb_best;
            }
            if (est_rare < 0.35) est_rare = 0.35;
            double t_rare = est_rare;
            double mana_flask_used = 0.0;
            if (p->max_mana > 0.0 && p->rare_drain > 0.1) {
                double need = p->rare_drain * est_rare;
                double available = st.mana + p->rare_income * est_rare;
                if (need > available && st.mana_flask_charges >= p->mf_cost) {
                    st.mana_flask_charges -= p->mf_cost;
                    mana_flask_used = p->mana_flask_total * flask_fraction(p->mf_instant, p->mf_duration, est_rare);
                    available += mana_flask_used;
                }
                if (need > available + 1e-6) {
                    mana_starved += 1;
                    double throttle = available / need;
                    if (throttle < 0.28) throttle = 0.28;
                    t_rare = est_rare / throttle;
                }
            }
            if (p->rare_pays_es && p->max_es > 0.0 && p->rare_es_drain > 0.1) {
                double es_need = p->rare_es_drain * est_rare;
                double es_avail = st.es + (p->es_regen + p->es_leech) * p->sc_rec * est_rare;
                if (es_need > es_avail + 1e-6) {
                    double es_short = es_need - es_avail;
                    double es_rech_rate = p->es_recharge_map_ps * p->sc_rec;
                    double t_es;
                    if (es_rech_rate > 1.0) {
                        t_es = est_rare + p->es_delay_cfg + es_short / es_rech_rate;
                    } else {
                        double ethr = es_avail / es_need;
                        if (ethr < 0.28) ethr = 0.28;
                        t_es = est_rare / ethr;
                    }
                    if (t_es > t_rare) t_rare = t_es;
                }
            }
            if (t_rare > p->boss_timeout_seconds) {
                st.dead = 1;
                if (!st.had_death) st.first_failure_code = 4;
                pack_t += p->boss_timeout_seconds;
                break;
            }

            double net_mana = (p->rare_income - p->rare_drain) * est_rare / t_rare + mana_flask_used / t_rare;
            double nl0 = st.life - p->rare_upfront;
            st.life = (nl0 > 1.0) ? nl0 : 1.0;
            double ex_raw = p->rare_life_drain * est_rare - p->rare_upfront;
            double extra_life_ps = ((ex_raw > 0.0) ? ex_raw : 0.0) / t_rare;
            double attack_fraction = est_rare / t_rare;
            double pause_until = 0.0;
            double flask_left = 0.0;
            double elapsed = 0.0;

            double shock_r = (p->sc_shock_p > 0.0 && mt_random_impl(rng) < p->sc_shock_p) ? 1.20 : 1.0;
            double cc_rare_eff = (mt_random_impl(rng) < 0.22) ? 0.0 : p->cc_rare_frac;
            double first_atk_t = (mt_uniform_impl(rng, 0.24, 1.28) + p->rare_range_buffer * 0.55) / p->sc_mspd;
            double atk_t = first_atk_t;
            int swing_idx = 0;

            while (atk_t < t_rare && !st.dead) {
                map_advance_rare(p, &st, atk_t, &elapsed, pause_until, attack_fraction, extra_life_ps, net_mana, &flask_left);
                if (st.life <= 0.0 && !map_handle_death(p, &st, 3)) {
                    break;
                }
                if (atk_t > p->rare_first_hit && cc_rare_eff > 0.0 && mt_random_impl(rng) < cc_rare_eff) {
                    atk_t += mt_uniform_impl(rng, 1.20, 1.75) / p->sc_mspd;
                    swing_idx += 1;
                    continue;
                }
                double rroll = mt_random_impl(rng);
                int is_p = (rroll < 0.45) ? 1 : 0;
                int is_e = (rroll >= 0.45 && rroll < 0.85) ? 1 : 0;
                int is_c = (rroll >= 0.85) ? 1 : 0;
                int is_heavy = (mt_random_impl(rng) < ((swing_idx == 0) ? 0.28 : 0.50)) ? 1 : 0;
                if (swing_idx > 0 && is_heavy && p->rare_dodge > 0.0 && atk_t >= pause_until
                        && mt_random_impl(rng) < p->rare_dodge) {
                    pause_until = atk_t + p->rare_pause;
                    t_rare += p->rare_pause;
                    atk_t += mt_uniform_impl(rng, 1.15, 1.75) / p->sc_mspd;
                    swing_idx += 1;
                    continue;
                }
                double hit_scale = (is_heavy ? 1.0 : 0.4) * (is_e ? 1.20 : (is_c ? 0.68 : 1.0));
                double raw_r = p->rare_burst_hit * hit_scale * p->rare_inc_dmg_mult * p->sc_mdmg * mt_uniform_impl(rng, 0.82, 1.18);
                st.hit_clock = travel_t + pack_t + atk_t;
                map_apply_discrete_hit(p, &st, rng, raw_r, is_p, is_e, is_c, shock_r);
                if (st.life <= 0.0) {
                    if (!map_handle_death(p, &st, 3)) {
                        break;
                    }
                } else if (st.conv_active > 0.0) {
                    st.es_recharge_delay = 0.0;
                } else if (p->has_conv && st.conv_cd_map <= 0.0 && st.es < p->max_es * 0.45
                           && p->es_recharge_map_ps > 0.0 && st.mana >= p->conv_mana_cost && atk_t >= pause_until) {
                    st.mana -= p->conv_mana_cost;
                    double cast_seconds = 1.0 / p->conv_cast_rate;
                    pause_until = atk_t + cast_seconds;
                    t_rare += cast_seconds;
                    map_advance_rare(p, &st, pause_until, &elapsed, pause_until, attack_fraction, extra_life_ps, net_mana, &flask_left);
                    if (st.life <= 0.0) {
                        if (!map_handle_death(p, &st, 3)) {
                            break;
                        }
                    } else {
                        st.conv_cd_map = p->conv_cooldown;
                        st.conv_active = (st.es < p->max_es) ? p->conv_duration : 0.0;
                        st.conv_cd_pause_map = (st.es < p->max_es || !p->conv_early_end_resumes_cd) ? p->conv_duration : 0.0;
                        st.es_recharge_delay = 0.0;
                    }
                }
                atk_t += mt_uniform_impl(rng, 1.15, 1.75) / p->sc_mspd;
                swing_idx += 1;
            }
            if (st.dead) {
                pack_t += elapsed;
                break;
            }
            map_advance_rare(p, &st, t_rare, &elapsed, pause_until, attack_fraction, extra_life_ps, net_mana, &flask_left);
            pack_t += t_rare;
            if (st.life <= 0.0 && !map_handle_death(p, &st, 3)) {
                break;
            }

            travel_t += step_travel;
            double rech_win_r = step_travel - st.es_recharge_delay;
            if (rech_win_r < 0.0) rech_win_r = 0.0;
            st.es_recharge_delay -= step_travel;
            if (st.es_recharge_delay < 0.0) st.es_recharge_delay = 0.0;

            double cd_step = step_travel - st.conv_cd_pause_map;
            if (cd_step > 0.0) {
                st.conv_cd_map -= cd_step;
                if (st.conv_cd_map < 0.0) st.conv_cd_map = 0.0;
            }
            st.conv_cd_pause_map -= step_travel;
            if (st.conv_cd_pause_map < 0.0) st.conv_cd_pause_map = 0.0;
            st.conv_active -= step_travel;
            if (st.conv_active < 0.0) st.conv_active = 0.0;

            if (p->has_ghost_dance) {
                double gd_int = (p->ghost_shroud_interval > 0.0) ? p->ghost_shroud_interval : 10.1;
                int gd_cap = (p->ghost_shroud_cap > 0) ? p->ghost_shroud_cap : 3;
                if (st.ghost_shrouds < gd_cap) {
                    st.ghost_shroud_timer += step_travel;
                    while (st.ghost_shroud_timer >= gd_int) {
                        st.ghost_shroud_timer -= gd_int;
                        if (st.ghost_shrouds < gd_cap) {
                            st.ghost_shrouds += 1;
                            if (st.ghost_shrouds >= gd_cap && !p->ghost_timer_runs_at_cap) {
                                st.ghost_shroud_timer = 0.0;
                                break;
                            }
                        }
                    }
                } else if (p->ghost_timer_runs_at_cap) {
                    st.ghost_shroud_timer += step_travel;
                    while (st.ghost_shroud_timer >= gd_int) {
                        st.ghost_shroud_timer -= gd_int;
                    }
                }
            }
            if (!p->chaos_immune) {
                double life_gain = p->life_recharge_map_ps * rech_win_r
                    + running_leech_after_one(p->rare_leech_runs, p->rare_leech_rate_life, p->rare_leech_left_life, step_travel);
                double inst_r = 0.0;
                if (!p->no_life_flask_recovery) {
                    life_gain += p->passive_life_regen * step_travel + p->rare_life_on_kill;
                    double rl_inc = p->lf_gain * FLASK_RARE * p->flask_mult;
                    if (!p->flask_carry_fractions) rl_inc = floor(rl_inc);
                    double nlc = st.life_flask_charges + rl_inc;
                    st.life_flask_charges = (p->lf_capacity < nlc) ? p->lf_capacity : nlc;
                    if (st.life < p->max_life * 0.65 && st.life_flask_charges >= p->lf_cost && flask_left <= 0.0) {
                        st.life_flask_charges -= p->lf_cost;
                        flask_left = p->lf_duration;
                        inst_r += p->life_flask_total * p->lf_instant;
                    }
                    double fstep = (step_travel < flask_left) ? step_travel : flask_left;
                    life_gain += p->life_flask_total * (1.0 - p->lf_instant) * fstep / p->lf_duration;
                }
                double cap_l = (p->max_life > st.life) ? p->max_life : st.life;
                double nl = st.life + inst_r + life_gain * p->sc_rec;
                st.life = (cap_l < nl) ? cap_l : nl;
            }
            if (p->max_es > 0.0) {
                double gstep = (step_travel < st.ghost_regen_timer) ? step_travel : st.ghost_regen_timer;
                double es_gain = p->es_regen * step_travel + p->rare_es_on_kill
                    + running_leech_after_one(p->rare_leech_runs, p->rare_leech_rate_es, p->rare_leech_left_es, step_travel);
                es_gain += p->stats_evasion * 0.02 * gstep;
                st.ghost_regen_timer -= step_travel;
                if (st.ghost_regen_timer < 0.0) st.ghost_regen_timer = 0.0;
                double ne = st.es + (es_gain + p->es_recharge_map_ps * rech_win_r) * p->sc_rec;
                st.es = (p->es_cap < ne) ? p->es_cap : ne;
                if (st.es >= p->es_cap) {
                    st.conv_active = 0.0;
                    if (p->conv_early_end_resumes_cd) {
                        st.conv_cd_pause_map = 0.0;
                    }
                }
                if (map_needs_rest(p, &st)) {
                    double stall_rare_es = ((st.es_recharge_delay > 0.0) ? st.es_recharge_delay : 0.0) + 2.2;
                    travel_t += stall_rare_es;
                    st.es_recharge_delay = 0.0;
                    double ne2 = st.es + p->es_recharge_map_ps * p->sc_rec * 2.2;
                    st.es = (p->es_cap < ne2) ? p->es_cap : ne2;
                }
            }
            if (st.owed > 0.0) {
                map_pay_prevented(p, &st, step_travel);
                if (st.life <= 0.0 && !map_handle_death(p, &st, 3)) {
                    break;
                }
            }
            if (p->uses_mana) {
                double rm_inc = p->mf_gain * FLASK_RARE * p->flask_mult;
                if (!p->flask_carry_fractions) rm_inc = floor(rm_inc);
                double nmc = st.mana_flask_charges + rm_inc;
                st.mana_flask_charges = (p->mf_capacity < nmc) ? p->mf_capacity : nmc;
                double mana_gain = p->mana_regen * step_travel + p->rare_mana_on_kill
                    + running_leech_after_one(p->rare_leech_runs, p->rare_leech_rate_mana, p->rare_leech_left_mana, step_travel);
                double nm = st.mana + mana_gain;
                st.mana = (p->max_mana < nm) ? p->max_mana : nm;
            }
        }
    }

    out->life = st.life;
    out->es = st.es;
    out->mana = st.mana;
    out->life_flask_charges = st.life_flask_charges;
    out->mana_flask_charges = st.mana_flask_charges;
    out->es_recharge_delay = st.es_recharge_delay;
    out->ghost_shrouds = st.ghost_shrouds;
    out->map_portals_left = st.map_portals_left;
    out->ghost_shroud_timer = st.ghost_shroud_timer;
    out->ghost_regen_timer = st.ghost_regen_timer;
    out->conv_cd_map = st.conv_cd_map;
    out->conv_active = st.conv_active;
    out->ton_timer_map = st.ton_timer_map;
    out->travel_t = travel_t;
    out->pack_t = pack_t;
    out->portal_penalty_t = st.portal_penalty_t;
    out->dead = st.dead;
    out->had_death = st.had_death;
    out->mana_starved_contacts = mana_starved;
    out->first_failure_code = st.first_failure_code;
    return 0;
}

SIM_EXPORT int32_t map_run_packs_and_rares_c(
    const MapRunParams *p,
    const MapPlanPackC *plan_packs,
    int32_t n_plan_packs,
    MTState *rng,
    MapRunResult *out
) {
    return map_run_packs_and_rares_impl(p, plan_packs, NULL, n_plan_packs, NULL, 1.0, rng, out);
}

/* =========================================================================
 * 5. Kernel D: Full-Suite Batch Map+Boss Monte Carlo (`run_map_suite_c`)
 * ========================================================================= */

typedef struct {
    int32_t seed_idx;
    int32_t runs;
    int32_t has_map_plan;
    int32_t has_device;
    int32_t eff_num_packs;
    int32_t mobs_per_pack;
    int32_t num_rares;
    int32_t softcore_portals;
    int32_t pack_offset;
    int32_t n_packs;
    int32_t preset_code; /* 0=basic, 1=standard, 2=juiced, 3=heavy, 4=stress, 5=non-plan */
    int32_t _pad;

    double mob_hp;
    double rare_hp;
    double pack_hit;
    double rare_burst_hit;
    double distance_between_packs;
    double boss_timeout_seconds;
    double boss_base_hp;
    double bp_base_phys_hit;
    double bp_base_ele_hit;
    double bp_base_chaos_hit;
    double bp_slam_phys;
    double bp_slam_ele;
    double bp_slam_chaos;

    double sc_range_comp;
    double sc_mspd;
    double sc_mdmg;
    double sc_rare_hp;
    double sc_rec;
    double sc_extra_res;
    double sc_shock_p;
    double sc_ambush_p;
    double sc_ground_p;

    double dev_armour;
    double dev_shield;
    double dev_evasion;
    double dev_accuracy;
    double dev_cooldown;
    double dev_crit_chance;
    double dev_crit_bonus;
    double dev_crit_defence;
    double dev_enfeeble;
    double dev_slow;
    double dev_weakness;
    double dev_chill;
    double dev_flask;
    double dev_curse_loss;
    double dev_threshold;
    double dev_stun_threshold;
    double dev_stun;
    double dev_ailments;
    double dev_armour_break;
    double dev_bleed;
    double dev_poison;
    double dev_penetration;
    double dev_max_loss;
    double dev_add_ele;
    double dev_add_chaos;
    int32_t is_irradiated;
    int32_t _pad_irr;
} StaticMapJobC;

typedef struct {
    double ele;
    double raw_total;
    double total_1;
    double phys_25;
    double non_chaos;
    double cd_den;
    double bonus;
    double one_plus_bonus;
    int32_t is_attack;
    int32_t has_cd;
} ResInputsC;

typedef struct {
    int32_t valid;
    int32_t rare_pays_es;
    int32_t rare_crit_rolls;
    int32_t has_rare_fresh;
    int32_t n_rare_fresh_burns;
    int32_t has_rare_burn;
    int32_t rare_leech_runs;
    int32_t rare_ll_overflow;
    int32_t rare_has_paid_ov;
    int32_t _pad;

    double rare_drain;
    double rare_income;
    double rare_range_buffer_base;
    double rare_first_hit;
    double cc_rare_frac;
    double rare_dodge;
    double rare_pause;
    double rare_upfront;
    double rare_life_drain;
    double rare_es_drain;
    double rare_clip_bonus;
    double rare_clip_window;
    double rare_clip_cycle_s;
    double rare_use_s;
    double rare_ailment_seconds;
    double rare_crit_chance;
    double rare_crit_bonus;
    double rare_fresh_hit_share;
    double rare_fresh_shares[MAX_FRESH_BURNS];
    double rare_burn_mean;
    double rare_burn_channel;
    double rare_life_income;
    double rare_es_leech;
    double rare_mana_regen;
    double rare_life_leech_rate;
    double rare_life_on_kill;
    double rare_es_on_kill;
    double rare_mana_on_kill;
    double rare_leech_rate_life;
    double rare_leech_left_life;
    double rare_leech_rate_es;
    double rare_leech_left_es;
    double rare_leech_rate_mana;
    double rare_leech_left_mana;
    double rare_paid_ov;
    double rare_ll_full_factor;
    double rare_sacrifice;
    double rare_es_sac_thresh;
    double rare_es_sac_div;
} RareBundleTemplateC;

typedef struct {
    MapRunParams base_params;

    double engage_dist_mult;
    double base_move_mps;
    double base_evade_p;
    double irr_base_evade_p;
    double deflect_p;
    double evade_cap;
    double evasion_after_share;
    double deflect_after_val;
    double dmg_taken_after_hit;
    double min_ele_res;
    double base_eff_dps;
    double base_pack_curse_factor;
    double base_tc_curse_up;
    double base_enf_curse_up;
    double base_pack_min_clear_s;
    double cooldown_interval;
    double cooldown_floor_mult;
    double base_cc_pack_frac;
    double range_buffer_base;
    double sk_up_times_rot;
    double pack_fresh_shares[MAX_FRESH_BURNS];

    double rare_eff_dps;
    double single_rare_eff_dps;

    double next_contact_base[MAX_GL_PAIRS];

    ResInputsC res_in_stats;
    ResInputsC res_in_boss;
    ResInputsC res_in_rare;
    ResInputsC res_in_single;

    RareBundleTemplateC rare_bundles[2];

    int32_t tc_active;
    int32_t has_enfeeble_buff;
    int32_t has_off_curse_map;
    int32_t needs_cooldown_check;
    int32_t has_rare_stats;
    int32_t has_single_rare_fallback;
    int32_t boss_tpl_idx;
    int32_t _pad;
} MapOptionTemplateC;

typedef struct {
    BossTrialParams base_params;

    double max_life_overleech;
    double base_boss_interval_mult;
    double base_enfeeble_dmg_mult;
    double bp_hit_interval;
    double bp_slam_interval;
    double bp_arena_dot_dps;
    double arena_dot_res_mult;
    double es_recharge_base;
    double life_recharge_base;
    double life_flask_base;
    double life_regen_pos;
    double es_regen_val;
    double es_leech_val;
    double life_gain_base;
    double life_leech_val;
    double phase_fracs[MAX_PHASE_BREAKS];
    int32_t phases;
    int32_t has_phase_thresholds;
    double irr_calm_evade;
    double irr_hit_evade;
} BossSuiteTemplateC;

typedef struct {
    int32_t completed_runs;
    int32_t completions;
    int32_t survivals;
    int32_t mana_starved;
    int32_t fail_pack;
    int32_t fail_ground;
    int32_t fail_rare;
    int32_t fail_boss_death;
    int32_t fail_boss_timeout;
    int32_t _pad;
    double total_time;
    double total_pack_time;
    double total_travel_time;
    double total_boss_time;
    double total_raw_elapsed;
} MapJobOutC;

static inline double calc_res_mult_c(
    const ResInputsC *rin, const StaticMapJobC *dev, int has_device
) {
    if (has_device) {
        double output = 1.0 - (rin->ele * dev->sc_extra_res / 70.0 + rin->phys_25 * dev->dev_armour) / rin->total_1;
        output /= 1.0 + dev->dev_shield * rin->non_chaos;
        if (rin->is_attack) {
            output *= 1.0 - 0.15 * dev->dev_evasion;
        }
        if (rin->has_cd) {
            double r = dev->dev_cooldown / rin->cd_den;
            output *= (r > 1.0) ? 1.0 : r;
        }
        output *= 1.0 - dev->dev_crit_defence * rin->bonus / rin->one_plus_bonus;
        double out = output * (1.0 - 0.1 * dev->dev_enfeeble) * (1.0 - 0.08 * dev->dev_slow);
        return (out < 0.1) ? 0.1 : out;
    }
    if (dev->sc_extra_res <= 0.0 || rin->raw_total <= 1.0) {
        return 1.0;
    }
    double jm = 1.0 - (30.0 + dev->sc_extra_res) / 100.0;
    double juiced_m = (jm < 0.25) ? 0.25 : jm;
    double rm = 1.0 - rin->ele / rin->raw_total * (1.0 - juiced_m / 0.70);
    return (rm < 0.25) ? 0.25 : rm;
}

static inline void apply_rare_bundle_c(
    MapRunParams *p, const RareBundleTemplateC *rb, double rare_dps, double sc_range_comp, double rare_inc_dmg_mult
) {
    p->rare_dps = rare_dps;
    p->rare_drain = rb->rare_drain;
    p->rare_income = rb->rare_income;
    p->rare_range_buffer = rb->rare_range_buffer_base * sc_range_comp;
    p->rare_first_hit = rb->rare_first_hit;
    p->cc_rare_frac = rb->cc_rare_frac;
    p->rare_dodge = rb->rare_dodge;
    p->rare_pause = rb->rare_pause;
    p->rare_inc_dmg_mult = rare_inc_dmg_mult;
    p->rare_upfront = rb->rare_upfront;
    p->rare_life_drain = rb->rare_life_drain;
    p->rare_es_drain = rb->rare_es_drain;
    p->rare_pays_es = rb->rare_pays_es;
    p->rare_crit_rolls = rb->rare_crit_rolls;
    p->rare_clip_bonus = rb->rare_clip_bonus;
    p->rare_clip_window = rb->rare_clip_window;
    p->rare_clip_cycle_s = rb->rare_clip_cycle_s;
    p->rare_use_s = rb->rare_use_s;
    p->rare_ailment_seconds = rb->rare_ailment_seconds;
    p->rare_crit_chance = rb->rare_crit_chance;
    p->rare_crit_bonus = rb->rare_crit_bonus;
    p->has_rare_fresh = rb->has_rare_fresh;
    p->n_rare_fresh_burns = rb->n_rare_fresh_burns;
    p->rare_fresh_hit_share = rb->rare_fresh_hit_share;
    if (rb->has_rare_fresh) {
        for (int i = 0; i < rb->n_rare_fresh_burns; i++) {
            p->rare_fresh_burns[i] = rare_dps * rb->rare_fresh_shares[i];
        }
    }
    p->has_rare_burn = rb->has_rare_burn;
    p->rare_burn_mean = rb->rare_burn_mean;
    p->rare_burn_channel = rb->rare_burn_channel;
    p->rare_life_income = rb->rare_life_income;
    p->rare_es_leech = rb->rare_es_leech;
    p->rare_mana_regen = rb->rare_mana_regen;
    p->rare_life_leech_rate = rb->rare_life_leech_rate;
    p->rare_life_on_kill = rb->rare_life_on_kill;
    p->rare_es_on_kill = rb->rare_es_on_kill;
    p->rare_mana_on_kill = rb->rare_mana_on_kill;
    p->rare_leech_runs = rb->rare_leech_runs;
    p->rare_leech_rate_life = rb->rare_leech_rate_life;
    p->rare_leech_left_life = rb->rare_leech_left_life;
    p->rare_leech_rate_es = rb->rare_leech_rate_es;
    p->rare_leech_left_es = rb->rare_leech_left_es;
    p->rare_leech_rate_mana = rb->rare_leech_rate_mana;
    p->rare_leech_left_mana = rb->rare_leech_left_mana;
    p->rare_ll_overflow = rb->rare_ll_overflow;
    p->rare_has_paid_ov = rb->rare_has_paid_ov;
    p->rare_paid_ov = rb->rare_paid_ov;
    p->rare_ll_full_factor = rb->rare_ll_full_factor;
    p->rare_sacrifice = rb->rare_sacrifice;
    p->rare_es_sac_thresh = rb->rare_es_sac_thresh;
    p->rare_es_sac_div = rb->rare_es_sac_div;
}

SIM_EXPORT int32_t run_map_suite_c(
    const MapOptionTemplateC *options,
    int32_t n_options,
    const BossSuiteTemplateC *boss_templates,
    int32_t n_boss_templates,
    const StaticMapJobC *static_jobs,
    const SuitePackC *static_packs,
    int32_t n_jobs,
    const int32_t *opt_indices,
    int64_t base_seed,
    int32_t is_softcore,
    int32_t stop_on_death,
    uint32_t required_preset_mask,
    MapJobOutC *out_jobs,
    int32_t *out_n_completed
) {
    if (out_n_completed) *out_n_completed = 0;
    if (n_jobs <= 0) return 0;
    if (!options || n_options <= 0 || !boss_templates || n_boss_templates <= 0 || !static_jobs || !out_jobs) {
        return -1;
    }

    MapRunParams p;
    BossTrialParams bp_p;
    MTState map_rng;
    MTState boss_rng;
    MTState boss_use_rng;
    MapRunResult mr;
    BossTrialResult b_out;

    for (int32_t j = 0; j < n_jobs; j++) {
        const StaticMapJobC *dev = &static_jobs[j];
        int32_t oidx = (opt_indices != NULL) ? opt_indices[j] : 0;
        if (oidx < 0 || oidx >= n_options) return -1;
        const MapOptionTemplateC *opt = &options[oidx];
        if (opt->boss_tpl_idx < 0 || opt->boss_tpl_idx >= n_boss_templates) return -1;
        const BossSuiteTemplateC *btpl = &boss_templates[opt->boss_tpl_idx];
        const int has_device = dev->has_device;

        /* Copy invariant option template */
        p = opt->base_params;

        p.eff_num_packs = dev->eff_num_packs;
        p.mobs_per_pack = dev->mobs_per_pack;
        p.num_rares = dev->num_rares;
        p.has_map_plan = dev->has_map_plan;
        p.has_device = has_device;
        p.init_portals_left = is_softcore ? dev->softcore_portals : 0;

        p.mob_hp = dev->mob_hp;
        p.rare_hp = dev->rare_hp;
        p.pack_hit = dev->pack_hit;
        p.rare_burst_hit = dev->rare_burst_hit;
        p.boss_timeout_seconds = dev->boss_timeout_seconds;
        p.eff_pack_dist = dev->distance_between_packs * opt->engage_dist_mult;

        p.sc_mspd = dev->sc_mspd;
        p.sc_mdmg = dev->sc_mdmg;
        p.sc_rare_hp = dev->sc_rare_hp;
        p.sc_rec = dev->sc_rec;
        p.sc_shock_p = dev->sc_shock_p;
        p.sc_ambush_p = dev->sc_ambush_p;
        p.sc_ground_p = dev->sc_ground_p;
        double gd_cd = (has_device && dev->dev_cooldown > 0.0)
            ? ((dev->dev_cooldown < 0.25) ? 0.25 : dev->dev_cooldown)
            : 1.0;
        if (opt->base_params.ghost_shroud_interval > 0.0) {
            p.ghost_shroud_interval = opt->base_params.ghost_shroud_interval / gd_cd;
        }

        double move_mps = opt->base_move_mps;
        if (has_device) {
            if (dev->is_irradiated || dev->dev_accuracy != 0.0) {
                double base_ev = dev->is_irradiated ? opt->irr_base_evade_p : opt->base_evade_p;
                double evade_p = (dev->dev_accuracy != 0.0)
                    ? (base_ev / (1.0 + dev->dev_accuracy * (1.0 - base_ev)))
                    : base_ev;
                p.calm_evade = evade_p;
                p.calm_deflect = opt->deflect_p;
                p.calm_taken = 1.0;
                double ev_after = evade_p;
                if (opt->evasion_after_share != 1.0 && evade_p > 0.0 && evade_p < opt->evade_cap) {
                    ev_after = opt->evade_cap * opt->evasion_after_share
                               / (opt->evasion_after_share + opt->evade_cap / evade_p - 1.0);
                }
                p.hit_evade = ev_after;
                p.hit_deflect = opt->deflect_after_val;
                p.hit_taken = opt->dmg_taken_after_hit;
            }
            move_mps *= 1.0 - 0.1 * dev->dev_slow - 0.2 * dev->dev_chill;
        }
        p.move_mps = move_mps;
        p.travel_scale = 13.0 * move_mps;

        double ele_res_dps_mult = calc_res_mult_c(&opt->res_in_stats, dev, has_device);
        double eff_dps = opt->base_eff_dps * ele_res_dps_mult;
        if (eff_dps < 1.0) eff_dps = 1.0;

        double pack_curse_factor = opt->base_pack_curse_factor;
        double curse_loss_scale = has_device ? (1.0 - dev->dev_curse_loss) : 1.0;
        double tc_curse_up = opt->base_tc_curse_up * curse_loss_scale;
        double enf_curse_up = opt->base_enf_curse_up * curse_loss_scale;
        double pack_inc_dmg_mult = 1.0;
        double rare_inc_dmg_mult = 1.0;
        if (opt->tc_active && tc_curse_up > 0.0) {
            pack_inc_dmg_mult *= (1.0 - 0.22 * tc_curse_up);
            rare_inc_dmg_mult *= (1.0 - 0.16 * tc_curse_up);
        }
        if (opt->has_enfeeble_buff && enf_curse_up > 0.0) {
            pack_inc_dmg_mult *= (1.0 - 0.21 * enf_curse_up);
            rare_inc_dmg_mult *= (1.0 - 0.18 * enf_curse_up);
        }

        double pack_min_clear_s = opt->base_pack_min_clear_s;
        if (opt->needs_cooldown_check) {
            double mv_d = (move_mps > 1.0) ? move_mps : 1.0;
            double walk_s = p.eff_pack_dist / mv_d;
            double cd1 = opt->cooldown_interval - walk_s;
            double cd2 = opt->cooldown_interval * opt->cooldown_floor_mult;
            double cd = (cd1 > cd2) ? cd1 : cd2;
            if (cd > 7.5) cd = 7.5;
            if (cd > pack_min_clear_s) pack_min_clear_s = cd;
        }
        p.pack_min_clear_s = pack_min_clear_s;

        double cc_pack_frac = opt->base_cc_pack_frac;
        if (has_device) {
            double th = (dev->dev_threshold > dev->dev_stun_threshold) ? dev->dev_threshold : dev->dev_stun_threshold;
            cc_pack_frac /= 1.0 + th;
            if (opt->has_off_curse_map) {
                pack_curse_factor *= 1.0 - 0.15 * dev->dev_curse_loss;
            }
        }
        p.cc_pack_frac = cc_pack_frac;
        p.eff_range_buf = opt->range_buffer_base * dev->sc_range_comp / dev->sc_mspd;

        /* Rare DPS & bundle selection */
        double fallback = eff_dps;
        int use_rare = opt->has_rare_stats ? 1 : 0;
        double rare_dps = fallback;
        if (opt->has_rare_stats) {
            if (opt->has_single_rare_fallback) {
                double fb = opt->single_rare_eff_dps * calc_res_mult_c(&opt->res_in_single, dev, has_device);
                fallback = (fb > 1.0) ? fb : 1.0;
                double rare_scaled = opt->rare_eff_dps * calc_res_mult_c(&opt->res_in_rare, dev, has_device);
                if (rare_scaled <= fallback) {
                    use_rare = 0;
                    rare_dps = fallback;
                } else {
                    rare_dps = (rare_scaled > 1.0) ? rare_scaled : 1.0;
                }
            } else {
                double rare_scaled = opt->rare_eff_dps * calc_res_mult_c(&opt->res_in_rare, dev, has_device);
                rare_dps = (rare_scaled > 1.0) ? rare_scaled : 1.0;
            }
        }
        const RareBundleTemplateC *rb = &opt->rare_bundles[use_rare];
        if (!rb->valid) return -1;
        apply_rare_bundle_c(&p, rb, rare_dps, dev->sc_range_comp, rare_inc_dmg_mult);

        /* Device hit/elemental/flask modifiers */
        double flask_mult = has_device ? dev->dev_flask : 1.0;
        double flask_gain = flask_mult * (0.85 * 0.5 + 0.15 * 2.0);
        double ele_amp = 1.0;
        double pressure_mult = 1.0;
        double crit_chance = 0.0;
        double crit_mult = 1.0;
        double break_armour = 0.0;
        double ele_extra = 0.0;
        double phys_extra = 0.0;
        double chaos_extra = 0.0;
        if (has_device) {
            double ele_loss = dev->dev_penetration
                + dev->dev_max_loss * ((opt->min_ele_res >= 75.0) ? 1.0 : 0.0)
                + 5.0 * dev->dev_weakness;
            double ed = 100.0 - opt->min_ele_res;
            ele_amp = 1.0 + ele_loss / ((ed < 10.0) ? 10.0 : ed);
            pressure_mult = 1.0 + 0.06 * dev->dev_stun + 0.05 * dev->dev_ailments;
            crit_chance = dev->dev_crit_chance;
            crit_mult = 1.0 + dev->dev_crit_bonus;
            break_armour = dev->dev_armour_break * p.stats_armour;
            ele_extra = dev->dev_add_ele * p.ele_res_mult * ele_amp;
            phys_extra = ele_extra + 0.12 * dev->dev_bleed;
            chaos_extra = dev->dev_add_chaos + 0.18 * dev->dev_poison;
        }
        p.pressure_mult = pressure_mult;
        p.crit_chance = crit_chance;
        p.crit_mult = crit_mult;
        p.break_armour = break_armour;
        p.ele_amp = ele_amp;
        p.ele_extra = ele_extra;
        p.phys_extra = phys_extra;
        p.chaos_extra = chaos_extra;
        p.flask_mult = flask_mult;
        p.flask_gain_default = flask_gain;
        p.mana_charge_loss = (p.mf_gain * flask_gain < 0.0) ? 1 : 0;
        p.life_charge_loss = (p.lf_gain * flask_gain < 0.0) ? 1 : 0;

        double pack_base_dps = eff_dps * pack_curse_factor;
        p.eff_dps = eff_dps;
        p.pack_curse_factor = pack_curse_factor;
        p.pack_base_dps = pack_base_dps;
        p.single_mob_raw = dev->pack_hit * pack_inc_dmg_mult * dev->sc_mdmg;
        p.pack_use_hit = pack_base_dps * p.pack_use_s;
        if (p.has_pack_fresh) {
            p.pack_fresh_hit = p.pack_use_hit * p.pack_fresh_hit_share;
            double pack_burn_scale = pack_base_dps / opt->sk_up_times_rot;
            for (int i = 0; i < p.n_pack_fresh_burns; i++) {
                p.pack_fresh_burns[i] = pack_burn_scale * opt->pack_fresh_shares[i];
            }
        }

        int boss_prepared = 0;
        int64_t job_seed = base_seed + (int64_t)dev->seed_idx * 4099LL;
        mt_seed_int64_impl(&map_rng, job_seed);

        MapJobOutC jo;
        memset(&jo, 0, sizeof(MapJobOutC));
        const SuitePackC *job_packs = (dev->has_map_plan && static_packs != NULL)
            ? (static_packs + dev->pack_offset)
            : NULL;

        for (int32_t run_idx = 0; run_idx < dev->runs; run_idx++) {
            jo.completed_runs += 1;
            int32_t rc = map_run_packs_and_rares_impl(
                &p, NULL, job_packs, dev->n_packs,
                opt->next_contact_base, dev->sc_range_comp,
                &map_rng, &mr
            );
            if (rc != 0) return rc;

            jo.mana_starved += mr.mana_starved_contacts;
            if (mr.first_failure_code == 1) jo.fail_pack += 1;
            else if (mr.first_failure_code == 2) jo.fail_ground += 1;
            else if (mr.first_failure_code == 3) jo.fail_rare += 1;
            else if (mr.first_failure_code == 4) jo.fail_boss_timeout += 1;

            int dead = mr.dead;
            int had_death = mr.had_death;
            double boss_t = 0.0;

            if (!dead) {
                if (!boss_prepared) {
                    bp_p = btpl->base_params;
                    double boss_hp = dev->boss_base_hp;
                    double b_ele = dev->bp_base_ele_hit;
                    double b_chaos = dev->bp_base_chaos_hit;
                    double s_ele = dev->bp_slam_ele;
                    double s_chaos = dev->bp_slam_chaos;
                    double boss_dmg = dev->sc_mdmg;
                    if (has_device) {
                        double raw_h_bp = dev->bp_base_phys_hit + dev->bp_base_ele_hit + dev->bp_base_chaos_hit;
                        b_ele = (dev->bp_base_ele_hit + raw_h_bp * dev->dev_add_ele) * ele_amp;
                        b_chaos = dev->bp_base_chaos_hit + raw_h_bp * dev->dev_add_chaos;
                        double raw_s_bp = dev->bp_slam_phys + dev->bp_slam_ele + dev->bp_slam_chaos;
                        s_ele = (dev->bp_slam_ele + raw_s_bp * dev->dev_add_ele) * ele_amp;
                        s_chaos = dev->bp_slam_chaos + raw_s_bp * dev->dev_add_chaos;
                        double boss_res_mult = calc_res_mult_c(&opt->res_in_boss, dev, has_device);
                        boss_hp = dev->boss_base_hp / boss_res_mult;
                        boss_dmg *= 1.0 + dev->dev_crit_chance * dev->dev_crit_bonus;
                    }
                    double rec_m = (dev->sc_rec < 0.10) ? 0.10 : dev->sc_rec;
                    double dmg_m = (boss_dmg < 0.25) ? 0.25 : boss_dmg;
                    double mspd_m = (dev->sc_mspd < 0.50) ? 0.50 : dev->sc_mspd;

                    bp_p.boss_hp = boss_hp;
                    bp_p.damage_required = boss_hp;
                    if (btpl->has_phase_thresholds) {
                        for (int pi = 0; pi < bp_p.n_phase_breaks; pi++) {
                            bp_p.phase_breaks[pi] = boss_hp * btpl->phase_fracs[pi];
                        }
                    } else if (btpl->phases > 1) {
                        for (int pi = 0; pi < bp_p.n_phase_breaks; pi++) {
                            bp_p.phase_breaks[pi] = boss_hp * (1.0 - (double)(pi + 1) / (double)btpl->phases);
                        }
                    }
                    double boss_interval_mult = btpl->base_boss_interval_mult / mspd_m;
                    bp_p.boss_interval_mult = boss_interval_mult;
                    bp_p.eff_boss_hit_interval = btpl->bp_hit_interval * boss_interval_mult;
                    bp_p.eff_boss_slam_interval = btpl->bp_slam_interval * boss_interval_mult;
                    bp_p.enfeeble_boss_dmg_mult = btpl->base_enfeeble_dmg_mult * dmg_m;
                    bp_p.base_phys_hit = dev->bp_base_phys_hit;
                    bp_p.base_ele_hit = b_ele;
                    bp_p.base_chaos_hit = b_chaos;
                    bp_p.slam_phys = dev->bp_slam_phys;
                    bp_p.slam_ele = s_ele;
                    bp_p.slam_chaos = s_chaos;
                    if (dev->is_irradiated) {
                        bp_p.calm_evade = btpl->irr_calm_evade;
                        bp_p.hit_evade = btpl->irr_hit_evade;
                    }
                    bp_p.arena_dot_eff_ps = (btpl->bp_arena_dot_dps * dmg_m) * btpl->arena_dot_res_mult;
                    bp_p.arena_tick = bp_p.arena_dot_eff_ps * bp_p.dt;

                    bp_p.rec_m = rec_m;
                    bp_p.es_recharge_ps = btpl->es_recharge_base * rec_m;
                    bp_p.life_recharge_ps = btpl->life_recharge_base * rec_m;
                    bp_p.life_flask_total = btpl->life_flask_base * rec_m;
                    bp_p.life_flask_instant_amt = btpl->life_flask_base * bp_p.lf_instant;
                    bp_p.life_flask_rate = bp_p.life_flask_total * (1.0 - bp_p.lf_instant) / bp_p.lf_duration;
                    bp_p.life_regen_tick = bp_p.no_life_flask_recovery ? 0.0 : (btpl->life_regen_pos * rec_m * bp_p.dt);
                    bp_p.es_regen_tick = btpl->es_regen_val * rec_m * bp_p.dt;
                    bp_p.es_leech_tick = btpl->es_leech_val * rec_m * bp_p.dt;
                    bp_p.life_gain_tick = btpl->life_gain_base * rec_m * bp_p.dt;
                    bp_p.leech_tick = btpl->life_leech_val * rec_m * bp_p.dt;
                    bp_p.can_overleech = (bp_p.life_leech_overflow && bp_p.leech_tick > 0.0) ? 1 : 0;
                    bp_p.runs = 1;
                    bp_p.stop_on_death = 0;
                    if (btpl->base_params.ghost_shroud_interval > 0.0) {
                        bp_p.ghost_shroud_interval = btpl->base_params.ghost_shroud_interval / gd_cd;
                    }
                    boss_prepared = 1;
                }

                bp_p.extra_portals = (mr.map_portals_left > 0) ? mr.map_portals_left : 0;

                double il = (mr.life < 1.0) ? 1.0 : mr.life;
                bp_p.init_life = (il > btpl->max_life_overleech) ? btpl->max_life_overleech : il;
                double ie = (mr.es < 0.0) ? 0.0 : mr.es;
                bp_p.init_es = (ie > bp_p.max_es) ? bp_p.max_es : ie;
                double im = (mr.mana < 0.0) ? 0.0 : mr.mana;
                bp_p.init_mana = (im > bp_p.max_mana) ? bp_p.max_mana : im;
                if (bp_p.no_life_flask_recovery) {
                    bp_p.init_life_flask_charges = 0.0;
                } else {
                    double ilf = (mr.life_flask_charges < 0.0) ? 0.0 : mr.life_flask_charges;
                    bp_p.init_life_flask_charges = (ilf > bp_p.lf_capacity) ? bp_p.lf_capacity : ilf;
                }
                double imf = (mr.mana_flask_charges < 0.0) ? 0.0 : mr.mana_flask_charges;
                bp_p.init_mana_flask_charges = (imf > bp_p.mf_capacity) ? bp_p.mf_capacity : imf;
                bp_p.init_es_recharge_delay = (mr.es_recharge_delay > 0.0) ? mr.es_recharge_delay : 0.0;
                bp_p.init_ghost_shrouds = mr.ghost_shrouds;
                bp_p.init_conv_cd = (mr.conv_cd_map > 0.0) ? mr.conv_cd_map : 0.0;
                bp_p.init_ghost_shroud_timer = mr.ghost_shroud_timer;
                bp_p.init_ghost_regen_timer = mr.ghost_regen_timer;
                bp_p.init_conv_uninterruptible = bp_p.has_conv ? mr.conv_active : 0.0;
                bp_p.init_ton_timer = mr.ton_timer_map;

                int64_t boss_seed = job_seed + (int64_t)run_idx * 31LL;
                mt_seed_int64_impl(&boss_rng, boss_seed);
                if (bp_p.has_uses) {
                    mt_seed_uses_int64_impl(&boss_use_rng, boss_seed);
                }
                int32_t brc = boss_trial_loop_c(
                    &bp_p, NULL, &boss_rng,
                    bp_p.has_uses ? &boss_use_rng : NULL,
                    &b_out
                );
                if (brc != 0) return brc;

                boss_t = b_out.elapsed_combat;
                int boss_died = ((b_out.one_shot_deaths + b_out.attrition_deaths) > 0 || b_out.survivals < 1) ? 1 : 0;
                if (!had_death) {
                    if (boss_died) {
                        jo.fail_boss_death += 1;
                    } else if (b_out.kills == 0) {
                        jo.fail_boss_timeout += 1;
                    }
                }
                if (boss_died) {
                    had_death = 1;
                    dead = 1;
                }
                if (b_out.kills > 0) {
                    jo.completions += 1;
                }
            }

            if (!dead && !had_death) {
                jo.survivals += 1;
            }
            double raw_run_elapsed = mr.travel_t + mr.pack_t + boss_t + mr.portal_penalty_t;
            jo.total_raw_elapsed += raw_run_elapsed;
            if (dead) {
                boss_t += dev->boss_timeout_seconds;
            }
            double run_total = mr.travel_t + mr.pack_t + boss_t + mr.portal_penalty_t;
            jo.total_time += run_total;
            jo.total_pack_time += mr.pack_t;
            jo.total_travel_time += mr.travel_t;
            jo.total_boss_time += boss_t;

            if (stop_on_death && had_death) {
                break;
            }
        }

        out_jobs[j] = jo;
        if (out_n_completed) *out_n_completed = j + 1;

        if (stop_on_death && ((required_preset_mask & (1U << (uint32_t)dev->preset_code)) != 0U)) {
            int job_died = 0;
            if (jo.survivals < jo.completed_runs) {
                if (jo.completed_runs == 1) {
                    job_died = 1;
                } else {
                    double dr = (double)jo.survivals / (double)jo.completed_runs;
                    if (nearbyint(dr * 1000.0) / 1000.0 < 1.0) {
                        job_died = 1;
                    }
                }
            }
            if (job_died) {
                break;
            }
        }
    }

    return 0;
}

SIM_EXPORT int32_t sim_kernel_abi_version(void) {
    return 6;
}

SIM_EXPORT void sim_kernel_struct_sizes(int32_t out[7]) {
    out[0] = (int32_t)sizeof(MTState);
    out[1] = (int32_t)sizeof(MitigationCurve);
    out[2] = (int32_t)sizeof(BossScriptC);
    out[3] = (int32_t)sizeof(BossTrialParams);
    out[4] = (int32_t)sizeof(BossTrialResult);
    out[5] = (int32_t)sizeof(MapPlanPackC);
    out[6] = (int32_t)sizeof(MapRunParams);
}

SIM_EXPORT int32_t sim_kernel_map_result_size(void) {
    return (int32_t)sizeof(MapRunResult);
}

SIM_EXPORT void sim_kernel_suite_struct_sizes(int32_t out[7]) {
    out[0] = (int32_t)sizeof(SuitePackC);
    out[1] = (int32_t)sizeof(StaticMapJobC);
    out[2] = (int32_t)sizeof(ResInputsC);
    out[3] = (int32_t)sizeof(RareBundleTemplateC);
    out[4] = (int32_t)sizeof(MapOptionTemplateC);
    out[5] = (int32_t)sizeof(BossSuiteTemplateC);
    out[6] = (int32_t)sizeof(MapJobOutC);
}
