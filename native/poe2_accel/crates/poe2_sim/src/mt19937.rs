//! Exact CPython 3.12 MT19937 PRNG (`Modules/_randommodule.c` + `Lib/random.py`).

pub const MT_N: usize = 624;
const MT_M: usize = 397;
const MT_MATRIX_A: u32 = 0x9908_b0df;
const MT_UPPER_MASK: u32 = 0x8000_0000;
const MT_LOWER_MASK: u32 = 0x7fff_ffff;

/// CPython-compatible Mersenne Twister state (`#[repr(C)]`, 2500 bytes, align 4).
#[repr(C)]
#[derive(Clone, Debug)]
pub struct MTState {
    pub mt: [u32; MT_N],
    pub index: i32,
}

impl Default for MTState {
    fn default() -> Self {
        Self {
            mt: [0u32; MT_N],
            index: MT_N as i32,
        }
    }
}

impl MTState {
    /// Create a new state seeded identically to CPython `random.Random(seed)` for `i64` seeds.
    #[inline]
    pub fn from_seed_i64(seed: i64) -> Self {
        let mut s = Self::default();
        s.seed_int64(seed);
        s
    }

    /// Initialize state from an existing raw CPython MT19937 state array and index.
    #[inline]
    pub fn init_from_state(&mut self, state: &[u32; MT_N], index: i32) {
        self.mt = *state;
        self.index = index;
    }

    /// Copy raw MT19937 state array and index out.
    #[inline]
    pub fn export_state(&self, state: &mut [u32; MT_N], index: &mut i32) {
        *state = self.mt;
        *index = self.index;
    }

    /// Standard MT19937 single-word initializer (`init_genrand`).
    pub fn init_genrand(&mut self, seed: u32) {
        let mt = &mut self.mt;
        mt[0] = seed;
        for mti in 1..MT_N {
            let prev = mt[mti - 1];
            mt[mti] = 1_812_433_253u32
                .wrapping_mul(prev ^ (prev >> 30))
                .wrapping_add(mti as u32);
        }
        self.index = MT_N as i32;
    }

    /// Exact CPython `init_by_array`.
    pub fn init_by_array(&mut self, init_key: &[u32]) {
        self.init_genrand(19_650_218u32);
        let key_length = init_key.len();
        if key_length == 0 {
            return;
        }
        let mt = &mut self.mt;
        let mut i: usize = 1;
        let mut j: usize = 0;
        let mut k: usize = if MT_N > key_length { MT_N } else { key_length };
        while k > 0 {
            let prev = mt[i - 1];
            mt[i] = (mt[i] ^ ((prev ^ (prev >> 30)).wrapping_mul(1_664_525u32)))
                .wrapping_add(init_key[j])
                .wrapping_add(j as u32);
            i += 1;
            j += 1;
            if i >= MT_N {
                mt[0] = mt[MT_N - 1];
                i = 1;
            }
            if j >= key_length {
                j = 0;
            }
            k -= 1;
        }
        k = MT_N - 1;
        while k > 0 {
            let prev = mt[i - 1];
            mt[i] = (mt[i] ^ ((prev ^ (prev >> 30)).wrapping_mul(1_566_083_941u32)))
                .wrapping_sub(i as u32);
            i += 1;
            if i >= MT_N {
                mt[0] = mt[MT_N - 1];
                i = 1;
            }
            k -= 1;
        }
        mt[0] = 0x8000_0000u32;
        self.index = MT_N as i32;
    }

    /// Seed identically to CPython 3.12 `random.Random(seed)` for any `i64`.
    pub fn seed_int64(&mut self, seed: i64) {
        let mag: u64 = if seed < 0 {
            (-(seed + 1)) as u64 + 1
        } else {
            seed as u64
        };
        let mut key = [0u32; 2];
        let key_len = if mag == 0 {
            key[0] = 0;
            1
        } else if mag <= 0xffff_ffff {
            key[0] = mag as u32;
            1
        } else {
            key[0] = (mag & 0xffff_ffff) as u32;
            key[1] = (mag >> 32) as u32;
            2
        };
        self.init_by_array(&key[..key_len]);
    }

    /// Generate the next raw 32-bit unsigned MT19937 output word.
    #[inline]
    pub fn genrand_uint32(&mut self) -> u32 {
        const MAG01: [u32; 2] = [0x0, MT_MATRIX_A];
        let mt = &mut self.mt;
        if self.index >= MT_N as i32 {
            let mut kk: usize = 0;
            while kk < MT_N - MT_M {
                let y = (mt[kk] & MT_UPPER_MASK) | (mt[kk + 1] & MT_LOWER_MASK);
                mt[kk] = mt[kk + MT_M] ^ (y >> 1) ^ MAG01[(y & 1) as usize];
                kk += 1;
            }
            while kk < MT_N - 1 {
                let y = (mt[kk] & MT_UPPER_MASK) | (mt[kk + 1] & MT_LOWER_MASK);
                mt[kk] = mt[kk + MT_M - MT_N] ^ (y >> 1) ^ MAG01[(y & 1) as usize];
                kk += 1;
            }
            let y = (mt[MT_N - 1] & MT_UPPER_MASK) | (mt[0] & MT_LOWER_MASK);
            mt[MT_N - 1] = mt[MT_M - 1] ^ (y >> 1) ^ MAG01[(y & 1) as usize];
            self.index = 0;
        }
        let mut y = mt[self.index as usize];
        self.index += 1;
        y ^= y >> 11;
        y ^= (y << 7) & 0x9d2c_5680u32;
        y ^= (y << 15) & 0xefc6_0000u32;
        y ^= y >> 18;
        y
    }

    /// Exact CPython `random()` in `[0.0, 1.0)` using 53-bit precision.
    #[inline]
    pub fn random(&mut self) -> f64 {
        let a = self.genrand_uint32() >> 5;
        let b = self.genrand_uint32() >> 6;
        ((a as f64) * 67_108_864.0 + (b as f64)) * (1.0 / 9_007_199_254_740_992.0)
    }

    /// Exact CPython `uniform(a, b) = a + (b - a) * random()` (no FMA).
    #[inline]
    pub fn uniform(&mut self, a: f64, b: f64) -> f64 {
        a + (b - a) * self.random()
    }

    /// Exact CPython `Lib/random.py::_randbelow_with_getrandbits` for `1 <= n <= 2^31`.
    #[inline]
    pub fn randbelow(&mut self, n: u32) -> u32 {
        let k = 32 - n.leading_zeros();
        let shift = 32 - k;
        let mut r = self.genrand_uint32() >> shift;
        while r >= n {
            r = self.genrand_uint32() >> shift;
        }
        r
    }

    /// Fill `out` with `random()` draws.
    #[inline]
    pub fn fill_random(&mut self, out: &mut [f64]) {
        for slot in out.iter_mut() {
            *slot = self.random();
        }
    }

    /// Fill `out` with `uniform(a, b)` draws.
    #[inline]
    pub fn fill_uniform(&mut self, a: f64, b: f64, out: &mut [f64]) {
        for slot in out.iter_mut() {
            *slot = self.uniform(a, b);
        }
    }

    /// Fill `out` with `randbelow(bound)` draws.
    #[inline]
    pub fn fill_randbelow(&mut self, bound: u32, out: &mut [u32]) {
        for slot in out.iter_mut() {
            *slot = self.randbelow(bound);
        }
    }
}
