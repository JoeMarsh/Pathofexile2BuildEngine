//! Compact `#![no_std]` + `alloc` compressed Radix Trie for `O(len)` lookup of
//! `#`-normalized PoE2 modifier templates + single-pass ASCII normalizer & numeric capture.

use alloc::string::String;
use alloc::vec::Vec;

pub const NO_TEMPLATE: u32 = u32::MAX;
pub const MAX_CAPTURED_NUMS: usize = 4;

/// Compressed Radix Trie node stored flat in a single `Vec<RadixNode>` with shared `edge_bytes`.
#[derive(Clone, Debug)]
struct RadixNode {
    /// Edge label slice in `RadixTrie::edge_bytes`.
    edge_off: u32,
    edge_len: u16,
    /// Matched template index, or `NO_TEMPLATE` if internal-only.
    value: u32,
    /// Sorted child edges `(first_byte, child_node_idx)` in `RadixTrie::children`.
    child_off: u32,
    child_len: u16,
}

#[derive(Clone, Debug)]
pub struct RadixTrie {
    nodes: Vec<RadixNode>,
    edge_bytes: Vec<u8>,
    children: Vec<(u8, u32)>,
}

/// Intermediate mutable trie used once at load time, then flattened into compact `RadixTrie`.
struct BuildNode {
    edge: Vec<u8>,
    value: u32,
    children: Vec<(u8, usize)>,
}

impl RadixTrie {
    /// Build a compressed Radix Trie from `(key_str, template_idx)` pairs.
    pub fn build(keys: &[String]) -> Self {
        let mut bnodes = Vec::with_capacity(keys.len() * 2 + 1);
        bnodes.push(BuildNode {
            edge: Vec::new(),
            value: NO_TEMPLATE,
            children: Vec::new(),
        });

        for (tpl_idx, key) in keys.iter().enumerate() {
            let bytes = key.as_bytes();
            Self::insert_build(&mut bnodes, 0, bytes, tpl_idx as u32);
        }

        // Flatten into contiguous arrays with sorted child lists for O(1)/O(log deg) branching.
        let mut nodes = Vec::with_capacity(bnodes.len());
        let mut edge_bytes = Vec::new();
        let mut children = Vec::new();

        for bn in &mut bnodes {
            bn.children.sort_unstable_by_key(|&(b, _)| b);
            let edge_off = edge_bytes.len() as u32;
            let edge_len = bn.edge.len() as u16;
            edge_bytes.extend_from_slice(&bn.edge);
            let child_off = children.len() as u32;
            let child_len = bn.children.len() as u16;
            for &(byte, idx) in &bn.children {
                children.push((byte, idx as u32));
            }
            nodes.push(RadixNode {
                edge_off,
                edge_len,
                value: bn.value,
                child_off,
                child_len,
            });
        }

        Self {
            nodes,
            edge_bytes,
            children,
        }
    }

    fn insert_build(bnodes: &mut Vec<BuildNode>, mut cur: usize, mut rem: &[u8], val: u32) {
        loop {
            if rem.is_empty() {
                bnodes[cur].value = val;
                return;
            }
            let first = rem[0];
            let found = bnodes[cur]
                .children
                .iter()
                .position(|&(b, _)| b == first);
            match found {
                None => {
                    let new_idx = bnodes.len();
                    bnodes.push(BuildNode {
                        edge: rem.to_vec(),
                        value: val,
                        children: Vec::new(),
                    });
                    bnodes[cur].children.push((first, new_idx));
                    return;
                }
                Some(pos) => {
                    let child_idx = bnodes[cur].children[pos].1;
                    let lcp = {
                        let edge = &bnodes[child_idx].edge;
                        let max_l = edge.len().min(rem.len());
                        let mut k = 0;
                        while k < max_l && edge[k] == rem[k] {
                            k += 1;
                        }
                        k
                    };
                    let edge_len = bnodes[child_idx].edge.len();
                    if lcp == edge_len {
                        cur = child_idx;
                        rem = &rem[lcp..];
                    } else {
                        // Split `child_idx` at `lcp`: create intermediate node `mid_idx`
                        let suffix = bnodes[child_idx].edge[lcp..].to_vec();
                        let prefix = bnodes[child_idx].edge[..lcp].to_vec();
                        let old_first = suffix[0];
                        bnodes[child_idx].edge = suffix;

                        let mid_idx = bnodes.len();
                        let mut mid_children = Vec::with_capacity(2);
                        mid_children.push((old_first, child_idx));
                        let mid_val = if lcp == rem.len() {
                            val
                        } else {
                            NO_TEMPLATE
                        };
                        bnodes.push(BuildNode {
                            edge: prefix,
                            value: mid_val,
                            children: mid_children,
                        });
                        bnodes[cur].children[pos].1 = mid_idx;

                        if lcp < rem.len() {
                            let new_rem = &rem[lcp..];
                            let new_first = new_rem[0];
                            let leaf_idx = bnodes.len();
                            bnodes.push(BuildNode {
                                edge: new_rem.to_vec(),
                                value: val,
                                children: Vec::new(),
                            });
                            bnodes[mid_idx].children.push((new_first, leaf_idx));
                        }
                        return;
                    }
                }
            }
        }
    }

    /// Strict `O(len(key))` exact lookup in the compressed Radix Trie.
    #[inline]
    pub fn lookup(&self, mut rem: &[u8]) -> Option<u32> {
        let mut cur = 0usize;
        while !rem.is_empty() {
            let node = &self.nodes[cur];
            let c_start = node.child_off as usize;
            let c_end = c_start + node.child_len as usize;
            let kids = &self.children[c_start..c_end];
            let first = rem[0];
            let pos = kids.binary_search_by_key(&first, |&(b, _)| b).ok()?;
            let child_idx = kids[pos].1 as usize;
            let child = &self.nodes[child_idx];
            let e_start = child.edge_off as usize;
            let e_end = e_start + child.edge_len as usize;
            let edge = &self.edge_bytes[e_start..e_end];
            if rem.len() < edge.len() || &rem[..edge.len()] != edge {
                return None;
            }
            rem = &rem[edge.len()..];
            cur = child_idx;
        }
        let val = self.nodes[cur].value;
        if val == NO_TEMPLATE {
            None
        } else {
            Some(val)
        }
    }

    pub fn node_count(&self) -> usize {
        self.nodes.len()
    }
}

/// Output of single-pass `#`-normalization and numeric capture on a mod line.
#[derive(Clone, Debug)]
pub struct NormalizedLine {
    pub key: String,
    pub nums: [f64; MAX_CAPTURED_NUMS],
    pub num_count: u8,
    pub overflow_nums: bool,
}

/// A parsed numeric roll and its `(min-max)` range extracted from PoE2 `Ctrl+Alt+C` text.
#[derive(Clone, Debug, PartialEq)]
pub struct ModRollRange {
    pub value: f64,
    pub min: f64,
    pub max: f64,
}

impl ModRollRange {
    /// Percentage position of `value` inside `[min, max]` (`100.0` when `min == max`).
    /// Not clamped so catalyst/sanctified overshoots (>100%) remain visible.
    #[inline]
    pub fn roll_pct(&self) -> f64 {
        let span = self.max - self.min;
        if poe2_moddb::math_nostd::f64_abs(span) < 1e-12 {
            100.0
        } else {
            ((self.value - self.min) / span) * 100.0
        }
    }
}

/// Parse a signed ASCII float (`[+-]?digits(.digits)?([eE][+-]?digits)?`) using our compact zero-table parser.
pub fn parse_signed_f64_exact(s: &str) -> Option<f64> {
    let b = s.trim().as_bytes();
    if b.is_empty() {
        return None;
    }
    let (neg, start) = match b[0] {
        b'-' => (true, 1usize),
        b'+' => (false, 1usize),
        _ => (false, 0usize),
    };
    if start >= b.len() || !b[start].is_ascii_digit() {
        return None;
    }
    let (mut val, mut end) = parse_unsigned_float(b, start);
    if end < b.len() && (b[end] == b'e' || b[end] == b'E') {
        end += 1;
        let exp_neg = if end < b.len() && b[end] == b'-' {
            end += 1;
            true
        } else {
            if end < b.len() && b[end] == b'+' {
                end += 1;
            }
            false
        };
        if end >= b.len() || !b[end].is_ascii_digit() {
            return None;
        }
        let mut exp: i32 = 0;
        while end < b.len() && b[end].is_ascii_digit() {
            exp = exp.saturating_mul(10).saturating_add((b[end] - b'0') as i32);
            end += 1;
        }
        let p = if exp > 308 { 308 } else { exp };
        let mut factor = 1.0f64;
        for _ in 0..p {
            factor *= 10.0;
        }
        if exp_neg {
            val /= factor;
        } else {
            val *= factor;
        }
    }
    if end != b.len() {
        return None;
    }
    Some(if neg { -val } else { val })
}

/// Parse the inside of a roll annotation like `40-59`, `-15--10`, `1.2-1.6`, `12`, or `40%-45%`.
fn parse_roll_bounds(inner: &str) -> Option<(f64, f64)> {
    let mut clean = [0u8; 64];
    let mut len = 0usize;
    for ch in inner.chars() {
        if ch == '%' || ch == ' ' {
            continue;
        }
        let byte = if ch == '\u{2013}' || ch == '\u{2014}' {
            b'-'
        } else if ch.is_ascii() {
            ch as u8
        } else {
            return None;
        };
        if len >= clean.len() {
            return None;
        }
        clean[len] = byte;
        len += 1;
    }
    if len == 0 {
        return None;
    }
    let bytes = &clean[..len];
    let mut i = if bytes[0] == b'+' || bytes[0] == b'-' {
        1
    } else {
        0
    };
    let num1_start = i;
    while i < len && bytes[i].is_ascii_digit() {
        i += 1;
    }
    if i + 1 < len && bytes[i] == b'.' && bytes[i + 1].is_ascii_digit() {
        i += 1;
        while i < len && bytes[i].is_ascii_digit() {
            i += 1;
        }
    }
    if i == num1_start {
        return None;
    }
    let s = core::str::from_utf8(bytes).ok()?;
    let lo = parse_signed_f64_exact(&s[..i])?;
    if i == len {
        return Some((lo, lo));
    }
    if bytes[i] != b'-' {
        return None;
    }
    let hi = parse_signed_f64_exact(&s[i + 1..])?;
    Some((lo, hi))
}

/// Extract all `value(min-max)` or `value(fixed)` roll ranges from a PoE2 `Ctrl+Alt+C` mod line.
pub fn extract_roll_ranges(raw: &str) -> Vec<ModRollRange> {
    let bytes = raw.as_bytes();
    let n = bytes.len();
    let mut out = Vec::new();
    let mut i = 0usize;

    while i < n {
        if bytes[i] == b'(' && i > 0 {
            let num_end = if bytes[i - 1] == b'%' && i >= 2 && bytes[i - 2].is_ascii_digit() {
                i - 1
            } else if bytes[i - 1].is_ascii_digit() {
                i
            } else {
                i += 1;
                continue;
            };

            if let Some(close_rel) = bytes[i + 1..].iter().position(|&c| c == b')') {
                let inner_bytes = &bytes[i + 1..i + 1 + close_rel];
                let is_roll_annot = !inner_bytes.is_empty()
                    && inner_bytes.iter().all(|&c| {
                        c.is_ascii_digit() || c == b'-' || c == b'.' || c == b'+' || c == b'%'
                    });
                if is_roll_annot {
                    if let Ok(inner_str) = core::str::from_utf8(inner_bytes) {
                        if let Some((min_v, max_v)) = parse_roll_bounds(inner_str) {
                            // Scan backwards from num_end to capture value (including optional decimal and leading '-')
                            let mut start = num_end;
                            while start > 0 && bytes[start - 1].is_ascii_digit() {
                                start -= 1;
                            }
                            if start >= 2
                                && bytes[start - 1] == b'.'
                                && bytes[start - 2].is_ascii_digit()
                            {
                                start -= 1;
                                while start > 0 && bytes[start - 1].is_ascii_digit() {
                                    start -= 1;
                                }
                            }
                            if start > 0 && (bytes[start - 1] == b'-' || bytes[start - 1] == b'+') {
                                let before_sign = if start >= 2 { bytes[start - 2] } else { 0 };
                                if start == 1
                                    || before_sign == b' '
                                    || before_sign == b'('
                                    || before_sign == b'/'
                                    || before_sign == b':'
                                {
                                    start -= 1;
                                }
                            }
                            if let Some(val) = parse_signed_f64_exact(&raw[start..num_end]) {
                                out.push(ModRollRange {
                                    value: val,
                                    min: min_v,
                                    max: max_v,
                                });
                            }
                        }
                    }
                    i = i + 1 + close_rel + 1;
                    continue;
                }
            }
        }
        i += 1;
    }

    out
}

/// Strip advanced-copy roll annotations like `45(40-59)` -> `45`, `-12(-15--10)` -> `-12`,
/// `12(12)` -> `12`, `45%(40-59%)` -> `45%`, and `(...)` -> ``, while collapsing whitespace.
pub fn strip_advanced_roll_annotations(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let n = bytes.len();
    let mut out = String::with_capacity(n);
    let mut i = 0usize;

    while i < n {
        let b = bytes[i];
        // Check for `(` immediately following a digit (or digit + `%`): possible `(min-max)` or `(fixed)`
        let preceded_by_num = i > 0
            && (bytes[i - 1].is_ascii_digit()
                || (bytes[i - 1] == b'%' && i >= 2 && bytes[i - 2].is_ascii_digit()));
        if b == b'(' && preceded_by_num {
            if let Some(close_rel) = bytes[i + 1..].iter().position(|&c| c == b')') {
                let inner = &bytes[i + 1..i + 1 + close_rel];
                let is_roll_annot = !inner.is_empty()
                    && inner.iter().all(|&c| {
                        c.is_ascii_digit() || c == b'-' || c == b'.' || c == b'+' || c == b'%'
                    });
                if is_roll_annot {
                    i = i + 1 + close_rel + 1;
                    continue;
                }
            }
        }
        if b == b'(' && i + 4 < n && &bytes[i..i + 5] == b"(...)" {
            i += 5;
            continue;
        }
        // Copy UTF-8 char safely
        let ch = raw[i..].chars().next().unwrap();
        if ch == '\r' || ch == '\n' || ch == '\t' {
            out.push(' ');
        } else {
            out.push(ch);
        }
        i += ch.len_utf8();
    }

    // Collapse consecutive spaces & trim
    let mut collapsed = String::with_capacity(out.len());
    let mut prev_space = true;
    for ch in out.chars() {
        if ch == ' ' {
            if !prev_space {
                collapsed.push(' ');
                prev_space = true;
            }
        } else {
            collapsed.push(ch);
            prev_space = false;
        }
    }
    if collapsed.ends_with(' ') {
        collapsed.pop();
    }
    collapsed
}

/// Parse an unsigned ASCII float (`digits` with optional `.digits`) starting at `bytes[start]`.
/// Returns `(value, end_index)`.
#[inline]
fn parse_unsigned_float(bytes: &[u8], start: usize) -> (f64, usize) {
    let mut i = start;
    let n = bytes.len();
    let mut int_part: f64 = 0.0;
    while i < n && bytes[i].is_ascii_digit() {
        int_part = int_part * 10.0 + (bytes[i] - b'0') as f64;
        i += 1;
    }
    let mut frac_part: f64 = 0.0;
    if i + 1 < n && bytes[i] == b'.' && bytes[i + 1].is_ascii_digit() {
        i += 1;
        let mut scale = 0.1;
        while i < n && bytes[i].is_ascii_digit() {
            frac_part += (bytes[i] - b'0') as f64 * scale;
            scale *= 0.1;
            i += 1;
        }
    }
    (int_part + frac_part, i)
}

/// Normalize a cleaned mod line into a lowercase `#`-template key while capturing up to 4 numbers.
/// Exact 1:1 mirror of `tokenize()` in `scripts/generate_paste_trie.py`!
pub fn normalize_and_capture(raw: &str) -> NormalizedLine {
    let cleaned = strip_advanced_roll_annotations(raw);
    let bytes = cleaned.as_bytes();
    let n = bytes.len();
    let mut key = String::with_capacity(n);
    let mut nums = [0.0f64; MAX_CAPTURED_NUMS];
    let mut num_count: u8 = 0;
    let mut overflow_nums = false;

    let mut i = 0usize;
    while i < n {
        let b = bytes[i];
        let prev = if i > 0 { bytes[i - 1] } else { 0 };
        let can_sign = i == 0 || prev == b' ' || prev == b'(' || prev == b'/' || prev == b':';

        if (b == b'+' || b == b'-') && can_sign && i + 1 < n && bytes[i + 1].is_ascii_digit() {
            let (val, end) = parse_unsigned_float(bytes, i + 1);
            key.push(b as char);
            key.push('#');
            if (num_count as usize) < MAX_CAPTURED_NUMS {
                nums[num_count as usize] = val;
                num_count += 1;
            } else {
                overflow_nums = true;
            }
            i = end;
        } else if b.is_ascii_digit() && !(prev.is_ascii_alphabetic() || prev == b'_') {
            let (val, end) = parse_unsigned_float(bytes, i);
            key.push('#');
            if (num_count as usize) < MAX_CAPTURED_NUMS {
                nums[num_count as usize] = val;
                num_count += 1;
            } else {
                overflow_nums = true;
            }
            i = end;
        } else {
            let ch = cleaned[i..].chars().next().unwrap();
            if ch.is_ascii_uppercase() {
                key.push(ch.to_ascii_lowercase());
            } else {
                key.push(ch);
            }
            i += ch.len_utf8();
        }
    }

    NormalizedLine {
        key,
        nums,
        num_count,
        overflow_nums,
    }
}
