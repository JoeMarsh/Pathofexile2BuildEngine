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
    parse_clipboard_item, AffixSlot, ItemRarity, ItemRequirements, MatchedModLine, ModLineSource,
    ParsedAffixHeader, ParsedItem, TemplateTable,
};
pub use trie::{
    extract_roll_ranges, normalize_and_capture, strip_advanced_roll_annotations, ModRollRange,
    NormalizedLine, RadixTrie,
};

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

    #[test]
    fn test_ctrl_alt_c_advanced_tiers_hybrid_open_affixes_and_roll_ranges() {
        let tbl = load_table();
        let raw = "\
Item Class: Bows
Rarity: Rare
Storm Song
Zealot Bow
--------
Quality: +20% (augmented)
Sockets: S S
--------
Item Level: 82
--------
{ Prefix Modifier \"Emperor's\" (Tier: 1) — Damage, Physical, Attack }
76(65-79)% increased Physical Damage
+155(135-169) to Accuracy Rating
{ Prefix Modifier \"Flaring\" (Tier: 1) — Damage, Physical, Attack }
Adds 25(20-27) to 48(41-52) Physical Damage
{ Fractured Suffix Modifier \"of Celebration\" (Tier: 2) — Attack, Speed }
26(26-27)% increased Attack Speed (fractured)
";
        let item = parse_clipboard_item(&tbl, raw);
        assert!(item.has_advanced_mod_info);
        assert!(item.fractured);
        // Hybrid Emperor's + Flaring = 2 distinct prefixes (not 3!), Celebration = 1 suffix
        assert_eq!(item.prefix_count, Some(2));
        assert_eq!(item.suffix_count, Some(1));
        assert_eq!(item.open_prefixes, Some(1));
        assert_eq!(item.open_suffixes, Some(2));
        assert_eq!(item.affix_headers.len(), 3);
        assert!(item.unrecognized_lines.is_empty(), "{:?}", item.unrecognized_lines);

        // Verify hybrid lines share affix_group_id 0 and Tier 1
        assert_eq!(item.matched_lines[0].affix_slot, Some(AffixSlot::Prefix));
        assert_eq!(item.matched_lines[0].affix_name, "Emperor's");
        assert_eq!(item.matched_lines[0].tier, Some(1));
        assert_eq!(item.matched_lines[0].affix_group_id, Some(0));
        assert_eq!(item.matched_lines[0].affix_tags, alloc::vec!["Damage", "Physical", "Attack"]);
        assert_eq!(item.matched_lines[0].roll_ranges.len(), 1);
        assert_eq!(item.matched_lines[0].roll_ranges[0].value, 76.0);
        assert_eq!(item.matched_lines[0].roll_ranges[0].min, 65.0);
        assert_eq!(item.matched_lines[0].roll_ranges[0].max, 79.0);

        assert_eq!(item.matched_lines[1].affix_group_id, Some(0));
        assert_eq!(item.matched_lines[1].tier, Some(1));
        assert_eq!(item.matched_lines[1].roll_ranges.len(), 1);
        assert_eq!(item.matched_lines[1].roll_ranges[0].value, 155.0);

        // Dual roll range on Adds X to Y Physical Damage
        assert_eq!(item.matched_lines[2].affix_name, "Flaring");
        assert_eq!(item.matched_lines[2].roll_ranges.len(), 2);
        assert_eq!(item.matched_lines[2].roll_ranges[0].value, 25.0);
        assert_eq!(item.matched_lines[2].roll_ranges[0].min, 20.0);
        assert_eq!(item.matched_lines[2].roll_ranges[0].max, 27.0);
        assert_eq!(item.matched_lines[2].roll_ranges[1].value, 48.0);
        assert_eq!(item.matched_lines[2].roll_ranges[1].min, 41.0);
        assert_eq!(item.matched_lines[2].roll_ranges[1].max, 52.0);

        // Fractured suffix
        assert_eq!(item.matched_lines[3].source, ModLineSource::Fractured);
        assert_eq!(item.matched_lines[3].affix_slot, Some(AffixSlot::Suffix));
        assert_eq!(item.matched_lines[3].affix_name, "of Celebration");
        assert_eq!(item.matched_lines[3].tier, Some(2));
        assert_eq!(item.matched_lines[3].roll_ranges[0].value, 26.0);
        assert_eq!(item.matched_lines[3].roll_ranges[0].min, 26.0);
        assert_eq!(item.matched_lines[3].roll_ranges[0].max, 27.0);

        // Negative & fixed roll range extraction unit check
        let neg = extract_roll_ranges("-12(-15--10)% to Fire Resistance");
        assert_eq!(neg.len(), 1);
        assert_eq!(neg[0].value, -12.0);
        assert_eq!(neg[0].min, -15.0);
        assert_eq!(neg[0].max, -10.0);
        assert!((neg[0].roll_pct() - 60.0).abs() < 1e-6);

        let fixed = extract_roll_ranges("+1(1) to Level of all Skill Gems");
        assert_eq!(fixed.len(), 1);
        assert_eq!(fixed[0].value, 1.0);
        assert_eq!(fixed[0].min, 1.0);
        assert_eq!(fixed[0].max, 1.0);
        assert_eq!(fixed[0].roll_pct(), 100.0);

        // Rare jewel has 2/2 affix cap
        let jewel_raw = "\
Item Class: Jewels
Rarity: Rare
Viper Eye
Sapphire
--------
Item Level: 80
--------
{ Prefix Modifier \"Shining\" (Tier: 1) — Defences }
14(10-15)% increased maximum Energy Shield
{ Suffix Modifier \"of Precision\" (Tier: 1) — Critical }
15(12-16)% increased Critical Hit Chance
";
        let jewel = parse_clipboard_item(&tbl, jewel_raw);
        assert_eq!(jewel.prefix_count, Some(1));
        assert_eq!(jewel.suffix_count, Some(1));
        assert_eq!(jewel.open_prefixes, Some(1));
        assert_eq!(jewel.open_suffixes, Some(1));
    }

    #[test]
    fn test_pob2_xml_range_interpolation_and_modrange_tags() {
        let tbl = load_table();
        let maul_xml = "\
Rarity: RARE
Test Knell
Forge Maul
Crafted: true
Prefix: {range:1,0}LocalAddedFireDamageTwoHand1
Prefix: {range:1,1}LocalAddedColdDamageTwoHand2
Prefix: {range:0.571}LocalIncreasedPhysicalDamagePercent2
Suffix: {range:0.667}Strength2
Suffix: {range:0}LocalIncreasedAttackSpeed1
Item Level: 15
Quality: 12
LevelReq: 11
Implicits: 1
{tags:physical}Crushes Enemies on Hit
{tags:physical_damage,damage,physical,attack}{prefix}{range:0.571429}(50-64)% increased Physical Damage
{tags:elemental_damage,damage,elemental,fire,attack}{prefix}Adds 4 to 5 Fire Damage
{tags:elemental_damage,damage,elemental,cold,attack}{prefix}{range:1}Adds (5-8) to (8-13) Cold Damage
{tags:attack,speed}{suffix}{range:0}(5-7)% increased Attack Speed
{tags:attribute}{suffix}{range:0.666667}+(9-12) to Strength
\t\t\t<ModRange id=\"1\" range=\"0.5\"/>
\t\t\t<ModRange id=\"2\" range=\"0.571429\"/>
\t\t\t<ModRange id=\"3\" range=\"0.5\"/>
\t\t\t<ModRange id=\"4\" range=\"1\"/>
\t\t\t<ModRange id=\"5\" range=\"0\"/>
\t\t\t<ModRange id=\"6\" range=\"0.666667\"/>
";
        let maul = parse_clipboard_item(&tbl, maul_xml);
        assert!(maul.unrecognized_lines.is_empty(), "unrec: {:?}", maul.unrecognized_lines);
        assert_eq!(maul.matched_lines.len(), 6);
        let explicit_count = maul
            .matched_lines
            .iter()
            .filter(|m| m.source == ModLineSource::Explicit)
            .count();
        assert_eq!(explicit_count, 5);
        let wd = maul.weapon_data.as_ref().expect("weapon_data");
        assert!(
            (wd.total_dps - 70.76).abs() < 0.2,
            "expected ~70.76 DPS, got {}",
            wd.total_dps
        );

        // Boots with inline `{range:...}` and `<ModRange>` fallback (no inline `{range:...}` on line 2)
        let boots_xml = "\
Rarity: RARE
Test Boots
Mail Sabatons
Item Level: 11
Quality: 0
LevelReq: 6
Implicits: 0
{tags:resource,life}{prefix}{range:0.111111}+(20-29) to maximum Life
{tags:elemental_resistance,fire_resistance}{suffix}+(6-10)% to Fire Resistance
{tags:elemental_resistance,lightning_resistance}{suffix}{range:0.75}+(6-10)% to Lightning Resistance
\t\t\t<ModRange id=\"1\" range=\"0.111111\"/>
\t\t\t<ModRange id=\"2\" range=\"0.75\"/>
\t\t\t<ModRange id=\"3\" range=\"0.75\"/>
";
        let boots = parse_clipboard_item(&tbl, boots_xml);
        assert!(boots.unrecognized_lines.is_empty(), "unrec: {:?}", boots.unrecognized_lines);
        assert_eq!(boots.matched_lines.len(), 3);
        let life_val: f64 = boots
            .mods
            .iter()
            .filter(|m| tbl.stat_name(m.stat_id) == "Life" && m.kind() == ModType::Base)
            .map(|m| m.value)
            .sum();
        let fire_val: f64 = boots
            .mods
            .iter()
            .filter(|m| tbl.stat_name(m.stat_id) == "FireResist" && m.kind() == ModType::Base)
            .map(|m| m.value)
            .sum();
        assert_eq!(life_val, 21.0);
        assert_eq!(fire_val, 9.0);
    }
}
