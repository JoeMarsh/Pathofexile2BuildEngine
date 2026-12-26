//! Counter-based `Philox4x32-10` PRNG (Random123 specification) for Stage-4 GPU/AVX-512 parity.

pub const PHILOX_M0: u32 = 0xD251_1F53;
pub const PHILOX_M1: u32 = 0xCD9E_8D57;
pub const PHILOX_W0: u32 = 0x9E37_79B9;
pub const PHILOX_W1: u32 = 0xBB67_AE85;

/// Single `Philox4x32-10` bijection mapping `(counter, key)` -> 4 x `u32`.
#[inline(always)]
pub fn philox4x32_10(counter: [u32; 4], key: [u32; 2]) -> [u32; 4] {
    let mut c0 = counter[0];
    let mut c1 = counter[1];
    let mut c2 = counter[2];
    let mut c3 = counter[3];
    let mut k0 = key[0];
    let mut k1 = key[1];

    let mut r = 0;
    while r < 10 {
        let p0 = (PHILOX_M0 as u64) * (c0 as u64);
        let lo0 = p0 as u32;
        let hi0 = (p0 >> 32) as u32;
        let p1 = (PHILOX_M1 as u64) * (c2 as u64);
        let lo1 = p1 as u32;
        let hi1 = (p1 >> 32) as u32;

        let nc0 = hi1 ^ c1 ^ k0;
        let nc1 = lo1;
        let nc2 = hi0 ^ c3 ^ k1;
        let nc3 = lo0;
        c0 = nc0;
        c1 = nc1;
        c2 = nc2;
        c3 = nc3;

        k0 = k0.wrapping_add(PHILOX_W0);
        k1 = k1.wrapping_add(PHILOX_W1);
        r += 1;
    }

    [c0, c1, c2, c3]
}

/// Convert a uniform `u32` into `[0.0, 1.0)` `f32` using exact 24-bit significand precision.
#[inline(always)]
pub fn u32_to_uniform_f32(w: u32) -> f32 {
    ((w >> 8) as f32) * (1.0_f32 / 16_777_216.0_f32)
}

/// Convert two uniform `u32` words into `[0.0, 1.0)` `f64` using exact 53-bit precision
/// (matching CPython's `(a >> 5) * 2^26 + (b >> 6)` scaling).
#[inline(always)]
pub fn u32_pair_to_uniform_f64(a: u32, b: u32) -> f64 {
    (((a >> 5) as f64) * 67_108_864.0 + ((b >> 6) as f64)) * (1.0 / 9_007_199_254_740_992.0)
}

/// Compact 16-byte counter-based `Philox4x32-10` stream state (key supplied or derived from seed).
#[repr(C)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Philox4x32State {
    pub counter: [u32; 4],
}

impl Philox4x32State {
    #[inline]
    pub const fn new(counter_start: u64, stream_id: u64) -> Self {
        Self {
            counter: [
                counter_start as u32,
                (counter_start >> 32) as u32,
                stream_id as u32,
                (stream_id >> 32) as u32,
            ],
        }
    }

    #[inline]
    pub fn next_block(&mut self, key: [u32; 2]) -> [u32; 4] {
        let out = philox4x32_10(self.counter, key);
        let lo = (self.counter[0] as u64) | ((self.counter[1] as u64) << 32);
        let next_lo = lo.wrapping_add(1);
        self.counter[0] = next_lo as u32;
        self.counter[1] = (next_lo >> 32) as u32;
        out
    }

    #[inline]
    pub fn next_f32x4(&mut self, key: [u32; 2]) -> [f32; 4] {
        let w = self.next_block(key);
        [
            u32_to_uniform_f32(w[0]),
            u32_to_uniform_f32(w[1]),
            u32_to_uniform_f32(w[2]),
            u32_to_uniform_f32(w[3]),
        ]
    }

    #[inline]
    pub fn next_f64x2(&mut self, key: [u32; 2]) -> [f64; 2] {
        let w = self.next_block(key);
        [
            u32_pair_to_uniform_f64(w[0], w[1]),
            u32_pair_to_uniform_f64(w[2], w[3]),
        ]
    }
}

/// Fill `out` with `f32` uniform values from `Philox4x32-10` using key `[seed_lo, seed_hi]`
/// and sequential 64-bit counters starting at `counter_start`.
pub fn fill_philox_f32(seed: u64, counter_start: u64, out: &mut [f32]) {
    let key = [seed as u32, (seed >> 32) as u32];
    let mut ctr = counter_start;
    let mut i = 0;
    while i + 4 <= out.len() {
        let block = philox4x32_10([ctr as u32, (ctr >> 32) as u32, 0, 0], key);
        out[i] = u32_to_uniform_f32(block[0]);
        out[i + 1] = u32_to_uniform_f32(block[1]);
        out[i + 2] = u32_to_uniform_f32(block[2]);
        out[i + 3] = u32_to_uniform_f32(block[3]);
        ctr = ctr.wrapping_add(1);
        i += 4;
    }
    if i < out.len() {
        let block = philox4x32_10([ctr as u32, (ctr >> 32) as u32, 0, 0], key);
        for (j, slot) in out[i..].iter_mut().enumerate() {
            *slot = u32_to_uniform_f32(block[j]);
        }
    }
}

/// Fill `out` with `f64` uniform values (53-bit) from `Philox4x32-10`.
pub fn fill_philox_f64(seed: u64, counter_start: u64, out: &mut [f64]) {
    let key = [seed as u32, (seed >> 32) as u32];
    let mut ctr = counter_start;
    let mut i = 0;
    while i + 2 <= out.len() {
        let block = philox4x32_10([ctr as u32, (ctr >> 32) as u32, 0, 0], key);
        out[i] = u32_pair_to_uniform_f64(block[0], block[1]);
        out[i + 1] = u32_pair_to_uniform_f64(block[2], block[3]);
        ctr = ctr.wrapping_add(1);
        i += 2;
    }
    if i < out.len() {
        let block = philox4x32_10([ctr as u32, (ctr >> 32) as u32, 0, 0], key);
        out[i] = u32_pair_to_uniform_f64(block[0], block[1]);
    }
}
