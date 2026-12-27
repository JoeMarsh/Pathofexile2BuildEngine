//! Zero-dependency `#![no_std]` + `alloc` JSON serializer for `ParsedItem` and upgrade reports.

use alloc::string::String;
use core::fmt::Write;
use poe2_moddb::ModType;

use crate::parser::{ParsedItem, TemplateTable};

pub struct JsonWriter {
    pub buf: String,
}

impl JsonWriter {
    pub fn with_capacity(cap: usize) -> Self {
        Self {
            buf: String::with_capacity(cap),
        }
    }

    pub fn push_str_escaped(&mut self, s: &str) {
        self.buf.push('"');
        for ch in s.chars() {
            match ch {
                '"' => self.buf.push_str("\\\""),
                '\\' => self.buf.push_str("\\\\"),
                '\n' => self.buf.push_str("\\n"),
                '\r' => self.buf.push_str("\\r"),
                '\t' => self.buf.push_str("\\t"),
                c if (c as u32) < 0x20 => {
                    let _ = write!(self.buf, "\\u{:04x}", c as u32);
                }
                c => self.buf.push(c),
            }
        }
        self.buf.push('"');
    }

    pub fn push_f64(&mut self, v: f64) {
        if !v.is_finite() {
            self.buf.push_str("0");
            return;
        }
        let rounded = poe2_moddb::math_nostd::pob_round(v);
        if poe2_moddb::math_nostd::f64_abs(v - rounded) < 1e-9
            && poe2_moddb::math_nostd::f64_abs(rounded) < 1e15
        {
            let _ = write!(self.buf, "{}", rounded as i64);
        } else {
            // Trim trailing zeros after decimal point for clean compact JSON
            let mut tmp = String::with_capacity(24);
            let _ = write!(tmp, "{:.6}", v);
            let trimmed = tmp.trim_end_matches('0').trim_end_matches('.');
            if trimmed == "-0" || trimmed.is_empty() {
                self.buf.push('0');
            } else {
                self.buf.push_str(trimmed);
            }
        }
    }

    pub fn push_bool(&mut self, v: bool) {
        self.buf.push_str(if v { "true" } else { "false" });
    }

    pub fn push_u64(&mut self, v: u64) {
        let _ = write!(self.buf, "{}", v);
    }

    pub fn push_i64(&mut self, v: i64) {
        let _ = write!(self.buf, "{}", v);
    }

    pub fn key(&mut self, k: &str) {
        self.push_str_escaped(k);
        self.buf.push(':');
    }
}

fn mod_type_str(mt: ModType) -> &'static str {
    match mt {
        ModType::Base => "BASE",
        ModType::Inc => "INC",
        ModType::More => "MORE",
        ModType::Override => "OVERRIDE",
        ModType::Flag => "FLAG",
        ModType::Max => "MAX",
        ModType::Min => "MIN",
        ModType::List => "LIST",
        ModType::Unsupported => "UNSUPPORTED",
    }
}

pub fn parsed_item_to_json(table: &TemplateTable, item: &ParsedItem) -> String {
    let mut w = JsonWriter::with_capacity(2048);
    w.buf.push('{');

    w.key("item_class");
    w.push_str_escaped(&item.item_class);
    w.buf.push(',');

    w.key("rarity");
    w.push_str_escaped(item.rarity.as_str());
    w.buf.push(',');

    w.key("name");
    w.push_str_escaped(&item.name);
    w.buf.push(',');

    w.key("base_name");
    w.push_str_escaped(&item.base_name);
    w.buf.push(',');

    w.key("item_type");
    w.push_str_escaped(&item.item_type);
    w.buf.push(',');

    w.key("sub_type");
    w.push_str_escaped(&item.sub_type);
    w.buf.push(',');

    w.key("quality");
    w.push_i64(item.quality as i64);
    w.buf.push(',');

    w.key("item_level");
    w.push_u64(item.item_level as u64);
    w.buf.push(',');

    w.key("sockets");
    w.push_u64(item.socket_count as u64);
    w.buf.push(',');

    w.key("runes");
    w.buf.push('[');
    for (i, r) in item.runes.iter().enumerate() {
        if i > 0 {
            w.buf.push(',');
        }
        w.push_str_escaped(r);
    }
    w.buf.push_str("],");

    w.key("spirit");
    match item.spirit {
        Some(sp) => w.push_i64(sp as i64),
        None => w.buf.push_str("null"),
    }
    w.buf.push(',');

    w.key("corrupted");
    w.push_bool(item.corrupted);
    w.buf.push(',');
    w.key("double_corrupted");
    w.push_bool(item.double_corrupted);
    w.buf.push(',');
    w.key("desecrated");
    w.push_bool(item.desecrated);
    w.buf.push(',');
    w.key("mirrored");
    w.push_bool(item.mirrored);
    w.buf.push(',');
    w.key("sanctified");
    w.push_bool(item.sanctified);
    w.buf.push(',');
    w.key("fractured");
    w.push_bool(item.fractured);
    w.buf.push(',');
    w.key("has_advanced_mod_info");
    w.push_bool(item.has_advanced_mod_info);
    w.buf.push(',');
    w.key("prefix_count");
    match item.prefix_count {
        Some(v) => w.push_u64(v as u64),
        None => w.buf.push_str("null"),
    }
    w.buf.push(',');
    w.key("suffix_count");
    match item.suffix_count {
        Some(v) => w.push_u64(v as u64),
        None => w.buf.push_str("null"),
    }
    w.buf.push(',');
    w.key("open_prefixes");
    match item.open_prefixes {
        Some(v) => w.push_u64(v as u64),
        None => w.buf.push_str("null"),
    }
    w.buf.push(',');
    w.key("open_suffixes");
    match item.open_suffixes {
        Some(v) => w.push_u64(v as u64),
        None => w.buf.push_str("null"),
    }
    w.buf.push(',');

    w.key("requirements");
    w.buf.push('{');
    w.key("level");
    w.push_u64(item.requirements.level as u64);
    w.buf.push(',');
    w.key("str");
    w.push_u64(item.requirements.str_req as u64);
    w.buf.push(',');
    w.key("dex");
    w.push_u64(item.requirements.dex_req as u64);
    w.buf.push(',');
    w.key("int");
    w.push_u64(item.requirements.int_req as u64);
    w.buf.push_str("},");

    w.key("weapon_data");
    if let Some(ref wd) = item.weapon_data {
        w.buf.push('{');
        w.key("phys_min");
        w.push_f64(wd.phys_min);
        w.buf.push(',');
        w.key("phys_max");
        w.push_f64(wd.phys_max);
        w.buf.push(',');
        w.key("fire_min");
        w.push_f64(wd.fire_min);
        w.buf.push(',');
        w.key("fire_max");
        w.push_f64(wd.fire_max);
        w.buf.push(',');
        w.key("cold_min");
        w.push_f64(wd.cold_min);
        w.buf.push(',');
        w.key("cold_max");
        w.push_f64(wd.cold_max);
        w.buf.push(',');
        w.key("light_min");
        w.push_f64(wd.light_min);
        w.buf.push(',');
        w.key("light_max");
        w.push_f64(wd.light_max);
        w.buf.push(',');
        w.key("chaos_min");
        w.push_f64(wd.chaos_min);
        w.buf.push(',');
        w.key("chaos_max");
        w.push_f64(wd.chaos_max);
        w.buf.push(',');
        w.key("attack_speed_inc");
        w.push_f64(wd.attack_speed_inc);
        w.buf.push(',');
        w.key("attack_rate");
        w.push_f64(wd.attack_rate);
        w.buf.push(',');
        w.key("crit_chance");
        w.push_f64(wd.crit_chance);
        w.buf.push(',');
        w.key("range");
        w.push_f64(wd.range);
        w.buf.push(',');
        w.key("reload_time");
        w.push_f64(wd.reload_time);
        w.buf.push(',');
        w.key("phys_dps");
        w.push_f64(wd.phys_dps);
        w.buf.push(',');
        w.key("ele_dps");
        w.push_f64(wd.ele_dps);
        w.buf.push(',');
        w.key("chaos_dps");
        w.push_f64(wd.chaos_dps);
        w.buf.push(',');
        w.key("total_dps");
        w.push_f64(wd.total_dps);
        w.buf.push('}');
    } else {
        w.buf.push_str("null");
    }
    w.buf.push(',');

    w.key("armour_data");
    if let Some(ref ad) = item.armour_data {
        w.buf.push('{');
        w.key("armour_base");
        w.push_f64(ad.armour_base);
        w.buf.push(',');
        w.key("armour");
        w.push_f64(ad.armour);
        w.buf.push(',');
        w.key("evasion_base");
        w.push_f64(ad.evasion_base);
        w.buf.push(',');
        w.key("evasion");
        w.push_f64(ad.evasion);
        w.buf.push(',');
        w.key("energy_shield_base");
        w.push_f64(ad.energy_shield_base);
        w.buf.push(',');
        w.key("energy_shield");
        w.push_f64(ad.energy_shield);
        w.buf.push(',');
        w.key("ward_base");
        w.push_f64(ad.ward_base);
        w.buf.push(',');
        w.key("ward");
        w.push_f64(ad.ward);
        w.buf.push(',');
        w.key("block_chance");
        w.push_f64(ad.block_chance);
        w.buf.push(',');
        w.key("movement_penalty");
        w.push_f64(ad.movement_penalty);
        w.buf.push('}');
    } else {
        w.buf.push_str("null");
    }
    w.buf.push(',');

    w.key("mods");
    w.buf.push('[');
    for (i, m) in item.mods.iter().enumerate() {
        if i > 0 {
            w.buf.push(',');
        }
        w.buf.push('{');
        w.key("stat_id");
        w.push_u64(m.stat_id as u64);
        w.buf.push(',');
        w.key("stat");
        w.push_str_escaped(table.stat_name(m.stat_id));
        w.buf.push(',');
        w.key("type");
        w.push_str_escaped(mod_type_str(m.kind()));
        w.buf.push(',');
        w.key("value");
        w.push_f64(m.value);
        w.buf.push(',');
        w.key("flags");
        w.push_u64(m.flags);
        w.buf.push(',');
        w.key("kw_flags");
        w.push_u64(m.kw_flags as u64);
        w.buf.push(',');
        w.key("tag_len");
        w.push_u64(m.tag_len as u64);
        w.buf.push('}');
    }
    w.buf.push_str("],");

    w.key("matched_lines");
    w.buf.push('[');
    for (i, ml) in item.matched_lines.iter().enumerate() {
        if i > 0 {
            w.buf.push(',');
        }
        w.buf.push('{');
        w.key("line");
        w.push_str_escaped(&ml.raw_line);
        w.buf.push(',');
        w.key("template");
        w.push_str_escaped(&ml.normalized_key);
        w.buf.push(',');
        w.key("source");
        w.push_str_escaped(ml.source.as_str());
        w.buf.push(',');
        w.key("mod_count");
        w.push_u64(ml.mod_len as u64);
        w.buf.push(',');
        w.key("is_local_only");
        w.push_bool(ml.is_local_only);
        w.buf.push(',');
        w.key("has_list_mod");
        w.push_bool(ml.has_list_mod);
        w.buf.push(',');
        w.key("affix_slot");
        match ml.affix_slot {
            Some(s) => w.push_str_escaped(s.as_str()),
            None => w.buf.push_str("null"),
        }
        w.buf.push(',');
        w.key("affix_name");
        w.push_str_escaped(&ml.affix_name);
        w.buf.push(',');
        w.key("tier");
        match ml.tier {
            Some(t) => w.push_u64(t as u64),
            None => w.buf.push_str("null"),
        }
        w.buf.push(',');
        w.key("rank");
        match ml.rank {
            Some(r) => w.push_u64(r as u64),
            None => w.buf.push_str("null"),
        }
        w.buf.push(',');
        w.key("affix_group_id");
        match ml.affix_group_id {
            Some(g) => w.push_u64(g as u64),
            None => w.buf.push_str("null"),
        }
        w.buf.push(',');
        w.key("affix_tags");
        w.buf.push('[');
        for (ti, tag) in ml.affix_tags.iter().enumerate() {
            if ti > 0 {
                w.buf.push(',');
            }
            w.push_str_escaped(tag);
        }
        w.buf.push_str("],");
        w.key("roll_ranges");
        w.buf.push('[');
        for (ri, rr) in ml.roll_ranges.iter().enumerate() {
            if ri > 0 {
                w.buf.push(',');
            }
            w.buf.push('{');
            w.key("value");
            w.push_f64(rr.value);
            w.buf.push(',');
            w.key("min");
            w.push_f64(rr.min);
            w.buf.push(',');
            w.key("max");
            w.push_f64(rr.max);
            w.buf.push(',');
            w.key("roll_pct");
            w.push_f64(rr.roll_pct());
            w.buf.push('}');
        }
        w.buf.push(']');
        w.buf.push('}');
    }
    w.buf.push_str("],");

    w.key("unrecognized_lines");
    w.buf.push('[');
    for (i, u) in item.unrecognized_lines.iter().enumerate() {
        if i > 0 {
            w.buf.push(',');
        }
        w.push_str_escaped(u);
    }
    w.buf.push(']');

    w.buf.push('}');
    w.buf
}
