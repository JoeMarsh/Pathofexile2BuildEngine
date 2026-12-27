//! PoE2 Ctrl+C / trade2 / PoB2 clipboard item parser built on the auto-generated
//! `#`-normalized Radix Trie (`poe2_paste`).
//!
//! NEVER silently drops or guesses an unrecognized mod line: every unmatched mod line
//! is recorded verbatim in `ParsedItem::unrecognized_lines`.

use alloc::string::{String, ToString};
use alloc::vec::Vec;
use poe2_moddb::{Mod, ModTag, ModType};

use crate::binary::{BaseItemDef, DecodedTable, RuneDef, RuneSlotDef, TemplateRecord};
use crate::local_calc::{compute_local_data, ArmourData, LocalStatIds, WeaponData, WorkingMod};
use crate::trie::{
    extract_roll_ranges, normalize_and_capture, parse_signed_f64_exact, ModRollRange, RadixTrie,
};

/// Loaded, ready-to-query `#`-normalized template trie + PoB2 base/rune catalog.
pub struct TemplateTable {
    pub decoded: DecodedTable,
    pub trie: RadixTrie,
    pub local_ids: LocalStatIds,
}

impl TemplateTable {
    /// Decode a `POE2P01\0` binary blob and build the compressed `O(len)` Radix Trie.
    pub fn from_bytes(bytes: &[u8]) -> Result<Self, crate::binary::DecodeError> {
        let decoded = crate::binary::decode_binary(bytes)?;
        let trie = RadixTrie::build(&decoded.template_keys);
        let local_ids = LocalStatIds::resolve(&decoded.stat_names);
        Ok(Self {
            decoded,
            trie,
            local_ids,
        })
    }

    #[inline]
    pub fn template_count(&self) -> usize {
        self.decoded.templates.len()
    }

    #[inline]
    pub fn stat_name(&self, stat_id: u16) -> &str {
        self.decoded
            .stat_names
            .get(stat_id as usize)
            .map(|s| s.as_str())
            .unwrap_or("")
    }

    #[inline]
    pub fn var_name(&self, var_id: u32) -> &str {
        self.decoded
            .var_names
            .get(var_id as usize)
            .map(|s| s.as_str())
            .unwrap_or("")
    }

    /// Look up a single cleaned mod line in the Radix Trie, returning `(template_idx, nums, negated_mask)`.
    pub fn match_mod_line(&self, line: &str) -> Option<(u32, [f64; 4], u8)> {
        let norm = normalize_and_capture(line);
        if norm.key.is_empty() || norm.overflow_nums {
            return None;
        }
        if let Some(idx) = self.trie.lookup(norm.key.as_bytes()) {
            return Some((idx, norm.nums, norm.num_count));
        }
        // Signed fallback: if the line has `-#` (e.g., negative corrupted/mirrored roll on a `+#` mod),
        // flip `-#` -> `+#` and negate that slot ONLY if all mods on the matched template are pure linear.
        if norm.key.contains("-#") {
            let mut alt = String::with_capacity(norm.key.len());
            let mut nums = norm.nums;
            let bytes = norm.key.as_bytes();
            let mut i = 0usize;
            let mut slot = 0usize;
            let mut flipped_slots = [false; 4];
            while i < bytes.len() {
                if bytes[i] == b'-' && i + 1 < bytes.len() && bytes[i + 1] == b'#' {
                    alt.push_str("+#");
                    if slot < 4 {
                        nums[slot] = -nums[slot];
                        flipped_slots[slot] = true;
                    }
                    slot += 1;
                    i += 2;
                } else if bytes[i] == b'+' && i + 1 < bytes.len() && bytes[i + 1] == b'#' {
                    alt.push_str("+#");
                    slot += 1;
                    i += 2;
                } else if bytes[i] == b'#' {
                    alt.push('#');
                    slot += 1;
                    i += 1;
                } else {
                    let ch = norm.key[i..].chars().next().unwrap();
                    alt.push(ch);
                    i += ch.len_utf8();
                }
            }
            if let Some(idx) = self.trie.lookup(alt.as_bytes()) {
                let tpl = &self.decoded.templates[idx as usize];
                let m_start = tpl.mod_start as usize;
                let m_end = m_start + tpl.mod_len as usize;
                let pure_linear = self.decoded.mod_defs[m_start..m_end].iter().all(|m| {
                    m.offset == 0.0
                        && m.slot_idx != 255
                        && (m.slot_idx as usize) < 4
                        && (!flipped_slots[m.slot_idx as usize] || m.scale != 0.0)
                });
                if pure_linear && tpl.mod_len > 0 {
                    return Some((idx, nums, norm.num_count));
                }
            }
        }
        None
    }

    /// Find the best matching `BaseItemDef` for a base name (disambiguating same-named bases by level/class).
    pub fn find_base(
        &self,
        raw_name: &str,
        req_level: Option<u8>,
        item_class: &str,
    ) -> Option<&BaseItemDef> {
        let stripped = raw_name
            .trim()
            .strip_prefix("Superior ")
            .unwrap_or(raw_name.trim());
        // Strip legacy parenthetical suffix like "Shrine Sceptre (Purity of Fire)"
        let clean = match stripped.rfind(" (") {
            Some(pos) if stripped.ends_with(')') => &stripped[..pos],
            _ => stripped,
        };

        let bases = &self.decoded.bases;
        // Binary search to first entry matching `clean`
        let pos = bases.partition_point(|b| b.name.as_str() < clean);
        if pos >= bases.len() || bases[pos].name.as_str() != clean {
            return None;
        }
        let mut end = pos + 1;
        while end < bases.len() && bases[end].name.as_str() == clean {
            end += 1;
        }
        let candidates = &bases[pos..end];
        if candidates.len() == 1 {
            return Some(&candidates[0]);
        }
        let class_low = item_class.to_ascii_lowercase();
        let mut best = &candidates[0];
        let mut best_score = i32::MIN;
        for cand in candidates {
            let mut score = 0i32;
            if let Some(rl) = req_level {
                if cand.req_level == rl {
                    score += 4;
                } else if cand.req_level < rl {
                    score += 1;
                } else {
                    score -= 4;
                }
            }
            if !class_low.is_empty() {
                let t_low = cand.item_type.to_ascii_lowercase();
                if class_low.contains(&t_low) || t_low.contains(&class_low) {
                    score += 2;
                }
            }
            if score > best_score {
                best_score = score;
                best = cand;
            }
        }
        Some(best)
    }

    /// For Magic/Normal items with prefix/suffix in name (e.g. `"Hale Gold Ring of the Drake"`),
    /// find the longest matching base name substring (exact mirror of `Item.lua` lines 1136-1148).
    pub fn find_base_in_magic_name(
        &self,
        name: &str,
        req_level: Option<u8>,
        item_class: &str,
    ) -> Option<&BaseItemDef> {
        if let Some(exact) = self.find_base(name, req_level, item_class) {
            return Some(exact);
        }
        let mut best_name: Option<&str> = None;
        let mut best_len = 0usize;
        for b in &self.decoded.bases {
            if b.name.len() > best_len && name.contains(b.name.as_str()) {
                best_len = b.name.len();
                best_name = Some(b.name.as_str());
            }
        }
        best_name.and_then(|bn| self.find_base(bn, req_level, item_class))
    }

    /// Look up a socketed rune / soul core / idol by exact name.
    pub fn find_rune(&self, name: &str) -> Option<&RuneDef> {
        let trimmed = name.trim();
        let runes = &self.decoded.runes;
        let pos = runes
            .binary_search_by(|r| r.name.as_str().cmp(trimmed))
            .ok()?;
        Some(&runes[pos])
    }

    /// Resolve the rune lines applicable to an item base for a given socketed rune name.
    pub fn rune_lines_for_base<'a>(
        &'a self,
        rune: &RuneDef,
        base: Option<&BaseItemDef>,
        item_class: &str,
    ) -> Vec<&'a str> {
        let mut out = Vec::new();
        let (broad, specific) = if let Some(b) = base {
            let broad = if b.is_weapon() {
                "weapon"
            } else if b.is_armour() {
                "armour"
            } else if b.is_caster() {
                "caster"
            } else {
                ""
            };
            (broad, b.item_type.to_ascii_lowercase())
        } else {
            let low = item_class.to_ascii_lowercase();
            let broad = if low.contains("armour")
                || low.contains("helmet")
                || low.contains("gloves")
                || low.contains("boots")
                || low.contains("shield")
                || low.contains("focus")
            {
                "armour"
            } else if low.contains("wand") || low.contains("staff") || low.contains("sceptre") {
                "caster"
            } else {
                "weapon"
            };
            (broad, low)
        };

        let s_start = rune.slot_start as usize;
        let s_end = (s_start + rune.slot_count as usize).min(self.decoded.rune_slots.len());
        let slots: &[RuneSlotDef] = &self.decoded.rune_slots[s_start..s_end];
        for sl in slots {
            let sl_low = sl.slot.to_ascii_lowercase();
            if sl_low == broad || sl_low == specific {
                for &lid in &sl.line_ids {
                    if let Some(txt) = self.decoded.rune_lines.get(lid as usize) {
                        out.push(txt.as_str());
                    }
                }
            }
        }
        out
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum ItemRarity {
    Normal,
    Magic,
    Rare,
    Unique,
    Relic,
}

impl ItemRarity {
    pub fn as_str(self) -> &'static str {
        match self {
            ItemRarity::Normal => "NORMAL",
            ItemRarity::Magic => "MAGIC",
            ItemRarity::Rare => "RARE",
            ItemRarity::Unique => "UNIQUE",
            ItemRarity::Relic => "RELIC",
        }
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum ModLineSource {
    Implicit,
    Enchant,
    Rune,
    Explicit,
    Crafted,
    Fractured,
    Desecrated,
    Mutated,
}

impl ModLineSource {
    pub fn as_str(self) -> &'static str {
        match self {
            ModLineSource::Implicit => "implicit",
            ModLineSource::Enchant => "enchant",
            ModLineSource::Rune => "rune",
            ModLineSource::Explicit => "explicit",
            ModLineSource::Crafted => "crafted",
            ModLineSource::Fractured => "fractured",
            ModLineSource::Desecrated => "desecrated",
            ModLineSource::Mutated => "mutated",
        }
    }
}

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum AffixSlot {
    Prefix,
    Suffix,
}

impl AffixSlot {
    pub fn as_str(self) -> &'static str {
        match self {
            AffixSlot::Prefix => "prefix",
            AffixSlot::Suffix => "suffix",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ParsedAffixHeader {
    pub source: ModLineSource,
    pub slot: Option<AffixSlot>,
    pub name: String,
    pub tier: Option<u8>,
    pub rank: Option<u8>,
    pub tags: Vec<String>,
    pub group_id: u16,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ItemRequirements {
    pub level: u16,
    pub str_req: u16,
    pub dex_req: u16,
    pub int_req: u16,
}

#[derive(Clone, Debug)]
pub struct MatchedModLine {
    pub raw_line: String,
    pub normalized_key: String,
    pub source: ModLineSource,
    pub template_idx: u32,
    pub mod_start: usize,
    pub mod_len: usize,
    pub is_local_only: bool,
    pub has_list_mod: bool,
    pub has_unsupported_tag: bool,
    pub affix_slot: Option<AffixSlot>,
    pub affix_name: String,
    pub tier: Option<u8>,
    pub rank: Option<u8>,
    pub affix_tags: Vec<String>,
    pub affix_group_id: Option<u16>,
    pub roll_ranges: Vec<ModRollRange>,
}

#[derive(Clone, Debug)]
pub struct ParsedItem {
    pub item_class: String,
    pub rarity: ItemRarity,
    pub name: String,
    pub base_name: String,
    pub item_type: String,
    pub sub_type: String,
    pub quality: i32,
    pub item_level: u16,
    pub socket_count: u8,
    pub runes: Vec<String>,
    pub spirit: Option<i32>,
    pub corrupted: bool,
    pub double_corrupted: bool,
    pub desecrated: bool,
    pub mirrored: bool,
    pub sanctified: bool,
    pub fractured: bool,
    pub unidentified: bool,
    pub has_advanced_mod_info: bool,
    pub prefix_count: Option<u8>,
    pub suffix_count: Option<u8>,
    pub open_prefixes: Option<u8>,
    pub open_suffixes: Option<u8>,
    pub affix_headers: Vec<ParsedAffixHeader>,
    pub requirements: ItemRequirements,
    pub weapon_data: Option<WeaponData>,
    pub armour_data: Option<ArmourData>,
    /// Global (non-local) `poe2_moddb::Mod` entries ready for direct `ModDB` / `CandidateDelta` insertion.
    pub mods: Vec<Mod>,
    /// Materialized `poe2_moddb::ModTag` pool indexed by `Mod::tag_off..tag_off+tag_len`.
    pub tags: Vec<ModTag>,
    /// All parsed mods INCLUDING mods consumed by local weapon/armour calc (for UI/inspection).
    pub all_mods: Vec<Mod>,
    /// Metadata for every matched mod line.
    pub matched_lines: Vec<MatchedModLine>,
    /// Every unmatched exotic line — NEVER silently dropped or guessed!
    pub unrecognized_lines: Vec<String>,
}

impl ParsedItem {
    #[inline]
    pub fn has_unrecognized(&self) -> bool {
        !self.unrecognized_lines.is_empty()
    }
}

#[derive(Clone, Debug)]
struct RawModCandidate {
    text: String,
    source: ModLineSource,
    section_idx: u16,
    header_idx: Option<usize>,
    ranges: [f64; 4],
    range_count: u8,
}

#[derive(Default)]
struct ReportedHeaderStats {
    armour: Option<f64>,
    evasion: Option<f64>,
    energy_shield: Option<f64>,
    ward: Option<f64>,
    block_chance: Option<f64>,
    phys_min: Option<f64>,
    phys_max: Option<f64>,
    attack_rate: Option<f64>,
    crit_chance: Option<f64>,
    weapon_range: Option<f64>,
    reload_time: Option<f64>,
    spirit: Option<i32>,
}

fn parse_first_f64(s: &str) -> Option<f64> {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len()
        && !(bytes[i].is_ascii_digit()
            || ((bytes[i] == b'+' || bytes[i] == b'-')
                && i + 1 < bytes.len()
                && bytes[i + 1].is_ascii_digit()))
    {
        i += 1;
    }
    if i >= bytes.len() {
        return None;
    }
    let start = i;
    if bytes[i] == b'+' || bytes[i] == b'-' {
        i += 1;
    }
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        i += 1;
    }
    if i + 1 < bytes.len() && bytes[i] == b'.' && bytes[i + 1].is_ascii_digit() {
        i += 1;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
    }
    parse_signed_f64_exact(&s[start..i])
}

fn parse_range_pair(s: &str) -> Option<(f64, f64)> {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() && !bytes[i].is_ascii_digit() {
        i += 1;
    }
    if i >= bytes.len() {
        return None;
    }
    let lo_s = i;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        i += 1;
    }
    let lo = parse_signed_f64_exact(&s[lo_s..i])?;
    if i >= bytes.len() || bytes[i] != b'-' {
        return None;
    }
    i += 1;
    let hi_s = i;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        i += 1;
    }
    let hi = parse_signed_f64_exact(&s[hi_s..i])?;
    Some((lo, hi))
}

fn parse_num_token(bytes: &[u8], start: usize) -> Option<(f64, u8, usize)> {
    let mut i = start;
    if i < bytes.len() && bytes[i] == b'-' {
        i += 1;
    }
    let d_start = i;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        i += 1;
    }
    if i == d_start {
        return None;
    }
    let mut dp = 0u8;
    if i + 1 < bytes.len() && bytes[i] == b'.' && bytes[i + 1].is_ascii_digit() {
        i += 1;
        let f_start = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        dp = (i - f_start).min(6) as u8;
    }
    let s = core::str::from_utf8(&bytes[start..i]).ok()?;
    let val = parse_signed_f64_exact(s)?;
    Some((val, dp, i))
}

fn push_scaled_decimal(out: &mut String, val: f64, dp: u8) {
    let mut pow10: i64 = 1;
    let mut p = 0u8;
    while p < dp {
        pow10 *= 10;
        p += 1;
    }
    let scaled = poe2_moddb::math_nostd::pob_round(val * (pow10 as f64)) as i64;
    if scaled < 0 && out.ends_with('+') {
        out.pop();
    }
    let abs = if scaled < 0 {
        out.push('-');
        scaled.wrapping_neg() as u64
    } else {
        scaled as u64
    };
    let int_part = abs / (pow10 as u64);
    let mut frac_part = abs % (pow10 as u64);
    let mut digits = [0u8; 24];
    let mut n = 0usize;
    let mut v = int_part;
    if v == 0 {
        digits[0] = b'0';
        n = 1;
    } else {
        while v > 0 {
            digits[n] = b'0' + (v % 10) as u8;
            v /= 10;
            n += 1;
        }
    }
    while n > 0 {
        n -= 1;
        out.push(digits[n] as char);
    }
    if dp > 0 && frac_part > 0 {
        let mut fdigits = [b'0'; 6];
        let mut idx = dp as usize;
        while idx > 0 {
            idx -= 1;
            fdigits[idx] = b'0' + (frac_part % 10) as u8;
            frac_part /= 10;
        }
        let mut trim = dp as usize;
        while trim > 0 && fdigits[trim - 1] == b'0' {
            trim -= 1;
        }
        if trim > 0 {
            out.push('.');
            for &b in &fdigits[..trim] {
                out.push(b as char);
            }
        }
    }
}

/// Expand PoB2 XML `(min-max)` roll ranges using `{range:...}` or `<ModRange>` values.
/// Leaves `Ctrl+Alt+C` annotations like `+52(40-59)` untouched (digit immediately before `(`).
fn apply_pob_ranges(line: &str, ranges: &[f64]) -> String {
    let bytes = line.as_bytes();
    if !bytes.contains(&b'(') {
        return line.to_string();
    }
    let mut out = String::with_capacity(line.len());
    let mut i = 0usize;
    let mut r_idx = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'(' && (i == 0 || !bytes[i - 1].is_ascii_digit()) {
            if let Some(close_rel) = bytes[i + 1..].iter().position(|&c| c == b')') {
                let close = i + 1 + close_rel;
                let inner = &bytes[i + 1..close];
                if let Some((lo, dp1, p1)) = parse_num_token(inner, 0) {
                    if p1 < inner.len() && inner[p1] == b'-' {
                        if let Some((hi, dp2, p2)) = parse_num_token(inner, p1 + 1) {
                            if p2 == inner.len() {
                                let r = if r_idx < ranges.len() {
                                    ranges[r_idx]
                                } else if !ranges.is_empty() {
                                    ranges[0]
                                } else {
                                    0.5
                                };
                                r_idx += 1;
                                let val = lo + r * (hi - lo);
                                let dp = if dp1 > dp2 { dp1 } else { dp2 }.min(4);
                                push_scaled_decimal(&mut out, val, dp);
                                i = close + 1;
                                continue;
                            }
                        }
                    }
                }
            }
        }
        let ch = line[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn parse_xml_mod_range(line: &str) -> Option<(usize, f64)> {
    let id_pos = line.find("id=\"")?;
    let id_rest = &line[id_pos + 4..];
    let id_end = id_rest.find('"')?;
    let id_val = parse_signed_f64_exact(&id_rest[..id_end])?;
    if id_val < 1.0 {
        return None;
    }
    let r_pos = line.find("range=\"")?;
    let r_rest = &line[r_pos + 7..];
    let r_end = r_rest.find('"')?;
    let r_val = parse_signed_f64_exact(&r_rest[..r_end])?;
    Some((id_val as usize, r_val))
}

fn strip_curly_and_trailing_flags(
    raw: &str,
    default_source: ModLineSource,
    corrupted: &mut bool,
    desecrated: &mut bool,
    fractured: &mut bool,
) -> (String, ModLineSource, [f64; 4], u8) {
    let mut src = default_source;
    let mut ranges = [0.5f64; 4];
    let mut range_count = 0u8;
    let mut s = String::with_capacity(raw.len());
    let bytes = raw.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'{' {
            if let Some(close_rel) = bytes[i + 1..].iter().position(|&c| c == b'}') {
                let tag = &raw[i + 1..i + 1 + close_rel];
                let tag_low = tag.to_ascii_lowercase();
                if let Some(r_str) = tag_low.strip_prefix("range:") {
                    for part in r_str.split(',') {
                        if (range_count as usize) < 4 {
                            if let Some(rv) = parse_signed_f64_exact(part) {
                                ranges[range_count as usize] = rv;
                                range_count += 1;
                            }
                        }
                    }
                } else if tag_low == "implicit" {
                    src = ModLineSource::Implicit;
                } else if tag_low == "enchant" {
                    src = ModLineSource::Enchant;
                } else if tag_low == "rune" {
                    src = ModLineSource::Rune;
                } else if tag_low == "crafted" {
                    src = ModLineSource::Crafted;
                } else if tag_low == "fractured" {
                    src = ModLineSource::Fractured;
                    *fractured = true;
                } else if tag_low == "desecrated" {
                    src = ModLineSource::Desecrated;
                    *desecrated = true;
                } else if tag_low == "mutated" {
                    src = ModLineSource::Mutated;
                    *corrupted = true;
                }
                i = i + 1 + close_rel + 1;
                continue;
            }
        }
        let ch = raw[i..].chars().next().unwrap();
        s.push(ch);
        i += ch.len_utf8();
    }

    let mut trimmed = s.trim().to_string();
    loop {
        let mut changed = false;
        for (suffix, new_src, flag_kind) in [
            (" (implicit)", ModLineSource::Implicit, 0u8),
            (" (enchant)", ModLineSource::Enchant, 0u8),
            (" (rune)", ModLineSource::Rune, 0u8),
            (" (crafted)", ModLineSource::Crafted, 0u8),
            (" (fractured)", ModLineSource::Fractured, 1u8),
            (" (desecrated)", ModLineSource::Desecrated, 2u8),
            (" (mutated)", ModLineSource::Mutated, 3u8),
            (" (augmented)", src, 0u8),
            (" (unscalable)", src, 0u8),
        ] {
            if trimmed.ends_with(suffix) {
                trimmed.truncate(trimmed.len() - suffix.len());
                trimmed = trimmed.trim_end().to_string();
                if suffix != " (augmented)" && suffix != " (unscalable)" {
                    src = new_src;
                }
                match flag_kind {
                    1 => *fractured = true,
                    2 => *desecrated = true,
                    3 => *corrupted = true,
                    _ => {}
                }
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }

    for suffix in [" - Unscalable Value", " — Unscalable Value"] {
        if trimmed.ends_with(suffix) {
            trimmed.truncate(trimmed.len() - suffix.len());
            trimmed = trimmed.trim_end().to_string();
        }
    }

    if let Some(rest) = trimmed.strip_prefix("Bonded:") {
        trimmed = rest.trim().to_string();
        src = ModLineSource::Rune;
    }

    (trimmed, src, ranges, range_count)
}

fn is_header_spec_line(line: &str) -> bool {
    const PREFIXES: &[&str] = &[
        "Item Class:",
        "Rarity:",
        "Quality:",
        "Quality (",
        "Armour:",
        "Evasion Rating:",
        "Evasion:",
        "Energy Shield:",
        "Ward:",
        "Runic Ward:",
        "Block chance:",
        "Chance to Block:",
        "Physical Damage:",
        "Elemental Damage:",
        "Fire Damage:",
        "Cold Damage:",
        "Lightning Damage:",
        "Chaos Damage:",
        "Critical Hit Chance:",
        "Critical Strike Chance:",
        "Attacks per Second:",
        "Weapon Range:",
        "Reload Time:",
        "Spirit:",
        "Charm Slots:",
        "Item Level:",
        "LevelReq:",
        "Sockets:",
        "Rune:",
        "Requirements:",
        "Requires ",
        "Requires:",
        "Level:",
        "Str:",
        "Dex:",
        "Int:",
        "Implicits:",
        "Unique ID:",
        "Base Type Id:",
        "League:",
        "Source:",
        "Variant:",
        "Selected Variant:",
        "Version:",
        "Selected Version:",
        "Base Variant:",
        "Selected Base Variant:",
        "Crafted:",
        "Prefix:",
        "Suffix:",
        "Catalyst:",
        "CatalystQuality:",
        "Radius:",
        "Limited to:",
        "Talisman Tier:",
        "Note:",
        "Place into ",
        "Right click ",
        "Shift click ",
    ];
    PREFIXES.iter().any(|p| line.starts_with(p))
}

fn is_reminder_line(line: &str) -> bool {
    line.starts_with('(') && line.ends_with(')') && !line.contains("% ")
}

/// Parse a PoE2 `Ctrl+Alt+C` modifier header line such as:
/// `{ Prefix Modifier "Vigorous" (Tier: 1) — Life }`
/// `{ Fractured Suffix Modifier "of the Phoenix" (Tier: 2) — Elemental, Fire, Resistance }`
fn parse_advanced_mod_header(
    line: &str,
    group_id: u16,
    corrupted: &mut bool,
    desecrated: &mut bool,
    fractured: &mut bool,
) -> ParsedAffixHeader {
    let inner = line[2..line.len() - 2].trim();

    // Extract quoted affix name (if any) before inspecting keywords or tag separators
    let (name, after_quote_idx) = if let Some(q1) = inner.find('"') {
        if let Some(q2_rel) = inner[q1 + 1..].find('"') {
            let q2 = q1 + 1 + q2_rel;
            (inner[q1 + 1..q2].trim().to_string(), q2 + 1)
        } else {
            (String::new(), 0)
        }
    } else {
        (String::new(), 0)
    };

    // Split optional trailing tags separated by ` — `, ` – `, or ` - ` after the quoted name
    let tail = &inner[after_quote_idx..];
    let sep_hit = tail
        .find(" \u{2014} ")
        .map(|p| (after_quote_idx + p, " \u{2014} ".len()))
        .or_else(|| {
            tail.find(" \u{2013} ")
                .map(|p| (after_quote_idx + p, " \u{2013} ".len()))
        })
        .or_else(|| tail.find(" - ").map(|p| (after_quote_idx + p, 3usize)));

    let (head_part, tags) = if let Some((sep_pos, sep_len)) = sep_hit {
        let tag_str = &inner[sep_pos + sep_len..];
        let parsed_tags: Vec<String> = tag_str
            .split(',')
            .map(|t| t.trim())
            .filter(|t| !t.is_empty())
            .map(|t| t.to_string())
            .collect();
        (&inner[..sep_pos], parsed_tags)
    } else {
        (inner, Vec::new())
    };

    // Build a version of `head_part` with the quoted name removed so affix names like
    // `"of the Rune"` do not trigger keyword mis-classification.
    let mut no_quote = String::with_capacity(head_part.len());
    let mut in_q = false;
    for ch in head_part.chars() {
        if ch == '"' {
            in_q = !in_q;
            continue;
        }
        if !in_q {
            no_quote.push(ch);
        }
    }
    let low = no_quote.to_ascii_lowercase();

    let extract_paren_u8 = |label: &str| -> Option<u8> {
        let idx = low.find(label)?;
        let rest = &no_quote[idx + label.len()..];
        let end = rest.find(')').unwrap_or(rest.len());
        let val = parse_first_f64(&rest[..end])?;
        if val >= 0.0 && val <= 255.0 {
            Some(val as u8)
        } else {
            None
        }
    };
    let tier = extract_paren_u8("(tier:");
    let rank = extract_paren_u8("(rank:");

    let slot = if low.contains("prefix") {
        Some(AffixSlot::Prefix)
    } else if low.contains("suffix") {
        Some(AffixSlot::Suffix)
    } else {
        None
    };

    let source = if low.contains("rune") || low.contains("soul core") {
        ModLineSource::Rune
    } else if low.contains("enchant") || low.contains("enhancement") {
        ModLineSource::Enchant
    } else if low.contains("implicit") {
        ModLineSource::Implicit
    } else if low.contains("fractured") {
        *fractured = true;
        ModLineSource::Fractured
    } else if low.contains("desecrated") {
        *desecrated = true;
        ModLineSource::Desecrated
    } else if low.contains("crafted") {
        ModLineSource::Crafted
    } else if low.contains("mutated") || low.contains("vaal unique") {
        *corrupted = true;
        ModLineSource::Mutated
    } else {
        ModLineSource::Explicit
    };

    ParsedAffixHeader {
        source,
        slot,
        name,
        tier,
        rank,
        tags,
        group_id,
    }
}

/// Parse a raw PoE2 clipboard item string (copied via `Ctrl+C` in-game, trade2, or PoB2)
/// using `table` and compute local weapon/armour stats + global `poe2_moddb::Mod` structs.
pub fn parse_clipboard_item(table: &TemplateTable, raw_text: &str) -> ParsedItem {
    let raw_lines: Vec<&str> = raw_text
        .lines()
        .map(|l| l.trim())
        .filter(|l| !l.is_empty())
        .collect();

    let mut item_class = String::new();
    let mut rarity = ItemRarity::Rare;
    let mut name = String::new();
    let mut base_name = String::new();
    let mut quality: i32 = 0;
    let mut item_level: u16 = 0;
    let mut socket_count: u8 = 0;
    let mut runes: Vec<String> = Vec::new();
    let mut corrupted = false;
    let mut double_corrupted = false;
    let mut desecrated = false;
    let mut mirrored = false;
    let mut sanctified = false;
    let mut fractured = false;
    let mut unidentified = false;
    let mut req = ItemRequirements::default();
    let mut reported = ReportedHeaderStats::default();
    let mut declared_implicits: Option<usize> = None;

    for &l in &raw_lines {
        if l == "Unidentified" {
            unidentified = true;
        } else if l == "Foil Unique" {
            rarity = ItemRarity::Relic;
        }
    }

    let mut idx = 0usize;
    if idx < raw_lines.len() {
        if let Some(rest) = raw_lines[idx].strip_prefix("Item Class:") {
            item_class = rest.trim().to_string();
            idx += 1;
        }
    }
    if idx < raw_lines.len() {
        if let Some(rest) = raw_lines[idx].strip_prefix("Rarity:") {
            let r_up = rest.trim().to_ascii_uppercase();
            rarity = match r_up.as_str() {
                "NORMAL" => ItemRarity::Normal,
                "MAGIC" => ItemRarity::Magic,
                "RARE" => ItemRarity::Rare,
                "UNIQUE" => {
                    if rarity == ItemRarity::Relic {
                        ItemRarity::Relic
                    } else {
                        ItemRarity::Unique
                    }
                }
                "RELIC" => ItemRarity::Relic,
                _ => ItemRarity::Rare,
            };
            idx += 1;
        }
    }
    if idx < raw_lines.len() && raw_lines[idx] == "--------" {
        idx += 1;
    }

    // Parse name + base type lines before the first separator or spec header
    if idx < raw_lines.len() && raw_lines[idx] != "--------" && !is_header_spec_line(raw_lines[idx]) {
        if matches!(rarity, ItemRarity::Normal | ItemRarity::Magic) || unidentified {
            name = raw_lines[idx].to_string();
            base_name = raw_lines[idx]
                .strip_prefix("Superior ")
                .unwrap_or(raw_lines[idx])
                .to_string();
            idx += 1;
        } else {
            name = raw_lines[idx].to_string();
            idx += 1;
            if idx < raw_lines.len()
                && raw_lines[idx] != "--------"
                && !is_header_spec_line(raw_lines[idx])
            {
                base_name = raw_lines[idx]
                    .strip_prefix("Superior ")
                    .unwrap_or(raw_lines[idx])
                    .to_string();
                idx += 1;
            } else {
                base_name = name.clone();
            }
        }
    }

    // Track sections separated by `--------`
    let has_separators = raw_lines[idx..].iter().any(|&l| l == "--------");
    let mut section_idx: u16 = 0;
    let mut in_requirements = false;
    let mut pending_adv_source: Option<ModLineSource> = None;
    let mut pending_header_idx: Option<usize> = None;
    let mut affix_headers: Vec<ParsedAffixHeader> = Vec::new();
    let mut raw_mod_cands: Vec<RawModCandidate> = Vec::new();
    let mut xml_mod_ranges: Vec<(usize, f64)> = Vec::new();
    let mut implicit_countdown: usize = 0;

    while idx < raw_lines.len() {
        let line = raw_lines[idx];
        idx += 1;

        if line == "--------" {
            in_requirements = false;
            pending_adv_source = None;
            pending_header_idx = None;
            section_idx = section_idx.saturating_add(1);
            continue;
        }

        // Status tags anywhere in the item
        match line {
            "Corrupted" => {
                corrupted = true;
                continue;
            }
            "Twice Corrupted" => {
                corrupted = true;
                double_corrupted = true;
                continue;
            }
            "Mirrored" => {
                mirrored = true;
                continue;
            }
            "Sanctified" => {
                sanctified = true;
                continue;
            }
            "Desecrated" | "Desecrated Prefix" | "Desecrated Suffix" => {
                desecrated = true;
                continue;
            }
            "Fractured Item" => {
                fractured = true;
                continue;
            }
            "Unidentified" => {
                unidentified = true;
                continue;
            }
            "Split" | "Foil Unique" => {
                continue;
            }
            _ => {}
        }

        // Advanced copy header lines `{ Prefix Modifier "Vigorous" (Tier: 1) — Life }`
        if line.starts_with("{ ") && line.ends_with(" }") {
            let group_id = affix_headers.len() as u16;
            let hdr = parse_advanced_mod_header(
                line,
                group_id,
                &mut corrupted,
                &mut desecrated,
                &mut fractured,
            );
            pending_adv_source = Some(hdr.source);
            affix_headers.push(hdr);
            pending_header_idx = Some(affix_headers.len() - 1);
            continue;
        }

        // Requirements block
        if line == "Requirements:" {
            in_requirements = true;
            continue;
        }
        if in_requirements {
            if let Some(rest) = line.strip_prefix("Level:") {
                if let Some(v) = parse_first_f64(rest) {
                    req.level = v as u16;
                }
                continue;
            } else if let Some(rest) = line.strip_prefix("Str:") {
                if let Some(v) = parse_first_f64(rest) {
                    req.str_req = v as u16;
                }
                continue;
            } else if let Some(rest) = line.strip_prefix("Dex:") {
                if let Some(v) = parse_first_f64(rest) {
                    req.dex_req = v as u16;
                }
                continue;
            } else if let Some(rest) = line.strip_prefix("Int:") {
                if let Some(v) = parse_first_f64(rest) {
                    req.int_req = v as u16;
                }
                continue;
            }
        }

        // Inline requirements line `Requires Level 64, 115 Dex, 50 Int`
        if line.starts_with("Requires Level ") || line.starts_with("Requires: Level ") {
            if let Some(v) = parse_first_f64(line) {
                req.level = v as u16;
            }
            let parts: Vec<&str> = line.split(',').collect();
            for p in parts.iter().skip(1) {
                let p_low = p.to_ascii_lowercase();
                if let Some(v) = parse_first_f64(p) {
                    if p_low.contains("str") {
                        req.str_req = v as u16;
                    } else if p_low.contains("dex") {
                        req.dex_req = v as u16;
                    } else if p_low.contains("int") {
                        req.int_req = v as u16;
                    }
                }
            }
            continue;
        }

        // Header / metadata spec lines
        if let Some(rest) = line.strip_prefix("Quality:") {
            if let Some(v) = parse_first_f64(rest) {
                quality = v as i32;
            }
            continue;
        }
        if let Some(rest) = line.strip_prefix("Item Level:") {
            if let Some(v) = parse_first_f64(rest) {
                item_level = v as u16;
            }
            continue;
        }
        if let Some(rest) = line.strip_prefix("LevelReq:") {
            if let Some(v) = parse_first_f64(rest) {
                req.level = v as u16;
            }
            continue;
        }
        if let Some(rest) = line.strip_prefix("Sockets:") {
            let mut count = 0u8;
            for b in rest.bytes() {
                if b == b'S' {
                    count = count.saturating_add(1);
                }
            }
            socket_count = count;
            continue;
        }
        if let Some(rest) = line.strip_prefix("Rune:") {
            let rname = rest.trim();
            if !rname.is_empty() && rname != "None" {
                runes.push(rname.to_string());
            }
            continue;
        }
        if let Some(rest) = line.strip_prefix("Implicits:") {
            if let Some(v) = parse_first_f64(rest) {
                let n = if v > 0.0 { v as usize } else { 0 };
                declared_implicits = Some(n);
                implicit_countdown = n;
            }
            continue;
        }
        if let Some(rest) = line.strip_prefix("Armour:") {
            reported.armour = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line
            .strip_prefix("Evasion Rating:")
            .or_else(|| line.strip_prefix("Evasion:"))
        {
            reported.evasion = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line.strip_prefix("Energy Shield:") {
            reported.energy_shield = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line
            .strip_prefix("Runic Ward:")
            .or_else(|| line.strip_prefix("Ward:"))
        {
            reported.ward = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line
            .strip_prefix("Block chance:")
            .or_else(|| line.strip_prefix("Chance to Block:"))
        {
            reported.block_chance = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line.strip_prefix("Physical Damage:") {
            if let Some((lo, hi)) = parse_range_pair(rest) {
                reported.phys_min = Some(lo);
                reported.phys_max = Some(hi);
            }
            continue;
        }
        if let Some(rest) = line.strip_prefix("Attacks per Second:") {
            reported.attack_rate = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line
            .strip_prefix("Critical Hit Chance:")
            .or_else(|| line.strip_prefix("Critical Strike Chance:"))
        {
            reported.crit_chance = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line.strip_prefix("Weapon Range:") {
            reported.weapon_range = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line.strip_prefix("Reload Time:") {
            reported.reload_time = parse_first_f64(rest);
            continue;
        }
        if let Some(rest) = line.strip_prefix("Spirit:") {
            if let Some(v) = parse_first_f64(rest) {
                reported.spirit = Some(v as i32);
            }
            continue;
        }
        if line.starts_with('<') && line.ends_with('>') {
            if line.contains("ModRange") {
                if let Some(pair) = parse_xml_mod_range(line) {
                    xml_mod_ranges.push(pair);
                }
            }
            continue;
        }

        if is_header_spec_line(line) || is_reminder_line(line) {
            continue;
        }

        // Determine mod source (implicit / enchant / rune / explicit)
        let default_src = if let Some(s) = pending_adv_source {
            s
        } else if declared_implicits.is_some() && implicit_countdown > 0 {
            implicit_countdown -= 1;
            ModLineSource::Implicit
        } else {
            ModLineSource::Explicit
        };

        let (cleaned, src, ranges, range_count) = strip_curly_and_trailing_flags(
            line,
            default_src,
            &mut corrupted,
            &mut desecrated,
            &mut fractured,
        );
        if cleaned.is_empty() {
            continue;
        }

        raw_mod_cands.push(RawModCandidate {
            text: cleaned,
            source: src,
            section_idx,
            header_idx: pending_header_idx,
            ranges,
            range_count,
        });
    }

    // Apply PoB2 XML `{range:...}` / `<ModRange>` interpolation to `(min-max)` roll templates
    for (idx_cand, cand) in raw_mod_cands.iter_mut().enumerate() {
        if cand.text.as_bytes().contains(&b'(') {
            let line_no = idx_cand + 1;
            if cand.range_count > 0 {
                cand.text = apply_pob_ranges(&cand.text, &cand.ranges[..cand.range_count as usize]);
            } else if let Some(&(_, r)) = xml_mod_ranges.iter().find(|&&(id, _)| id == line_no) {
                cand.text = apply_pob_ranges(&cand.text, &[r]);
            } else {
                cand.text = apply_pob_ranges(&cand.text, &[0.5]);
            }
        }
    }

    // Resolve BaseItemDef
    let req_lvl_opt = if req.level > 0 {
        Some(req.level as u8)
    } else {
        None
    };
    let base_opt = if matches!(rarity, ItemRarity::Normal | ItemRarity::Magic) {
        table.find_base_in_magic_name(&base_name, req_lvl_opt, &item_class)
    } else {
        table
            .find_base(&base_name, req_lvl_opt, &item_class)
            .or_else(|| table.find_base_in_magic_name(&base_name, req_lvl_opt, &item_class))
    };

    if let Some(b) = base_opt {
        base_name = b.name.clone();
        if req.level == 0 {
            req.level = b.req_level as u16;
        }
        if req.str_req == 0 {
            req.str_req = b.req_str;
        }
        if req.dex_req == 0 {
            req.dex_req = b.req_dex;
        }
        if req.int_req == 0 {
            req.int_req = b.req_int;
        }
    }

    // If PoB2-style `Rune: <Name>` lines were specified without inline `(rune)` mod lines,
    // expand those runes from `ModRunes`!
    let has_inline_rune_lines = raw_mod_cands
        .iter()
        .any(|c| c.source == ModLineSource::Rune);
    if !runes.is_empty() && !has_inline_rune_lines {
        for rname in &runes {
            if let Some(rdef) = table.find_rune(rname) {
                for rline in table.rune_lines_for_base(rdef, base_opt, &item_class) {
                    let (cleaned, _, ranges, range_count) = strip_curly_and_trailing_flags(
                        rline,
                        ModLineSource::Rune,
                        &mut corrupted,
                        &mut desecrated,
                        &mut fractured,
                    );
                    if !cleaned.is_empty() {
                        let resolved = if range_count > 0 {
                            apply_pob_ranges(&cleaned, &ranges[..range_count as usize])
                        } else {
                            apply_pob_ranges(&cleaned, &[0.5])
                        };
                        raw_mod_cands.push(RawModCandidate {
                            text: resolved,
                            source: ModLineSource::Rune,
                            section_idx: u16::MAX,
                            header_idx: None,
                            ranges,
                            range_count,
                        });
                    }
                }
            }
        }
    }

    // Match every mod line against the compressed Radix Trie (with 2-line split join support)
    let mut working_mods: Vec<WorkingMod> = Vec::new();
    let mut tags: Vec<ModTag> = Vec::new();
    let mut matched_lines: Vec<MatchedModLine> = Vec::new();
    let mut raw_unrecognized: Vec<(u16, ModLineSource, String)> = Vec::new();
    let mut last_real_mod_section: Option<u16> = None;

    let mut ci = 0usize;
    while ci < raw_mod_cands.len() {
        let cand = &raw_mod_cands[ci];
        let matched = if let Some(m) = table.match_mod_line(&cand.text) {
            Some((m, cand.text.clone(), 1usize))
        } else if ci + 1 < raw_mod_cands.len()
            && raw_mod_cands[ci + 1].section_idx == cand.section_idx
        {
            let mut combined = String::with_capacity(cand.text.len() + raw_mod_cands[ci + 1].text.len() + 1);
            combined.push_str(&cand.text);
            combined.push(' ');
            combined.push_str(&raw_mod_cands[ci + 1].text);
            table
                .match_mod_line(&combined)
                .map(|m| (m, combined, 2usize))
        } else {
            None
        };

        if let Some(((tpl_idx, nums, _num_count), matched_text, step)) = matched {
            let tpl: &TemplateRecord = &table.decoded.templates[tpl_idx as usize];
            let norm_key = table.decoded.template_keys[tpl_idx as usize].clone();
            let line_idx = matched_lines.len() as u16;
            let mod_start_out = working_mods.len();

            // Track latest section with real item mods (never let `Grants Skill:` or expanded runes close explicits)
            let is_grants_skill = norm_key.starts_with("grants skill:");
            if cand.section_idx != u16::MAX
                && !is_grants_skill
                && !matches!(
                    cand.source,
                    ModLineSource::Implicit | ModLineSource::Enchant | ModLineSource::Rune
                )
            {
                last_real_mod_section = Some(match last_real_mod_section {
                    Some(prev) if prev > cand.section_idx => prev,
                    _ => cand.section_idx,
                });
            }

            let m_start = tpl.mod_start as usize;
            let m_end = m_start + tpl.mod_len as usize;
            for md in &table.decoded.mod_defs[m_start..m_end] {
                let val = md.eval_value(&nums);
                let tag_off = tags.len() as u32;
                let t_start = md.tag_start as usize;
                let t_end = t_start + md.tag_len as usize;
                for td in &table.decoded.tag_defs[t_start..t_end] {
                    tags.push(td.materialize(&nums));
                }
                let mut m = Mod::new(
                    md.stat_id,
                    ModType::from_u8(md.mod_type),
                    val,
                    md.flags,
                    md.kw_flags as u64,
                    0,
                );
                if md.tag_len > 0 {
                    m = m.with_tags(tag_off, md.tag_len);
                }
                working_mods.push(WorkingMod {
                    mod_entry: m,
                    has_global: md.has_global,
                    consumed_local: false,
                    line_idx,
                });
            }

            let mod_len_out = working_mods.len() - mod_start_out;
            let roll_ranges = extract_roll_ranges(&matched_text);
            let (affix_slot, affix_name, tier, rank, affix_tags, affix_group_id) =
                match cand.header_idx.and_then(|hi| affix_headers.get(hi)) {
                    Some(h) => (
                        h.slot,
                        h.name.clone(),
                        h.tier,
                        h.rank,
                        h.tags.clone(),
                        Some(h.group_id),
                    ),
                    None => (None, String::new(), None, None, Vec::new(), None),
                };
            matched_lines.push(MatchedModLine {
                raw_line: matched_text,
                normalized_key: norm_key,
                source: cand.source,
                template_idx: tpl_idx,
                mod_start: mod_start_out,
                mod_len: mod_len_out,
                is_local_only: false,
                has_list_mod: tpl.has_list(),
                has_unsupported_tag: tpl.has_unsup_tag(),
                affix_slot,
                affix_name,
                tier,
                rank,
                affix_tags,
                affix_group_id,
                roll_ranges,
            });
            ci += step;
        } else {
            // Defer filtering so trailing Unique flavour-text sections (after real mods and with
            // zero matched templates) are skipped without ever dropping real mod sections.
            raw_unrecognized.push((cand.section_idx, cand.source, cand.text.clone()));
            ci += 1;
        }
    }

    let is_unique_with_seps = has_separators && matches!(rarity, ItemRarity::Unique | ItemRarity::Relic);
    let mut unrecognized_lines: Vec<String> = Vec::new();
    for (sec, src, text) in raw_unrecognized {
        let is_trailing_flavour = is_unique_with_seps
            && src == ModLineSource::Explicit
            && matches!(last_real_mod_section, Some(last_sec) if sec > last_sec);
        if !is_trailing_flavour {
            unrecognized_lines.push(text);
        }
    }

    // Compute local weaponData / armourData (consuming local mods out of global `mods`!)
    let (final_quality, mut weapon_data, mut armour_data, mut spirit_val) =
        if let Some(base) = base_opt {
            compute_local_data(base, quality, &table.local_ids, &mut working_mods)
        } else {
            (quality, None, None, reported.spirit)
        };

    // Fallback to clipboard-reported stats if base wasn't in `table.bases`
    if weapon_data.is_none()
        && (reported.phys_min.is_some()
            || reported.attack_rate.is_some()
            || reported.crit_chance.is_some())
    {
        let pmin = reported.phys_min.unwrap_or(0.0);
        let pmax = reported.phys_max.unwrap_or(0.0);
        let aps = reported.attack_rate.unwrap_or(1.0);
        let pdps = (pmin + pmax) * 0.5 * aps;
        weapon_data = Some(WeaponData {
            phys_min: pmin,
            phys_max: pmax,
            attack_rate: aps,
            crit_chance: reported.crit_chance.unwrap_or(5.0),
            range: reported.weapon_range.unwrap_or(0.0),
            reload_time: reported.reload_time.unwrap_or(0.0),
            phys_dps: pdps,
            total_dps: pdps,
            ..WeaponData::default()
        });
    }
    if armour_data.is_none()
        && (reported.armour.is_some()
            || reported.evasion.is_some()
            || reported.energy_shield.is_some()
            || reported.ward.is_some())
    {
        armour_data = Some(ArmourData {
            armour: reported.armour.unwrap_or(0.0),
            evasion: reported.evasion.unwrap_or(0.0),
            energy_shield: reported.energy_shield.unwrap_or(0.0),
            ward: reported.ward.unwrap_or(0.0),
            block_chance: reported.block_chance.unwrap_or(0.0),
            ..ArmourData::default()
        });
    }
    if spirit_val.is_none() {
        spirit_val = reported.spirit;
    }

    // Annotate matched lines that were purely consumed locally
    for (li, ml) in matched_lines.iter_mut().enumerate() {
        if ml.mod_len > 0 {
            let all_local = working_mods[ml.mod_start..ml.mod_start + ml.mod_len]
                .iter()
                .all(|wm| wm.line_idx as usize == li && wm.consumed_local);
            ml.is_local_only = all_local;
        }
    }

    let all_mods: Vec<Mod> = working_mods.iter().map(|wm| wm.mod_entry).collect();
    let global_mods: Vec<Mod> = working_mods
        .iter()
        .filter(|wm| !wm.consumed_local)
        .map(|wm| wm.mod_entry)
        .collect();

    let (item_type, sub_type) = match base_opt {
        Some(b) => (b.item_type.clone(), b.sub_type.clone()),
        None => (item_class.clone(), String::new()),
    };

    let has_advanced_mod_info = !affix_headers.is_empty();
    let (prefix_count, suffix_count, open_prefixes, open_suffixes) = if has_advanced_mod_info {
        let p_cnt = affix_headers
            .iter()
            .filter(|h| h.slot == Some(AffixSlot::Prefix))
            .count() as u8;
        let s_cnt = affix_headers
            .iter()
            .filter(|h| h.slot == Some(AffixSlot::Suffix))
            .count() as u8;
        let is_jewel = item_class.to_ascii_lowercase().contains("jewel")
            || item_type.to_ascii_lowercase().contains("jewel");
        let max_each: Option<u8> = match rarity {
            ItemRarity::Magic => Some(1),
            ItemRarity::Rare => Some(if is_jewel { 2 } else { 3 }),
            _ => None,
        };
        let (op, os) = match max_each {
            Some(cap) => (
                Some(cap.saturating_sub(p_cnt)),
                Some(cap.saturating_sub(s_cnt)),
            ),
            None => (None, None),
        };
        (Some(p_cnt), Some(s_cnt), op, os)
    } else {
        (None, None, None, None)
    };

    ParsedItem {
        item_class,
        rarity,
        name,
        base_name,
        item_type,
        sub_type,
        quality: final_quality,
        item_level,
        socket_count,
        runes,
        spirit: spirit_val,
        corrupted,
        double_corrupted,
        desecrated,
        mirrored,
        sanctified,
        fractured,
        unidentified,
        has_advanced_mod_info,
        prefix_count,
        suffix_count,
        open_prefixes,
        open_suffixes,
        affix_headers,
        requirements: req,
        weapon_data,
        armour_data,
        mods: global_mods,
        tags,
        all_mods,
        matched_lines,
        unrecognized_lines,
    }
}
