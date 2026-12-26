//! `#![no_std]` + `alloc` PoE2 Trade Paste-Checker powered by an auto-generated
//! `#`-normalized Radix Trie extracted directly from PoB2 Preview data.

#![no_std]

extern crate alloc;

#[cfg(test)]
extern crate std;

pub mod binary;
pub mod json_out;
pub mod local_calc;
pub mod parser;
pub mod trie;

pub use binary::{
    decode_binary, BaseArmourStats, BaseItemDef, BaseWeaponStats, DecodeError, DecodedTable,
    RuneDef, RuneSlotDef, TemplateModDef, TemplateRecord, TemplateTagDef, BIN_MAGIC, BIN_VERSION,
};
pub use json_out::{parsed_item_to_json, JsonWriter};
pub use local_calc::{ArmourData, LocalStatIds, WeaponData};
pub use parser::{
    parse_clipboard_item, ItemRarity, ItemRequirements, MatchedModLine, ModLineSource, ParsedItem,
    TemplateTable,
};
pub use trie::{normalize_and_capture, strip_advanced_roll_annotations, NormalizedLine, RadixTrie};

#[cfg(test)]
mod tests {
    use super::*;
    use poe2_moddb::ModType;

    const EMBEDDED_BIN: &[u8] = include_bytes!("../../../data/paste_templates.bin");

    fn load_table() -> TemplateTable {
        TemplateTable::from_bytes(EMBEDDED_BIN).expect("decode paste_templates.bin")
    }

    #[test]
    fn test_decode_and_trie_size() {
        let tbl = load_table();
        assert!(tbl.template_count() >= 5000, "got {}", tbl.template_count());
        assert!(tbl.decoded.bases.len() >= 1500);
        assert!(tbl.decoded.runes.len() >= 300);
        assert!(tbl.trie.node_count() > 1000);
    }

    #[test]
    fn test_normalize_preserves_signs_decimals_and_ranges() {
        let a = normalize_and_capture("+45 to maximum Life");
        assert_eq!(a.key, "+# to maximum life");
        assert_eq!(a.num_count, 1);
        assert_eq!(a.nums[0], 45.0);

        let b = normalize_and_capture("-20% to all Elemental Resistances");
        assert_eq!(b.key, "-#% to all elemental resistances");
        assert_eq!(b.num_count, 1);
        assert_eq!(b.nums[0], 20.0);

        let c = normalize_and_capture("Adds 14 to 29 Fire Damage to Attacks");
        assert_eq!(c.key, "adds # to # fire damage to attacks");
        assert_eq!(c.num_count, 2);
        assert_eq!(c.nums[0], 14.0);
        assert_eq!(c.nums[1], 29.0);

        let d = normalize_and_capture("Regenerate 1.25% of maximum Life per second");
        assert_eq!(d.key, "regenerate #% of maximum life per second");
        assert_eq!(d.num_count, 1);
        assert!((d.nums[0] - 1.25).abs() < 1e-9);

        // Advanced copy roll annotations stripped cleanly
        let e = normalize_and_capture("+52(40-59) to maximum Life");
        assert_eq!(e.key, "+# to maximum life");
        assert_eq!(e.nums[0], 52.0);
    }

    #[test]
    fn test_parse_rare_ring_clipboard() {
        let tbl = load_table();
        let raw = "\
Item Class: Rings
Rarity: Rare
Entropy Band
Amethyst Ring
--------
Requirements:
Level: 64
--------
Item Level: 82
--------
+13% to Chaos Resistance (implicit)
--------
+78 to maximum Life
+42% to Fire Resistance
+39% to Cold Resistance
Adds 12 to 24 Lightning Damage to Attacks
+28 to Strength
";
        let item = parse_clipboard_item(&tbl, raw);
        assert_eq!(item.rarity, ItemRarity::Rare);
        assert_eq!(item.name, "Entropy Band");
        assert_eq!(item.base_name, "Amethyst Ring");
        assert_eq!(item.item_level, 82);
        assert!(item.unrecognized_lines.is_empty(), "{:?}", item.unrecognized_lines);
        assert_eq!(item.matched_lines.len(), 6);

        let find_val = |stat: &str, mt: ModType| -> f64 {
            item.mods
                .iter()
                .filter(|m| tbl.stat_name(m.stat_id) == stat && m.kind() == mt)
                .map(|m| m.value)
                .sum()
        };
        assert_eq!(find_val("ChaosResist", ModType::Base), 13.0);
        assert_eq!(find_val("Life", ModType::Base), 78.0);
        assert_eq!(find_val("FireResist", ModType::Base), 42.0);
        assert_eq!(find_val("ColdResist", ModType::Base), 39.0);
        assert_eq!(find_val("LightningMin", ModType::Base), 12.0);
        assert_eq!(find_val("LightningMax", ModType::Base), 24.0);
        assert_eq!(find_val("Str", ModType::Base), 28.0);
    }

    #[test]
    fn test_parse_body_armour_with_runes_and_local_calc() {
        let tbl = load_table();
        let raw = "\
Item Class: Body Armours
Rarity: Rare
Viper Shell
Steel Plate
--------
Quality: +20% (augmented)
--------
Sockets: S S
--------
Item Level: 82
--------
40% increased Armour, Evasion and Energy Shield (rune)
--------
+50 to Armour
60% increased Armour
+120 to maximum Life
+35% to Lightning Resistance
";
        let item = parse_clipboard_item(&tbl, raw);
        assert_eq!(item.base_name, "Steel Plate");
        assert_eq!(item.quality, 20);
        assert_eq!(item.socket_count, 2);
        assert!(item.unrecognized_lines.is_empty(), "{:?}", item.unrecognized_lines);

        // Steel Plate base armour = 228; +50 flat = 278; +60% armour + 40% defences rune = +100% -> 556; * 1.2 quality = 667.2 -> 667
        let ad = item.armour_data.as_ref().expect("armour_data");
        assert_eq!(ad.armour_base, 228.0);
        assert_eq!(ad.armour, 667.0);

        // Local armour/defences mods consumed; global Life & LightningResist remain!
        assert!(item.mods.iter().any(|m| tbl.stat_name(m.stat_id) == "Life" && m.value == 120.0));
        assert!(item.mods.iter().any(|m| tbl.stat_name(m.stat_id) == "LightningResist" && m.value == 35.0));
        assert!(!item.mods.iter().any(|m| tbl.stat_name(m.stat_id) == "Armour"));
    }

    #[test]
    fn test_parse_weapon_local_dps_and_unrecognized_flagging() {
        let tbl = load_table();
        let raw = "\
Item Class: Bows
Rarity: Rare
Blight Horn
Zealot Bow
--------
Quality: +20% (augmented)
--------
Sockets: S S
--------
Item Level: 82
--------
40% increased Physical Damage (rune)
--------
100% increased Physical Damage
Adds 20 to 40 Physical Damage
20% increased Attack Speed
Quantum Warp Drives Reverse Polarity On Leap
--------
Corrupted
";
        let item = parse_clipboard_item(&tbl, raw);
        assert!(item.corrupted);
        assert_eq!(item.unrecognized_lines.len(), 1);
        assert_eq!(
            item.unrecognized_lines[0],
            "Quantum Warp Drives Reverse Polarity On Leap"
        );
        // Zealot Bow: Phys 31-47, APS 1.2, Crit 5.0
        // +20..40 flat => 51..87; +140% phys (100% explicit + 40% rune) => * 2.4; * 1.2 quality => * 2.88
        // min = round(51 * 2.88) = 147, max = round(87 * 2.88) = 251
        // APS = round2(1.2 * 1.2) = 1.44
        let wd = item.weapon_data.as_ref().expect("weapon_data");
        assert_eq!(wd.phys_min, 147.0);
        assert_eq!(wd.phys_max, 251.0);
        assert!((wd.attack_rate - 1.44).abs() < 1e-6);
        assert!(wd.phys_dps > 280.0);
    }

    #[test]
    fn test_signed_fallback_desecrated_mirrored_and_two_line_split() {
        let tbl = load_table();
        let raw = "\
Item Class: Rings
Rarity: Rare
Mirrored Loop
Gold Ring
--------
Item Level: 82
--------
12% increased Rarity of Items found (implicit)
--------
-15% to Fire Resistance
+60 to maximum Life (desecrated)
Enemies take 8% increased Damage for each Elemental Ailment type among
your Ailments on them
--------
Mirrored
";
        let item = parse_clipboard_item(&tbl, raw);
        assert!(item.mirrored);
        assert!(item.desecrated);
        assert!(item.unrecognized_lines.is_empty(), "{:?}", item.unrecognized_lines);
        assert!(item
            .mods
            .iter()
            .any(|m| tbl.stat_name(m.stat_id) == "FireResist" && m.value == -15.0));
        assert!(item
            .mods
            .iter()
            .any(|m| tbl.stat_name(m.stat_id) == "Life" && m.value == 60.0));
    }

    #[test]
    fn test_pob_named_rune_expansion() {
        let tbl = load_table();
        let raw = "\
Rarity: RARE
Iron Cuirass
Quality: 20
Sockets: S S
Rune: Iron Rune
Rune: Iron Rune
Implicits: 0
+50 to maximum Life
";
        let item = parse_clipboard_item(&tbl, raw);
        assert_eq!(item.base_name, "Iron Cuirass");
        assert_eq!(item.runes.len(), 2);
        assert!(item.unrecognized_lines.is_empty(), "{:?}", item.unrecognized_lines);
        // Iron Cuirass base armour = 115; 2x Iron Rune on armour (+20% each = +40% defences) * 1.2 quality
        // round(115 * 1.4 * 1.2) = round(193.2) = 193
        let ad = item.armour_data.as_ref().expect("armour_data");
        assert_eq!(ad.armour_base, 115.0);
        assert!(ad.armour > 150.0, "expected rune-boosted armour, got {}", ad.armour);
    }

    #[test]
    fn test_unique_grants_skill_section_does_not_drop_explicit_mods() {
        let tbl = load_table();
        let gloomform_copy = "\
Item Class: Body Armours
Rarity: Unique
Gloomform
Waxed Jacket
--------
Evasion Rating: 120 (augmented)
Energy Shield: 57 (augmented)
--------
Requirements:
Level: 16
Dex: 20
Int: 20
--------
Item Level: 75
--------
Grants Skill: Level 16 Shadow Illusion
--------
127% increased Evasion and Energy Shield
+11 to Dexterity
+13% to Fire Resistance
20% of Damage is taken from Mana before Life
--------
Fear is not the darkness itself,
but the shape it wears when you blink.
--------
Corrupted
";
        let item = parse_clipboard_item(&tbl, gloomform_copy);
        assert_eq!(item.rarity, ItemRarity::Unique);
        assert_eq!(item.name, "Gloomform");
        assert_eq!(item.base_name, "Waxed Jacket");
        assert!(item.corrupted);
        assert!(
            item.unrecognized_lines.is_empty(),
            "trailing flavour text should be ignored cleanly, got {:?}",
            item.unrecognized_lines
        );

        let ad = item.armour_data.as_ref().expect("armour_data");
        assert_eq!(ad.energy_shield, 57.0);
        assert_eq!(ad.evasion, 120.0);

        assert!(
            item.mods
                .iter()
                .any(|m| tbl.stat_name(m.stat_id) == "FireResist" && m.value == 13.0),
            "expected +13% Fire Resistance on Gloomform"
        );
        assert!(
            item.mods
                .iter()
                .any(|m| tbl.stat_name(m.stat_id) == "Dex" && m.value == 11.0),
            "expected +11 Dexterity on Gloomform"
        );
    }
}
