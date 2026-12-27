-- Standalone Headless PoB2 Preview Patch Data Binary Dumper (`POE2PD01`)
-- Runs PoB2 Preview's OWN ModParser.lua, Item.lua, PassiveTree.lua, CalcTools.lua,
-- CalcActiveSkill.lua, Data/Gems.lua, Data/Skills/*.lua, Data/Uniques/*.lua,
-- Data/Bases/*.lua, Data/ModRunes.lua, Data/ModItem.lua, and tree.json ONCE per patch
-- to emit a compact flat little-endian binary (`poe2_patch_data.bin`).
--
-- Does NOT modify or depend on `lua/engine_bridge.lua`.

arg = arg or {}
io.read = function() return "" end

-- Strip leading `#@ SimpleGraphic` directive so stock LuaJIT (Linux/macOS) loads PoB sources cleanly.
do
	local l_loadfile = loadfile
	function loadfile(path, ...)
		if path == nil then return l_loadfile(path, ...) end
		local f = io.open(path, "rb")
		if not f then return l_loadfile(path, ...) end
		local src = f:read("*a")
		f:close()
		if src:sub(1, 1) ~= "#" then return l_loadfile(path, ...) end
		return loadstring((src:gsub("^#[^\n]*", "", 1)), "@" .. path)
	end
	function dofile(path)
		local chunk, err = loadfile(path)
		if not chunk then error(err, 2) end
		return chunk()
	end
end

local ffi = require("ffi")
local bit = require("bit")
local dkjson = require("dkjson")

local _booted = false

-- =========================================================================
-- Little-endian binary buffer builder (LuaJIT FFI zero-overhead packing)
-- =========================================================================

local function newBuf(initCap)
	local cap = initCap or 65536
	return {
		buf = ffi.new("uint8_t[?]", cap),
		cap = cap,
		len = 0,
	}
end

local function bufReserve(b, extra)
	local need = b.len + extra
	if need <= b.cap then return end
	local newCap = b.cap * 2
	while newCap < need do newCap = newCap * 2 end
	local nb = ffi.new("uint8_t[?]", newCap)
	if b.len > 0 then
		ffi.copy(nb, b.buf, b.len)
	end
	b.buf = nb
	b.cap = newCap
end

local u8_tmp = ffi.new("uint8_t[8]")
local u16_p = ffi.cast("uint16_t*", u8_tmp)
local i16_p = ffi.cast("int16_t*", u8_tmp)
local u32_p = ffi.cast("uint32_t*", u8_tmp)
local u64_p = ffi.cast("uint64_t*", u8_tmp)
local f32_p = ffi.cast("float*", u8_tmp)
local f64_p = ffi.cast("double*", u8_tmp)

local function putU8(b, v)
	bufReserve(b, 1)
	b.buf[b.len] = bit.band(math.floor(v or 0), 0xFF)
	b.len = b.len + 1
end

local function putU16(b, v)
	bufReserve(b, 2)
	u16_p[0] = math.max(0, math.min(65535, math.floor(v or 0)))
	ffi.copy(b.buf + b.len, u8_tmp, 2)
	b.len = b.len + 2
end

local function putI16(b, v)
	bufReserve(b, 2)
	i16_p[0] = math.max(-32768, math.min(32767, math.floor(v or 0)))
	ffi.copy(b.buf + b.len, u8_tmp, 2)
	b.len = b.len + 2
end

local function putU32(b, v)
	bufReserve(b, 4)
	local n = v or 0
	if n < 0 then n = 0 end
	u32_p[0] = n
	ffi.copy(b.buf + b.len, u8_tmp, 4)
	b.len = b.len + 4
end

local function putU64(b, v)
	bufReserve(b, 8)
	if type(v) == "cdata" then
		u64_p[0] = v
	else
		local n = v or 0
		if n < 0 then n = 0 end
		local hi = math.floor(n / 4294967296)
		local lo = n - hi * 4294967296
		u64_p[0] = ffi.new("uint64_t", hi) * 4294967296ULL + ffi.new("uint64_t", lo)
	end
	ffi.copy(b.buf + b.len, u8_tmp, 8)
	b.len = b.len + 8
end

local function putF32(b, v)
	bufReserve(b, 4)
	local n = v or 0
	if n ~= n or n == math.huge or n == -math.huge then n = 0 end
	f32_p[0] = n
	ffi.copy(b.buf + b.len, u8_tmp, 4)
	b.len = b.len + 4
end

local function putF64(b, v)
	bufReserve(b, 8)
	local n = v or 0
	if n ~= n or n == math.huge or n == -math.huge then n = 0 end
	f64_p[0] = n
	ffi.copy(b.buf + b.len, u8_tmp, 8)
	b.len = b.len + 8
end

local function putBytes(b, s)
	local n = #s
	if n == 0 then return end
	bufReserve(b, n)
	ffi.copy(b.buf + b.len, s, n)
	b.len = b.len + n
end

local function putZeros(b, n)
	if n <= 0 then return end
	bufReserve(b, n)
	ffi.fill(b.buf + b.len, n, 0)
	b.len = b.len + n
end

local function align8(b)
	local rem = b.len % 8
	if rem ~= 0 then
		putZeros(b, 8 - rem)
	end
end

-- FNV-1a 64-bit hash using LuaJIT uint64_t
local function fnv1a64(str)
	local h = 14695981039346656037ULL
	local prime = 1099511628211ULL
	for i = 1, #str do
		h = bit.bxor(h, ffi.new("uint64_t", str:byte(i)))
		h = h * prime
	end
	return h
end

local function cleanNum(v)
	if type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge then
		return v
	end
	return 0
end

local function cleanNumOrNil(v)
	if type(v) == "string" then v = tonumber(v) end
	if type(v) == "number" and v == v and v ~= math.huge and v ~= -math.huge then
		return v
	end
	return nil
end

-- =========================================================================
-- Shared enum encodings (must match poe2_patchdata/src/format.rs!)
-- =========================================================================

local MOD_TYPE_CODE = {
	BASE = 0,
	INC = 1,
	MORE = 2,
	OVERRIDE = 3,
	FLAG = 4,
	MAX = 5,
	MIN = 6,
	LIST = 7,
}

local ACTOR_CODE = {
	self = 0,
	player = 1,
	enemy = 2,
	parent = 3,
}

local SLOT_CODE = {
	["Weapon 1"] = 1,
	["Weapon 2"] = 2,
	["Helmet"] = 3,
	["Body Armour"] = 4,
	["Gloves"] = 5,
	["Boots"] = 6,
	["Amulet"] = 7,
	["Ring 1"] = 8,
	["Ring 2"] = 8,
	["Ring"] = 8,
	["Belt"] = 9,
	["Jewel"] = 10,
	["Flask 1"] = 11,
	["Flask"] = 11,
	["Charm"] = 12,
}

local GEM_TAG_BIT = {
	all = 0x00000001,
	spell = 0x00000002,
	attack = 0x00000004,
	melee = 0x00000008,
	projectile = 0x00000010,
	physical = 0x00000020,
	fire = 0x00000040,
	cold = 0x00000080,
	lightning = 0x00000100,
	chaos = 0x00000200,
	minion = 0x00000400,
	aoe = 0x00000800,
	area = 0x00000800,
	duration = 0x00001000,
	bow = 0x00002000,
	crossbow = 0x00004000,
	warcry = 0x00008000,
	totem = 0x00010000,
	trap = 0x00020000,
	curse = 0x00040000,
	shapeshift = 0x00080000,
	elemental = 0x00100000,
	strike = 0x00200000,
	slam = 0x00400000,
	grenade = 0x00800000,
	channelling = 0x01000000,
	mark = 0x02000000,
	aura = 0x04000000,
	herald = 0x08000000,
	banner = 0x10000000,
	spear = 0x20000000,
	quarterstaff = 0x40000000,
}

local function keywordToTagMask(kw, kwList)
	local mask = 0
	if type(kwList) == "table" and #kwList > 0 then
		for _, k in ipairs(kwList) do
			local b = GEM_TAG_BIT[tostring(k):lower()]
			if b then mask = bit.bor(mask, b) end
		end
	elseif kw ~= nil then
		local kl = tostring(kw):lower()
		if kl == "all" or kl == "active skill" or kl == "grants_active_skill" or kl == "skill" or kl == "non-vaal" then
			mask = GEM_TAG_BIT.all
		else
			local b = GEM_TAG_BIT[kl]
			if b then mask = bit.bor(mask, b) end
		end
	end
	return mask
end

local WEAPON_TYPE_BIT = {
	["One Hand Axe"] = 0x0001,
	["Two Hand Axe"] = 0x0002,
	["Bow"] = 0x0004,
	["Claw"] = 0x0008,
	["Dagger"] = 0x0010,
	["One Hand Mace"] = 0x0020,
	["Two Hand Mace"] = 0x0040,
	["Staff"] = 0x0080,
	["One Hand Sword"] = 0x0100,
	["Two Hand Sword"] = 0x0200,
	["Wand"] = 0x0400,
	["None"] = 0x0800,
	["Crossbow"] = 0x1000,
	["Flail"] = 0x2000,
	["Spear"] = 0x4000,
	["Quarterstaff"] = 0x8000,
	["Talisman"] = 0x10000,
	["Trap Tool"] = 0x20000,
	["Sceptre"] = 0x40000,
	["Targe"] = 0x80000,
	["Buckler"] = 0x100000,
	["Crest Shield"] = 0x200000,
	["Tower Shield"] = 0x400000,
}

local DMG_IDX = {
	Physical = 1,
	Lightning = 2,
	Cold = 3,
	Fire = 4,
	Chaos = 5,
}

local META_NOOP_TAGS = {
	Global = true,
	GlobalEffect = true,
	IgnoreCond = true,
}

-- Default endgame campaign quest reward node suffixes (PoB2 >= 0.28 passive rewards)
local DEFAULT_QUEST_SUFFIXES = {
	CroneDropUsed = true,
	SpiritDraught1Used = true,
	ManorGargoyleUsed = true,
	KinarhaShrineActivated = true,
	SpiritDraught2Used = true,
	SoulCoreConsumableUsed = true,
	NavaliCorpseActivated = true,
	["WaterWheelVial-TitansHeadUsed"] = true,
	GemcrustSkullUsed = true,
}

local function normalizeTemplate(line)
	local s = tostring(line or ""):gsub("\n", " ")
	-- Replace parenthesized ranges like (10-20) or (1.5-2.5) with #
	s = s:gsub("%([%+%-]?%d+%.?%d*%-%+?%d+%.?%d*%)", "#")
	-- Replace standalone numbers (including decimals) with #
	s = s:gsub("%d+%.?%d*", "#")
	s = s:gsub("%s+", " "):gsub("^%s+", ""):gsub("%s+$", "")
	return s:lower()
end

local function applyRangeMidpoint(line)
	local firstMin, firstMax = 0, 0
	local mid0, mid1 = 0, 0
	local count = 0
	local replaced = tostring(line or ""):gsub("\n", " "):gsub("%((%-?%d+%.?%d*)%-(%-?%d+%.?%d*)%)", function(a, b)
		local na, nb = tonumber(a) or 0, tonumber(b) or 0
		local hasDec = a:find("%.", 1, true) ~= nil or b:find("%.", 1, true) ~= nil
		local mid
		if hasDec then
			mid = math.floor(((na + nb) * 0.5) * 100 + 0.5) / 100
		else
			-- Mirror PoB2 itemLib.applyRange(line, 0.5): integer ranges MUST stay integers for ModParser!
			mid = math.floor((na + nb) * 0.5 + 0.5)
		end
		count = count + 1
		if count == 1 then
			firstMin, firstMax = na, nb
			mid0 = mid
		elseif count == 2 then
			mid1 = mid
		end
		if not hasDec then
			return string.format("%d", mid)
		else
			return string.format("%.2f", mid)
		end
	end)
	-- If no range existed, extract literal numbers for mid0/mid1
	if count == 0 then
		for numStr in replaced:gmatch("(%d+%.?%d*)") do
			local nv = tonumber(numStr) or 0
			count = count + 1
			if count == 1 then
				firstMin, firstMax, mid0 = nv, nv, nv
			elseif count == 2 then
				mid1 = nv
				break
			end
		end
	end
	return replaced, mid0, mid1, firstMin, firstMax, count
end

-- =========================================================================
-- Core dumper entrypoint
-- =========================================================================

function DUMP_PATCH_DATA(outPath, commitHint)
	local t0 = os.clock()
	if not _booted then
		dofile("HeadlessWrapper.lua")
		if __mainObject__ and __mainObject__.promptMsg then
			return dkjson.encode({ ok = false, error = tostring(__mainObject__.promptMsg) })
		end
		main.disableDevAutoSave = true
		newBuild()
		-- Keep patchdata parity with engine_bridge.lua skill statMap overrides:
		-- 1) Controlled Destruction applies MORE hit damage to Spells only (not Attack Spectres/Companions).
		pcall(function()
			if data and data.skills and data.skills["SupportControlledDestructionPlayer"] and modLib and modLib.createMod then
				local ss = data.skills["SupportControlledDestructionPlayer"].statSets and data.skills["SupportControlledDestructionPlayer"].statSets[1]
				if ss and ss.statMap then
					ss.statMap["support_controlled_destruction_spell_damage_+%_final"] = {
						modLib.createMod("Damage", "MORE", nil, "", bit.bor(ModFlag.Hit, ModFlag.Spell), 0),
					}
				end
			end
		end)
		-- 2) Clear base_skill_show_average_damage_instead_of_dps display flag so DPS calculations match engine_bridge,
		--    and map active_skill_aftershock_damage_+%_final -> AftershockDamage MORE (fissure_aftershock_damage parity).
		pcall(function()
			if data and data.skillStatMap then
				data.skillStatMap["base_skill_show_average_damage_instead_of_dps"] = {}
				if not data.skillStatMap["active_skill_aftershock_damage_+%_final"] and modLib and modLib.createMod then
					data.skillStatMap["active_skill_aftershock_damage_+%_final"] = {
						modLib.createMod("AftershockDamage", "MORE", nil, "", 0, 0),
					}
				end
			end
		end)
		-- 3) Cold Exposure support duration is in ms (`div = 1000` -> 8 s, not 8000 s).
		pcall(function()
			if data and data.skills and data.skills["SupportColdExposurePlayer"] and modLib and modLib.createMod then
				local ss = data.skills["SupportColdExposurePlayer"].statSets and data.skills["SupportColdExposurePlayer"].statSets[1]
				if ss then
					ss.statMap = ss.statMap or {}
					ss.statMap["support_apply_exposure_for_X_ms_on_freeze"] = {
						modLib.createMod("ExposureDuration", "BASE", nil, "", 0, { type = "ActorCondition", actor = "enemy", var = "Frozen" }),
						modLib.createMod("InflictExposure", "FLAG", true, "", 0, { type = "ActorCondition", actor = "enemy", var = "Frozen" }),
						div = 1000,
					}
				end
			end
		end)
		-- 4) Shattering Palm explosion parity (`shattering_palm_explosion_rate`): inherit -25% attack speed and 1 explosion per 2 strikes.
		pcall(function()
			local ge = data and data.skills and data.skills["ShatteringPalmExplosionPlayer"]
			if ge and modLib and modLib.createMod then
				for _, level in pairs(ge.levels or {}) do
					level.attackSpeedMultiplier = level.attackSpeedMultiplier or -25
				end
				local ss = ge.statSets and ge.statSets[1]
				if ss then
					ss.baseMods = ss.baseMods or {}
					table.insert(ss.baseMods, modLib.createMod("DPS", "MORE", -50, "", 0, 0))
				end
			end
		end)
		-- 5) Conditional triggered parts parity (`conditional_triggered_parts`): zero unverified triggered child parts in Official patchdata.
		pcall(function()
			if data and data.skills and modLib and modLib.createMod then
				for _, id in ipairs({
					"TriggeredViperStrikeNovaPlayer", "ShadowExtractionBackstabPlayer",
					"ShadowAssaultShadeStabPlayer", "EngulfedInDarknessPlayer",
					"EngulfedInDarknessFromHitWithChaosSkillsPlayer", "IceFragmentsPlayer",
					"TriggeredBladePillarPlayer",
				}) do
					local ge = data.skills[id]
					local ss = ge and ge.statSets and ge.statSets[1]
					if ss then
						ss.baseMods = ss.baseMods or {}
						table.insert(ss.baseMods, modLib.createMod("DealNoDamage", "FLAG", true, "", 0, 0))
					end
				end
			end
		end)
		-- 6) Long Fuse / Planned Fuse `BeforeDetonation` split parity (`long_fuse_detonation_only`).
		pcall(function()
			if data and data.skillStatMap and data.skills and modLib and modLib.createMod then
				data.skillStatMap["support_long_fuse_detonation_damage_+%_final"] = {
					modLib.createMod("Damage", "MORE", nil, "", 0, 0, { type = "Condition", var = "BeforeDetonation", neg = true }),
				}
				for id, parts in pairs({
					EarthquakePlayer = { 1 }, ExplosiveSpearPlayer = { 1 }, ToxicGrowthPlayer = { 1 },
					GravenStakesPlayer = { 1 }, PestilentVolleyPlayer = { 1, 2, 3 }, ClusterTrapPlayer = { 1 },
					ToxicGrenadePlayer = { 2, 3 }, OilGrenadePlayer = { 2 },
				}) do
					local ge = data.skills[id]
					if ge and ge.statSets then
						for _, part in ipairs(parts) do
							local ss = ge.statSets[part]
							if ss then
								ss.baseMods = ss.baseMods or {}
								table.insert(ss.baseMods, modLib.createMod("Condition:BeforeDetonation", "FLAG", true, "", 0, 0))
							end
						end
					end
				end
			end
		end)
		_booted = true
	end

	local calcs = build.calcsTab.calcs
	local tree = build.spec.tree

	-- String & ID interners
	local strBlob = newBuf(1024 * 1024)
	local strTab = newBuf(128 * 1024)
	local strMap = {}
	local strCount = 0

	local function internStr(s)
		s = tostring(s or "")
		local id = strMap[s]
		if id ~= nil then return id end
		id = strCount
		strCount = strCount + 1
		strMap[s] = id
		local off = strBlob.len
		putBytes(strBlob, s)
		putU32(strTab, off)
		putU32(strTab, #s)
		return id
	end
	internStr("") -- ID 0 is always empty string

	local statMap, statList = {}, {}
	local function internStat(name)
		local s = tostring(name or "")
		local id = statMap[s]
		if id ~= nil then return id end
		if #statList >= 65534 then return 65535 end
		id = #statList
		statMap[s] = id
		statList[id + 1] = s
		internStr(s)
		return id
	end

	-- Pre-intern core stats so they are ALWAYS present even if no passive directly references them
	local PREINTERN_STATS = {
		"Str", "Dex", "Int", "AllAttributes",
		"Life", "LifeTotal", "Mana", "ManaTotal", "EnergyShield", "EnergyShieldTotal",
		"Ward", "WardTotal", "Spirit", "SpiritReserved",
		"Armour", "ArmourTotal", "Evasion", "EvasionTotal", "ArmourAndEvasion",
		"ArmourAndEnergyShield", "EvasionAndEnergyShield", "Defences",
		"FireResist", "ColdResist", "LightningResist", "ChaosResist", "ElementalResist",
		"FireResistMax", "ColdResistMax", "LightningResistMax", "ChaosResistMax",
		"BlockChance", "BlockChanceMax", "BaseBlockChanceMax", "SpellBlockChance", "BaseSpellBlockChanceMax",
		"Damage", "PhysicalDamage", "LightningDamage", "ColdDamage", "FireDamage", "ChaosDamage", "ElementalDamage",
		"PhysicalMin", "PhysicalMax", "LightningMin", "LightningMax", "ColdMin", "ColdMax",
		"FireMin", "FireMax", "ChaosMin", "ChaosMax",
		"LocalLightningDamage", "LocalColdDamage", "LocalFireDamage", "LocalElementalDamage",
		"Speed", "ActionSpeed", "CritChance", "CritChanceCap", "CritMultiplier",
		"Accuracy", "HitChance", "ManaCost", "ManaRegen", "LifeRegen", "EnergyShieldRegen",
		"ReloadSpeed", "CooldownRecovery", "PhysicalDamageReduction",
		"ChaosInoculation", "IronReflexes", "CannotHaveEnergyShield", "MindOverMatter",
		"BloodMagic", "EldritchBattery", "MovementSpeed",
		"Minion:Damage", "Minion:Speed", "Minion:CritChance", "Minion:CritMultiplier",
		"Minion:Life", "Minion:SpiritReservationEfficiency", "Minion:ActionSpeed",
		"MinionAccuracyEqualsAccuracy",
		"ActiveMinionLimit", "ActiveSkeletonLimit", "ActiveRagingSpiritLimit",
		"ActiveZombieLimit", "ActiveWolfLimit", "RavenousSwarmLimit",
		"ActiveLivingLightningLimit", "ActiveInfernalHoundLimit",
		"ActiveUnearthBoneConstructLimit", "UniqueBeastLimit",
		"ShieldArmour", "ShieldEvasion", "ShieldEnergyShield",
		"Multiplier:FlameblastMaxStages",
	}
	for _, st in ipairs(PREINTERN_STATS) do internStat(st) end

	local condMap, condList = {}, {}
	local function internCond(name)
		local s = tostring(name or "")
		local id = condMap[s]
		if id ~= nil then return id end
		id = #condList
		condMap[s] = id
		condList[id + 1] = s
		internStr(s)
		return id
	end
	-- Pre-intern common conditions so Python/Rust always have them
	for _, cn in ipairs({
		"Buffed", "Combat", "Effective", "MainHandAttack", "OffHandAttack",
		"CriticalStrike", "Moving", "Leeching", "LeechingLife", "LeechingMana",
		"EnemyCursed", "CursedEnemyRecently", "CastMarkRecently", "UsedWarcryRecently",
		"UsedWarcryInPast8Seconds", "Unique", "RareOrUnique", "PinnacleBoss",
		"FullLife", "LowLife", "FullEnergyShield", "FullMana", "NoInherentManaRegen",
		"IgnoreMovementPenalties", "WeaponSet1", "WeaponSet2", "HollowPalm",
		"EnemyIgnited", "EnemyChilled", "EnemyFrozen", "EnemyShocked", "EnemyPoisoned",
		"EnemyBleeding", "EnemyBlinded", "EnemyIntimidated", "EnemyUnnerved",
		"EnemyArmourBroken", "OnFullLife", "OnLowLife", "RecentlyKilled", "HitRecently",
		"CritRecently", "BlockedRecently", "EvadedRecently", "UsingShield", "DualWielding",
	}) do internCond(cn) end

	local multMap, multList = {}, {}
	local function internMult(name)
		local s = tostring(name or "")
		local id = multMap[s]
		if id ~= nil then return id end
		id = #multList
		multMap[s] = id
		multList[id + 1] = s
		internStr(s)
		return id
	end
	for _, mn in ipairs({
		"Level", "AllocatedNotable", "AllocatedMastery", "EnemyPower", "EnemyDistance",
		"CurrentLifePercentage", "CurrentManaPercentage", "CurrentEnergyShield",
		"Rage", "PowerCharge", "FrenzyCharge", "EnduranceCharge",
		"RemovablePowerCharges", "RemovableFrenzyCharges", "RemovableEnduranceCharges",
		"SupportCount", "FlameblastStage",
	}) do internMult(mn) end

	local sflgMap, sflgList = {}, {}
	local function internSflg(name)
		local s = tostring(name or "")
		local id = sflgMap[s]
		if id ~= nil then return id end
		id = #sflgList
		sflgMap[s] = id
		sflgList[id + 1] = s
		internStr(s)
		return id
	end

	local srcMap, srcList = {}, {}
	local function internSrc(name)
		local s = tostring(name or "")
		local id = srcMap[s]
		if id ~= nil then return id end
		id = #srcList
		srcMap[s] = id
		srcList[id + 1] = s
		internStr(s)
		return id
	end
	internSrc("")
	internSrc("Base")
	internSrc("Config")
	internSrc("Tree")
	internSrc("Item")
	internSrc("Skill")
	internSrc("Rune")

	-- Flat data buffers
	local modsBuf = newBuf(2 * 1024 * 1024)
	local modsCount = 0
	local tagsBuf = newBuf(1024 * 1024)
	local tagsCount = 0
	local vlstBuf = newBuf(64 * 1024)
	local vlstCount = 0
	local rampBuf = newBuf(64 * 1024)
	local rampCount = 0
	local slvlBuf = newBuf(64 * 1024)
	local slvlCount = 0

	local function pushTag(kind, actor, neg, flagA, statId, auxU16, varId, auxU32, p0, p1, p2, flagsU64)
		local idx = tagsCount
		tagsCount = tagsCount + 1
		putU8(tagsBuf, kind)
		putU8(tagsBuf, actor)
		putU8(tagsBuf, neg and 1 or 0)
		putU8(tagsBuf, flagA or 0)
		putU16(tagsBuf, statId or 65535)
		putU16(tagsBuf, auxU16 or 0)
		putU32(tagsBuf, varId or 0)
		putU32(tagsBuf, auxU32 or 0)
		putF64(tagsBuf, p0 or 0)
		putF64(tagsBuf, p1 or 0)
		putF64(tagsBuf, p2 or 0)
		putU64(tagsBuf, flagsU64 or 0)
		return idx
	end

	local function encodeTag(tag)
		if type(tag) ~= "table" then
			return pushTag(255, 0, false, 0, 65535, 0, 0, 0, 0, 0, 0, 0)
		end
		local tt = tag.type
		if tt == "Condition" then
			if type(tag.varList) == "table" and #tag.varList > 0 then
				local vstart = vlstCount
				for _, x in ipairs(tag.varList) do
					putU32(vlstBuf, internCond(x))
					vlstCount = vlstCount + 1
				end
				return pushTag(14, 0, tag.neg == true, 0, 65535, #tag.varList, vstart, 0, 0, 0, 0, 0)
			elseif tag.var ~= nil then
				return pushTag(0, 0, tag.neg == true, 0, 65535, 0, internCond(tag.var), 0, 0, 0, 0, 0)
			else
				return pushTag(255, 0, false, 0, 65535, 0, 0, 1, 0, 0, 0, 0)
			end
		elseif tt == "ActorCondition" then
			local ac = ACTOR_CODE[tostring(tag.actor or "self"):lower()] or 255
			if tag.var ~= nil then
				return pushTag(2, ac, tag.neg == true, 0, 65535, 0, internCond(tag.var), 0, 0, 0, 0, 0)
			elseif type(tag.varList) == "table" and #tag.varList > 0 then
				local vstart = vlstCount
				for _, x in ipairs(tag.varList) do
					putU32(vlstBuf, internCond(x))
					vlstCount = vlstCount + 1
				end
				return pushTag(14, ac, tag.neg == true, 0, 65535, #tag.varList, vstart, 0, 0, 0, 0, 0)
			else
				return pushTag(255, ac, false, 0, 65535, 0, 0, 2, 0, 0, 0, 0)
			end
		elseif tt == "ConditionAny" then
			local ac = ACTOR_CODE[tostring(tag.actor or "self"):lower()] or 0
			if type(tag.varList) == "table" and #tag.varList > 0 then
				local vstart = vlstCount
				for _, x in ipairs(tag.varList) do
					putU32(vlstBuf, internCond(x))
					vlstCount = vlstCount + 1
				end
				return pushTag(14, ac, tag.neg == true, 0, 65535, #tag.varList, vstart, 0, 0, 0, 0, 0)
			elseif tag.var ~= nil then
				return pushTag(0, ac, tag.neg == true, 0, 65535, 0, internCond(tag.var), 0, 0, 0, 0, 0)
			else
				return pushTag(255, ac, false, 0, 65535, 0, 0, 14, 0, 0, 0, 0)
			end
		elseif tt == "Multiplier" then
			local ac = ACTOR_CODE[tostring(tag.actor or "self"):lower()] or 255
			local varName = tag.var or (type(tag.varList) == "table" and tag.varList[1])
			if varName == nil or tag.divVar ~= nil or tag.limitVar ~= nil then
				return pushTag(255, ac, false, 0, 65535, 0, 0, 3, 0, 0, 0, 0)
			end
			local div = cleanNumOrNil(tag.div) or 1.0
			local lim = cleanNumOrNil(tag.limit)
			local base = cleanNumOrNil(tag.base) or 0.0
			local flagA = 0
			if lim ~= nil then flagA = bit.bor(flagA, 2) end
			if tag.limitTotal == true then flagA = bit.bor(flagA, 4) end
			if tag.invert == true then flagA = bit.bor(flagA, 8) end
			return pushTag(3, ac, false, flagA, 65535, 0, internMult(varName), 0, div, lim or 0, base, 0)
		elseif tt == "MultiplierThreshold" then
			local ac = ACTOR_CODE[tostring(tag.actor or "self"):lower()] or 255
			local varName = tag.var or (type(tag.varList) == "table" and tag.varList[1])
			local thresh = cleanNumOrNil(tag.threshold)
			if varName == nil or thresh == nil or tag.thresholdVar ~= nil then
				return pushTag(255, ac, false, 0, 65535, 0, 0, 4, 0, 0, 0, 0)
			end
			local flagA = 0
			if tag.upper == true then flagA = bit.bor(flagA, 1) end
			if tag.equals == true then flagA = bit.bor(flagA, 16) end
			return pushTag(4, ac, false, flagA, 65535, 0, internMult(varName), 0, thresh, 0, 0, 0)
		elseif tt == "PerStat" then
			local ac = ACTOR_CODE[tostring(tag.actor or "self"):lower()] or 255
			local stName = tag.stat or (type(tag.statList) == "table" and tag.statList[1])
			if stName == nil or tag.divVar ~= nil or tag.limitVar ~= nil then
				return pushTag(255, ac, false, 0, 65535, 0, 0, 5, 0, 0, 0, 0)
			end
			local div = cleanNumOrNil(tag.div) or 1.0
			local lim = cleanNumOrNil(tag.limit)
			local base = cleanNumOrNil(tag.base) or 0.0
			local flagA = 0
			if lim ~= nil then flagA = bit.bor(flagA, 2) end
			if tag.limitTotal == true then flagA = bit.bor(flagA, 4) end
			return pushTag(5, ac, false, flagA, internStat(stName), 0, 0, 0, div, lim or 0, base, 0)
		elseif tt == "PercentStat" then
			local ac = ACTOR_CODE[tostring(tag.actor or "self"):lower()] or 255
			local stName = tag.stat or (type(tag.statList) == "table" and tag.statList[1])
			local pct = cleanNumOrNil(tag.percent)
			if stName == nil or pct == nil or tag.percentVar ~= nil or tag.limitVar ~= nil then
				return pushTag(255, ac, false, 0, 65535, 0, 0, 6, 0, 0, 0, 0)
			end
			local lim = cleanNumOrNil(tag.limit)
			local base = cleanNumOrNil(tag.base) or 0.0
			local flagA = 0
			if tag.floor == true then flagA = bit.bor(flagA, 1) end
			if lim ~= nil then flagA = bit.bor(flagA, 2) end
			if tag.limitTotal == true then flagA = bit.bor(flagA, 4) end
			return pushTag(6, ac, false, flagA, internStat(stName), 0, 0, 0, pct, lim or 0, base, 0)
		elseif tt == "StatThreshold" then
			local stName = tag.stat or (type(tag.statList) == "table" and tag.statList[1])
			if stName == nil then
				return pushTag(255, 0, false, 0, 65535, 0, 0, 7, 0, 0, 0, 0)
			end
			local thresh = cleanNumOrNil(tag.threshold) or 0
			local tStatId = tag.thresholdStat ~= nil and internStat(tag.thresholdStat) or 65535
			local tPct = cleanNumOrNil(tag.thresholdPercent) or 0
			local flagA = tag.upper == true and 1 or 0
			return pushTag(7, 0, false, flagA, internStat(stName), tStatId, 0, 0, thresh, tPct, 0, 0)
		elseif tt == "SkillFlag" then
			local vn = tag.skillFlag or tag.var
			if vn == nil then
				return pushTag(255, 0, false, 0, 65535, 0, 0, 8, 0, 0, 0, 0)
			end
			return pushTag(8, 0, tag.neg == true, 0, 65535, 0, internSflg(vn), 0, 0, 0, 0, 0)
		elseif tt == "SkillType" then
			local st = cleanNumOrNil(tag.skillType)
			if st == nil then
				return pushTag(255, 0, false, 0, 65535, 0, 0, 9, 0, 0, 0, 0)
			end
			return pushTag(9, 0, tag.neg == true, 0, 65535, st, 0, 0, 0, 0, 0, 0)
		elseif tt == "ModFlagOr" then
			return pushTag(10, 0, false, 0, 65535, 0, 0, 0, 0, 0, 0, cleanNum(tag.modFlags))
		elseif tt == "KeywordFlagAnd" then
			return pushTag(11, 0, false, 0, 65535, 0, 0, cleanNum(tag.keywordFlags), 0, 0, 0, 0)
		elseif tt == "Limit" then
			local lim = cleanNumOrNil(tag.limit)
			if lim == nil or tag.limitVar ~= nil then
				return pushTag(255, 0, false, 0, 65535, 0, 0, 12, 0, 0, 0, 0)
			end
			return pushTag(12, 0, tag.neg == true, 0, 65535, 0, 0, 0, lim, 0, 0, 0)
		elseif tt == "DistanceRamp" and type(tag.ramp) == "table" and #tag.ramp > 0 then
			local rstart = rampCount
			local rlen = 0
			for _, pt in ipairs(tag.ramp) do
				if type(pt) == "table" then
					putF64(rampBuf, cleanNum(pt[1]))
					putF64(rampBuf, cleanNum(pt[2]))
					rampCount = rampCount + 1
					rlen = rlen + 1
				end
			end
			return pushTag(13, 0, false, 0, 65535, rlen, rstart, 0, 0, 0, 0, 0)
		elseif tt == "SlotName" and tag.slotName ~= nil then
			return pushTag(15, 0, tag.neg == true, 0, 65535, 0, internStr(tag.slotName), 0, 0, 0, 0, 0)
		else
			return pushTag(255, 0, false, 0, 65535, 0, 0, 99, 0, 0, 0, 0)
		end
	end

	-- Helper to write a single already-validated scalar/flag mod into `modsBuf`.
	local function writeOneMod(mod, statNameOverride, defSrcId, extraOuterMod)
		local tCode = MOD_TYPE_CODE[mod.type]
		if tCode == nil or tCode == 7 then return end
		local vOut = 0
		local vt = type(mod.value)
		if vt == "number" then
			if mod.value == mod.value and mod.value ~= math.huge and mod.value ~= -math.huge then
				vOut = mod.value
			else
				return
			end
		elseif vt == "boolean" then
			vOut = mod.value and 1.0 or 0.0
		elseif vt == "nil" then
			vOut = 0.0
		else
			return
		end
		local sId = internStat(statNameOverride or mod.name)
		if sId == 65535 then return end
		local tOff = tagsCount
		local tLen = 0
		if #mod > 0 then
			for ti = 1, #mod do
				local rawTag = mod[ti]
				if not (type(rawTag) == "table" and META_NOOP_TAGS[rawTag.type]) then
					encodeTag(rawTag)
					tLen = tLen + 1
					if tLen >= 255 then break end
				end
			end
		end
		if type(extraOuterMod) == "table" and #extraOuterMod > 0 and tLen < 255 then
			for ti = 1, #extraOuterMod do
				local rawTag = extraOuterMod[ti]
				if not (type(rawTag) == "table" and META_NOOP_TAGS[rawTag.type]) then
					encodeTag(rawTag)
					tLen = tLen + 1
					if tLen >= 255 then break end
				end
			end
		end
		if tLen == 0 then tOff = 0 end
		local srcId = mod.source ~= nil and internSrc(mod.source) or defSrcId
		local flags = cleanNum(mod.flags)
		local kw = cleanNum(mod.keywordFlags)
		if kw > 0xFFFFFFFF then
			tCode = 255
			kw = 0
		end
		putF64(modsBuf, vOut)
		putU64(modsBuf, flags)
		putU32(modsBuf, kw)
		putU32(modsBuf, tOff)
		putU32(modsBuf, srcId)
		putU16(modsBuf, sId)
		putU8(modsBuf, tCode)
		putU8(modsBuf, tLen)
		modsCount = modsCount + 1
	end

	-- Append a Lua ModList into flat `modsBuf` + `slvlBuf`.
	-- Returns (mod_start, mod_len, slvl_start, slvl_len).
	local function appendModList(modList, defaultSrc, skillDataOut)
		local mStart = modsCount
		local sStart = slvlCount
		if type(modList) ~= "table" then
			return mStart, 0, sStart, 0
		end
		local defSrcId = internSrc(defaultSrc or "")
		for i = 1, #modList do
			local mod = modList[i]
			if type(mod) == "table" and type(mod.name) == "string" then
				-- Intercept GemProperty & SupportedGemProperty { key == "level" } so `+X to Level of ... Skills` and Mastery supports work in pure Rust!
				if (mod.name == "GemProperty" or mod.name == "SupportedGemProperty") and mod.type == "LIST" and type(mod.value) == "table" and mod.value.key == "level" and type(mod.value.value) == "number" then
					local mask = keywordToTagMask(mod.value.keyword, mod.value.keywordList)
					if mod.name == "SupportedGemProperty" and mask == 0 then
						mask = GEM_TAG_BIT.all
					end
					if mask ~= 0 and mod.value.value ~= 0 then
						putU32(slvlBuf, mask)
						putI16(slvlBuf, mod.value.value)
						putU16(slvlBuf, 0)
						slvlCount = slvlCount + 1
					end
				elseif mod.name == "SkillData" and mod.type == "LIST" and type(mod.value) == "table" and skillDataOut ~= nil then
					local k = mod.value.key
					if k ~= nil then
						skillDataOut[k] = mod.value.value
					end
				elseif mod.name == "MinionModifier" and mod.type == "LIST" and type(mod.value) == "table" and type(mod.value.mod) == "table" and type(mod.value.mod.name) == "string" then
					-- Unwrap PoB2 MinionModifier into `"Minion:" .. inner.name` (strictly isolated from player stats!)
					writeOneMod(mod.value.mod, "Minion:" .. mod.value.mod.name, defSrcId, mod)
				elseif mod.name == "ExtraAura" and mod.type == "LIST" and type(mod.value) == "table" and type(mod.value.mod) == "table" and type(mod.value.mod.name) == "string" then
					-- Unwrap Sceptre/Presence ExtraAura into minion aura + (if not onlyAllies) player aura
					writeOneMod(mod.value.mod, "Minion:" .. mod.value.mod.name, defSrcId, mod)
					if not mod.value.onlyAllies then
						writeOneMod(mod.value.mod, mod.value.mod.name, defSrcId, mod)
					end
				else
					writeOneMod(mod, nil, defSrcId, nil)
				end
			end
		end
		return mStart, modsCount - mStart, sStart, slvlCount - sStart
	end

	-- =========================================================================
	-- 1. Constants & Base Player / Enemy / Pinnacle Mods (`CONS`)
	-- =========================================================================
	local cc = data.characterConstants or {}
	local dm = data.misc or {}
	local bs = data.bossStats or {}

	-- Collect base player/enemy initModDB mods from a clean env
	local basePlayerMods = new("ModList"):ModList()
	local baseEnemyMods = new("ModList"):ModList()
	local pinPlayerMods = new("ModList"):ModList()
	local pinEnemyMods = new("ModList"):ModList()

	-- Match CalcSetup.lua:initModDB & base player mods (level-independent base caps & defaults)
	local baseResMax = cc["base_maximum_all_resistances_%"] or 75
	local baseBlkMax = cc["object_inherent_base_maximum_block_%_from_ot"] or 50
	basePlayerMods:NewMod("FireResistMax", "BASE", baseResMax, "Base")
	basePlayerMods:NewMod("ColdResistMax", "BASE", baseResMax, "Base")
	basePlayerMods:NewMod("LightningResistMax", "BASE", baseResMax, "Base")
	basePlayerMods:NewMod("ChaosResistMax", "BASE", baseResMax, "Base")
	basePlayerMods:NewMod("BaseBlockChanceMax", "BASE", baseBlkMax, "Base")
	basePlayerMods:NewMod("BaseSpellBlockChanceMax", "BASE", baseBlkMax, "Base")
	basePlayerMods:NewMod("CritChanceCap", "BASE", 100, "Base")
	basePlayerMods:NewMod("CritMultiplier", "BASE", cc["base_critical_hit_damage_bonus"] or 100, "Base")
	basePlayerMods:NewMod("Evasion", "BASE", cc["base_evasion_rating"] or 7, "Base")
	basePlayerMods:NewMod("ManaRegen", "BASE", dm.ManaRegenBase or 0.04, "Base", { type = "PerStat", stat = "Mana", div = 1 }, { type = "Condition", var = "NoInherentManaRegen", neg = true })
	basePlayerMods:NewMod("MaximumRage", "BASE", (data.gameConstants and data.gameConstants["BaseMaximumRage"]) or 30, "Base")
	basePlayerMods:NewMod("PowerChargesMax", "BASE", cc["max_power_charges"] or 3, "Base")
	basePlayerMods:NewMod("FrenzyChargesMax", "BASE", cc["max_frenzy_charges"] or 3, "Base")
	basePlayerMods:NewMod("EnduranceChargesMax", "BASE", cc["max_endurance_charges"] or 3, "Base")
	basePlayerMods:NewMod("IgniteStacksMax", "BASE", 1, "Base")
	basePlayerMods:NewMod("BleedStacksMax", "BASE", 1, "Base")
	basePlayerMods:NewMod("PoisonStacksMax", "BASE", 1, "Base")
	basePlayerMods:NewMod("ProjectileCount", "BASE", 1, "Base")
	basePlayerMods:NewMod("TrapThrowingTime", "BASE", 0.6, "Base")
	basePlayerMods:NewMod("WarcryCastTime", "BASE", 0.8, "Base")
	basePlayerMods:NewMod("TotemPlacementTime", "BASE", 0.6, "Base")
	basePlayerMods:NewMod("BallistaPlacementTime", "BASE", 0.35, "Base")
	basePlayerMods:NewMod("Speed", "INC", 2, "Base", ModFlag.Attack, { type = "Multiplier", var = "Tailwind", limit = 10 })
	basePlayerMods:NewMod("Speed", "INC", 2, "Base", ModFlag.Cast, { type = "Multiplier", var = "Tailwind", limit = 10 })
	basePlayerMods:NewMod("Evasion", "INC", 10, "Base", { type = "Multiplier", var = "Tailwind", limit = 10 })
	basePlayerMods:NewMod("DeflectEffect", "INC", 1, "Base", { type = "Multiplier", var = "Tailwind", limit = 10 })
	basePlayerMods:NewMod("Damage", "INC", -10, "Base", { type = "Condition", var = "Intimidated" })
	basePlayerMods:NewMod("DamageTaken", "INC", 10, "Base", { type = "Condition", var = "Intimidated" })

	baseEnemyMods:NewMod("FireResistMax", "BASE", baseResMax, "Base")
	baseEnemyMods:NewMod("ColdResistMax", "BASE", baseResMax, "Base")
	baseEnemyMods:NewMod("LightningResistMax", "BASE", baseResMax, "Base")
	baseEnemyMods:NewMod("ChaosResistMax", "BASE", baseResMax, "Base")

	pinPlayerMods:NewMod("WarcryPower", "BASE", 20, "Boss")
	pinPlayerMods:NewMod("Multiplier:EnemyPower", "BASE", 20, "Boss")
	-- Sync Pinnacle base resistances with lua/engine_bridge.lua LADDER_BOSS_RESISTS (5-boss PoE2 1.0 mean: 24/0/12/0)
	pinEnemyMods:NewMod("FireResist", "BASE", 24, "Pinnacle")
	pinEnemyMods:NewMod("ColdResist", "BASE", 0, "Pinnacle")
	pinEnemyMods:NewMod("LightningResist", "BASE", 12, "Pinnacle")
	pinEnemyMods:NewMod("ChaosResist", "BASE", 0, "Pinnacle")
	pinEnemyMods:NewMod("CurseEffectOnSelf", "MORE", -50, "Unique", { type = "Condition", var = "Effective" })
	pinEnemyMods:NewMod("ExposureEffectOnSelf", "MORE", -50, "Unique", { type = "Condition", var = "Effective" })

	local bpStart, bpLen = appendModList(basePlayerMods, "Base")
	local beStart, beLen = appendModList(baseEnemyMods, "Base")
	local ppStart, ppLen = appendModList(pinPlayerMods, "Boss")
	local peStart, peLen = appendModList(pinEnemyMods, "Boss")

	-- =========================================================================
	-- 2. Classes (`CLSS`)
	-- =========================================================================
	local clssBuf = newBuf(1024)
	local clssCount = 0
	local classIds = {}
	for cid in pairs(tree.classes or {}) do
		if type(cid) == "number" then classIds[#classIds + 1] = cid end
	end
	table.sort(classIds)
	for _, cid in ipairs(classIds) do
		local c = tree.classes[cid]
		local cd = (tree.characterData and tree.characterData[cid]) or c
		local uw = (data.unarmedWeaponData and data.unarmedWeaponData[cid]) or { PhysicalMin = 2, PhysicalMax = 6, AttackRate = 1.65, CritChance = 5 }
		putU32(clssBuf, cid)
		putU32(clssBuf, internStr(c.name or ("Class_" .. cid)))
		putF64(clssBuf, cleanNum(cd.base_str or c.base_str or 7))
		putF64(clssBuf, cleanNum(cd.base_dex or c.base_dex or 7))
		putF64(clssBuf, cleanNum(cd.base_int or c.base_int or 7))
		putF64(clssBuf, cleanNum(uw.PhysicalMin or 2))
		putF64(clssBuf, cleanNum(uw.PhysicalMax or 6))
		putF64(clssBuf, cleanNum(uw.AttackRate or 1.65))
		putF64(clssBuf, cleanNum(uw.CritChance or 5))
		clssCount = clssCount + 1
	end

	-- =========================================================================
	-- 3. Passive Tree Nodes (`NODE`) + Attribute Options (`AOPT`)
	-- =========================================================================
	local nodeIds = {}
	for nid, node in pairs(tree.nodes or {}) do
		if type(nid) == "number" and type(node) == "table" then
			nodeIds[#nodeIds + 1] = nid
		end
	end
	table.sort(nodeIds)

	local nodeBuf = newBuf(#nodeIds * 32 + 64)
	local aoptBuf = newBuf(2048 * 12)
	local aoptCount = 0
	local defaultQuestNodeIds = {}
	local treeHashParts = { tostring(tree.treeVersion or latestTreeVersion or "1_0"), tostring(#nodeIds) }

	for _, nid in ipairs(nodeIds) do
		local node = tree.nodes[nid]
		treeHashParts[#treeHashParts + 1] = tostring(nid)

		-- Combine node.modList + node.keystoneMod (for Keystones)
		local combined = {}
		if type(node.modList) == "table" then
			for i = 1, #node.modList do combined[#combined + 1] = node.modList[i] end
		end
		if node.type == "Keystone" and type(node.keystoneMod) == "table" then
			combined[#combined + 1] = node.keystoneMod
		end
		local mStart, mLen, sStart, sLen = appendModList(combined, "Tree:" .. nid)

		local flags = 0
		if node.type == "Keystone" then flags = bit.bor(flags, 1) end
		if node.type == "Notable" then flags = bit.bor(flags, 2) end
		if node.type == "Socket" or node.isJewelSocket then flags = bit.bor(flags, 4) end
		if node.ascendancyName and node.ascendancyName ~= "" then flags = bit.bor(flags, 8) end
		if node.isAttribute then flags = bit.bor(flags, 16) end
		if node.isQuestReward then
			flags = bit.bor(flags, 32)
			local suf = tostring(node.stringId or ""):gsub("^QuestFlagRewardPassive", "")
			if DEFAULT_QUEST_SUFFIXES[suf] then
				flags = bit.bor(flags, 64)
				if #defaultQuestNodeIds < 15 then
					defaultQuestNodeIds[#defaultQuestNodeIds + 1] = nid
				end
			end
		end
		if node.type == "ClassStart" then flags = bit.bor(flags, 128) end
		if node.type == "AscendClassStart" then flags = bit.bor(flags, 256) end
		if node.isMultipleChoiceOption then flags = bit.bor(flags, 512) end

		local optStart = aoptCount
		local optLen = 0
		if node.isAttribute and type(node.options) == "table" and #node.options > 0 then
			for oi, opt in ipairs(node.options) do
				local omStart, omLen = appendModList(opt.modList, "Tree:" .. nid)
				putU32(aoptBuf, oi)
				putU32(aoptBuf, omStart)
				putU16(aoptBuf, omLen)
				putU16(aoptBuf, 0)
				aoptCount = aoptCount + 1
				optLen = optLen + 1
			end
		end
		if optLen == 0 then optStart = 0 end

		putU32(nodeBuf, nid)
		putU32(nodeBuf, internStr(node.name or ""))
		putU32(nodeBuf, internStr(node.ascendancyName or ""))
		putU32(nodeBuf, mStart)
		putU16(nodeBuf, mLen)
		putU16(nodeBuf, flags)
		putU16(nodeBuf, optStart)
		putU16(nodeBuf, optLen)
		putU32(nodeBuf, sStart)
		putU16(nodeBuf, sLen)
		putU16(nodeBuf, 0)
	end
	local nodeCount = #nodeIds
	local treeHash = fnv1a64(table.concat(treeHashParts, ","))

	-- Write `CONS` section now that we know `defaultQuestNodeIds`
	local consBuf = newBuf(4096)
	putF64(consBuf, cleanNum(cc["life_per_level"] or 12))
	putF64(consBuf, 16.0) -- CalcSetup.lua: base = 16
	putF64(consBuf, cleanNum(cc["mana_per_level"] or 4))
	putF64(consBuf, 30.0) -- CalcSetup.lua: base = 30
	putF64(consBuf, cleanNum(cc["base_evasion_rating"] or 7))
	putF64(consBuf, cleanNum(cc["accuracy_rating_per_level"] or 6))
	putF64(consBuf, cleanNum(cc["base_critical_hit_damage_bonus"] or 100))
	putF64(consBuf, cleanNum(dm.ManaRegenBase or 0.04))
	putF64(consBuf, cleanNum(baseResMax))
	putF64(consBuf, cleanNum(baseBlkMax))
	putF64(consBuf, cleanNum(cc["maximum_physical_damage_reduction_%"] or 90))
	putF64(consBuf, cleanNum(dm.pinnacleBossDPSMult or (8 / 4.4)))
	putF64(consBuf, cleanNum(dm.pinnacleBossPen or 3.0))
	putF64(consBuf, cleanNum(bs.PinnacleArmourMean or 100))
	putF64(consBuf, cleanNum(bs.PinnacleEvasionMean or 100))
	putF64(consBuf, cleanNum(dm.stdBossDPSMult or (4 / 4.4)))
	for _, tbl in ipairs({ data.monsterDamageTable, data.monsterAccuracyTable, data.monsterEvasionTable, data.monsterArmourTable }) do
		for lvl = 1, 100 do
			putF64(consBuf, cleanNum(tbl and tbl[lvl] or 0))
		end
	end
	putU32(consBuf, bpStart)
	putU32(consBuf, bpLen)
	putU32(consBuf, beStart)
	putU32(consBuf, beLen)
	putU32(consBuf, ppStart)
	putU32(consBuf, ppLen)
	putU32(consBuf, peStart)
	putU32(consBuf, peLen)
	putU32(consBuf, #defaultQuestNodeIds)
	for i = 1, 15 do
		putU32(consBuf, defaultQuestNodeIds[i] or 0)
	end

	-- =========================================================================
	-- 3B. Minion Tables (`MNTB`), Minion Definitions (`MINI`), and Skill Scaling (`MLVL`)
	-- =========================================================================
	local mntbBuf = newBuf(2048)
	for lvl = 1, 100 do
		putF64(mntbBuf, cleanNum(data.monsterAllyDamageTable and data.monsterAllyDamageTable[lvl] or 0))
	end
	for lvl = 1, 100 do
		putF64(mntbBuf, cleanNum(data.monsterAllyLifeTable and data.monsterAllyLifeTable[lvl] or 0))
	end
	for lvl = 1, 40 do
		putU16(mntbBuf, cleanNum(data.minionLevelTable and data.minionLevelTable[lvl] or (lvl * 2)))
	end
	local mCritBonus = cleanNum(data.monsterConstants and data.monsterConstants["base_critical_hit_damage_bonus"] or 30)
		+ cleanNum(data.playerMinionIntrinsicStats and data.playerMinionIntrinsicStats["base_critical_hit_damage_bonus"] or 70)
	putF64(mntbBuf, cleanNum(dm.SpectreBeastDamageFixup or 1.25))
	putF64(mntbBuf, mCritBonus)

	local minionKeys = {}
	for mk, md in pairs(data.minions or {}) do
		if type(mk) == "string" and type(md) == "table" then
			minionKeys[#minionKeys + 1] = mk
		end
	end
	table.sort(minionKeys)

	local minionKeyToIdx = {}
	local miniBuf = newBuf(#minionKeys * 72 + 64)
	local mlvlBuf = newBuf(2048 * 56)
	local mlvlCount = 0

	local dummyEnvMinion = { useAltGemQualityStats = false }
	for idx0, mk in ipairs(minionKeys) do
		local md = data.minions[mk]
		minionKeyToIdx[mk] = idx0 - 1

		-- Resolve primary minion skill (first valid skill in skillList, fallback MeleeAtAnimationSpeed)
		local pSkillId = nil
		if type(md.skillList) == "table" then
			for _, skId in ipairs(md.skillList) do
				if data.skills[skId] then
					pSkillId = skId
					break
				end
			end
		end
		if not pSkillId then pSkillId = "MeleeAtAnimationSpeed" end
		local mge = data.skills[pSkillId]
		local mss = mge and mge.statSets and mge.statSets[1]
		local mst = (mge and mge.skillTypes) or {}
		local mbf = (mss and mss.baseFlags) or {}

		local mIsSpell = (mbf.spell == true) or (mst[SkillType.Spell] == true)
		local mIsAttack = (not mIsSpell) and ((mbf.attack == true) or (mst[SkillType.Attack] == true) or true)
		local mIsMelee = (mbf.melee == true) or (mst[SkillType.Melee] == true)
		local mIsProj = (mbf.projectile == true) or (not mIsMelee and mst[SkillType.Projectile] == true)
		-- PoB2 CalcActiveSkill.lua sets ModFlag.Area strictly from baseFlags.area (not skillTypes[SkillType.Area],
		-- e.g. FrostBoltSkeletonMageMinion is a Projectile spell whose bolt does NOT inherit ModFlag.Area!)
		local mIsArea = (mbf.area == true)
		local isBeastOrSpectre = mk:match("^Metadata/Monsters/") ~= nil
		local isUniqueBoss = (type(md.extraFlags) == "table" and md.extraFlags.uniqueBoss == true)

		local mMf = ModFlag.Hit
		if mIsAttack then
			mMf = OR64(mMf, ModFlag.Attack)
		else
			mMf = OR64(mMf, ModFlag.Cast)
			if mIsSpell then mMf = OR64(mMf, ModFlag.Spell) end
		end
		if mIsMelee then
			mMf = OR64(mMf, ModFlag.Melee)
			mMf = OR64(mMf, ModFlag.MeleeHit)
		end
		if mIsProj then mMf = OR64(mMf, ModFlag.Projectile) end
		if mIsArea then mMf = OR64(mMf, ModFlag.Area) end

		local mKf = bit.bor(KeywordFlag.Hit, KeywordFlag.Minion)
		if mIsAttack then mKf = bit.bor(mKf, KeywordFlag.Attack) end
		if mIsSpell then mKf = bit.bor(mKf, KeywordFlag.Spell) end
		if mst[SkillType.Fire] then mKf = bit.bor(mKf, KeywordFlag.Fire) end
		if mst[SkillType.Cold] then mKf = bit.bor(mKf, KeywordFlag.Cold) end
		if mst[SkillType.Lightning] then mKf = bit.bor(mKf, KeywordFlag.Lightning) end
		if mst[SkillType.Chaos] then mKf = bit.bor(mKf, KeywordFlag.Chaos) end
		if mst[SkillType.Physical] then mKf = bit.bor(mKf, KeywordFlag.Physical) end

		-- Innate minion mods (minionData.modList + damageFixup if present)
		local innateList = {}
		if type(md.modList) == "table" then
			for _, im in ipairs(md.modList) do innateList[#innateList + 1] = im end
		end
		if type(md.damageFixup) == "number" and md.damageFixup ~= 0 then
			innateList[#innateList + 1] = modLib.createMod("Damage", "MORE", -100 * md.damageFixup, "Damage Fixup", ModFlag.Attack)
			innateList[#innateList + 1] = modLib.createMod("Speed", "MORE", 100 * md.damageFixup, "Damage Fixup", ModFlag.Attack)
		end
		-- For attack minions with a non-trivial primary skill (like RavenousSwarmAttack / FireBombSkeletonMinion),
		-- also include level-1 primary skill mods if not emitting a full 35-level MLVL table.
		local mgl1 = (mge and mge.levels and mge.levels[1]) or {}
		local msl1 = (mss and mss.levels and mss.levels[1]) or {}
		local baseMult = cleanNumOrNil(mgl1.baseMultiplier) or cleanNumOrNil(msl1.baseMultiplier) or 1.0
		local dmgEff = cleanNumOrNil(mgl1.damageEffectiveness) or cleanNumOrNil(msl1.damageEffectiveness) or 1.0
		local castTime = cleanNumOrNil(mgl1.castTime) or cleanNumOrNil(mge and mge.castTime) or 1.0
		local atkSpdFinal = cleanNumOrNil(mgl1.attackSpeedMultiplier) or cleanNumOrNil(msl1.attackSpeedMultiplier) or 0.0
		local skillCrit = cleanNumOrNil(mgl1.critChance) or cleanNumOrNil(msl1.critChance) or cleanNumOrNil(md.critChance) or 5.0
		local skillCd = cleanNumOrNil(mgl1.cooldown) or cleanNumOrNil(msl1.cooldown) or 0.0
		if skillCd > 0 then
			innateList[#innateList + 1] = modLib.createMod("Cooldown", "BASE", skillCd, "MinionSkill:" .. pSkillId)
		end
		if pSkillId == "LivingBombFireDjinn" then
			innateList[#innateList + 1] = modLib.createMod("DetonationTime", "BASE", 3.0, "MinionSkill:" .. pSkillId)
			innateList[#innateList + 1] = modLib.createMod("ActiveEarthquakeLimit", "BASE", 3, "MinionSkill:" .. pSkillId)
		end

		local mLvlStart = 0
		local mLvlCount = 0
		-- Emit 35-level MLVL scaling table for spell minions OR built-in player minions (non-Metadata/Monsters)
		local emitLevels = mIsSpell or (not isBeastOrSpectre and mge ~= nil and mss ~= nil and pSkillId ~= "MeleeAtAnimationSpeed" and pSkillId ~= "MinionMelee" and pSkillId ~= "MinionMeleeStep" and pSkillId ~= "MinionMeleeBow")
		if emitLevels and mge and mss then
			mLvlStart = mlvlCount
			for gemLvl = 1, 35 do
				local mActorLvl = cleanNum(data.minionLevelTable and data.minionLevelTable[gemLvl] or (gemLvl * 2))
				if mActorLvl < 1 then mActorLvl = 1 end
				if mActorLvl > 100 then mActorLvl = 100 end
				local mSkLvl = 1
				if type(mge.levels) == "table" and #mge.levels > 1 then
					for lv, ldata in ipairs(mge.levels) do
						if (ldata.levelRequirement or 0) > mActorLvl then
							break
						else
							mSkLvl = lv
						end
					end
				end
				local mml = new("ModList"):ModList()
				local meff = { grantedEffect = mge, level = mSkLvl, quality = 0, actorLevel = mActorLvl, srcInstance = {} }
				pcall(calcs.mergeSkillInstanceMods, dummyEnvMinion, mml, meff, mss)
				local mgCur = (mge.levels and (mge.levels[mSkLvl] or mge.levels[1])) or {}
				local msCur = (mss.levels and (mss.levels[mSkLvl] or mss.levels[1])) or {}
				local dmv = mgCur.damageMultiplier or msCur.damageMultiplier
				if type(dmv) == "number" and dmv ~= 0 then
					mml:NewMod("Damage", "MORE", dmv, "MinionSkill:" .. pSkillId, ModFlag.Attack)
				end
				local msData = {}
				local mmStart, mmLen = appendModList(mml, "MinionSkill:" .. pSkillId, msData)
				local mbMin = {
					cleanNum(msData.PhysicalMin), cleanNum(msData.LightningMin),
					cleanNum(msData.ColdMin), cleanNum(msData.FireMin), cleanNum(msData.ChaosMin),
				}
				local mbMax = {
					cleanNum(msData.PhysicalMax), cleanNum(msData.LightningMax),
					cleanNum(msData.ColdMax), cleanNum(msData.FireMax), cleanNum(msData.ChaosMax),
				}
				local bm = cleanNumOrNil(mgCur.baseMultiplier) or cleanNumOrNil(msCur.baseMultiplier) or 1.0
				local cc = cleanNumOrNil(mgCur.critChance) or cleanNumOrNil(msCur.critChance) or cleanNumOrNil(msData.CritChance) or skillCrit
				for di = 1, 5 do putF32(mlvlBuf, mbMin[di]) end
				for di = 1, 5 do putF32(mlvlBuf, mbMax[di]) end
				putF32(mlvlBuf, bm)
				putF32(mlvlBuf, cc)
				putU32(mlvlBuf, mmStart)
				putU16(mlvlBuf, mmLen)
				putU16(mlvlBuf, mActorLvl)
				mlvlCount = mlvlCount + 1
				mLvlCount = mLvlCount + 1
			end
		end

		local inStart, inLen = appendModList(innateList, "Minion:" .. mk)

		local mFlags = 0
		if mIsAttack then mFlags = bit.bor(mFlags, 1) end
		if mIsSpell then mFlags = bit.bor(mFlags, 2) end
		if mIsMelee then mFlags = bit.bor(mFlags, 4) end
		if mIsProj then mFlags = bit.bor(mFlags, 8) end
		if mIsArea then mFlags = bit.bor(mFlags, 16) end
		if md.baseDamageIgnoresAttackSpeed then mFlags = bit.bor(mFlags, 32) end
		if isBeastOrSpectre then mFlags = bit.bor(mFlags, 64) end
		if md.hostile then mFlags = bit.bor(mFlags, 128) end
		if isUniqueBoss then mFlags = bit.bor(mFlags, 256) end
		if mLvlCount > 0 then mFlags = bit.bor(mFlags, 512) end

		local atkT = cleanNum(md.attackTime)
		if atkT <= 0 then atkT = 1.5 end

		-- MINI record (72 bytes, 8-byte aligned)
		putU64(miniBuf, mMf)
		putU32(miniBuf, internStr(mk))
		putU32(miniBuf, internStr(md.name or mk))
		putU32(miniBuf, mKf)
		putU32(miniBuf, mFlags)
		putU32(miniBuf, inStart)
		putU32(miniBuf, mLvlStart)
		putF32(miniBuf, cleanNum(md.life or 1.0))
		putF32(miniBuf, cleanNum(md.damage or 1.0))
		putF32(miniBuf, cleanNum(md.damageSpread or 0.2))
		putF32(miniBuf, atkT)
		putF32(miniBuf, skillCrit)
		putF32(miniBuf, baseMult)
		putF32(miniBuf, dmgEff)
		putF32(miniBuf, castTime)
		putF32(miniBuf, atkSpdFinal)
		putU16(miniBuf, inLen)
		putU16(miniBuf, mLvlCount)
	end
	local miniCount = #minionKeys

	-- =========================================================================
	-- 4. Gems & Supports (`GEMS`, `GLVL`, `SKTY`, `GMNI`) — Level 1..35 scaling tables!
	-- =========================================================================
	local dummyEnv = { useAltGemQualityStats = false }
	local gemsBuf = newBuf(2000 * 72)
	local gmniBuf = newBuf(2000 * 24)
	local glvlBuf = newBuf(25000 * 96)
	local sktyBuf = newBuf(32000)
	local gemsCount = 0
	local glvlCount = 0
	local sktyCount = 0

	-- Collect all data.gems + any granted-only skills from data.skills not already covered
	local gemKeys = {}
	local coveredGranted = {}
	for gid, g in pairs(data.gems or {}) do
		if type(g) == "table" and g.grantedEffectId and data.skills[g.grantedEffectId] then
			gemKeys[#gemKeys + 1] = { id = gid, gem = g, ge = data.skills[g.grantedEffectId] }
			coveredGranted[g.grantedEffectId] = true
		end
	end
	-- Also include standalone item/ascendancy granted skills (excluding Monster/Spectre skills to stay lean)
	for geId, ge in pairs(data.skills or {}) do
		if not coveredGranted[geId] and type(ge) == "table" and not ge.fromMonster and not ge.isSpectre and ge.name and ge.statSets and ge.statSets[1] and ge.levels then
			if not tostring(geId):match("^Monster") and not tostring(geId):match("^GS") and not tostring(geId):match("^GA") and not tostring(geId):match("^MP") and not tostring(geId):match("^MA") then
				gemKeys[#gemKeys + 1] = { id = geId, gem = nil, ge = ge }
			end
		end
	end
	table.sort(gemKeys, function(a, b) return a.id < b.id end)

	for _, entry in ipairs(gemKeys) do
		local gid = entry.id
		local g = entry.gem
		local ge = entry.ge
		local ss = ge.statSets and ge.statSets[1]
		local isSupport = ge.support == true
		local skillTypes = ge.skillTypes or {}
		local baseFlags = (ss and ss.baseFlags) or {}

		local isAttack = (baseFlags.attack == true) or (not baseFlags.nonWeaponAttack and skillTypes[SkillType.Attack] == true)
		local isSpell = (baseFlags.spell == true) or (skillTypes[SkillType.Spell] == true)
		local isMelee = (baseFlags.melee == true) or (skillTypes[SkillType.Melee] == true)
		local isProj = (baseFlags.projectile == true) or (not isMelee and skillTypes[SkillType.Projectile] == true)
		local isArea = (baseFlags.area == true) or (skillTypes[SkillType.Area] == true)
		local isDot = (baseFlags.dot == true) or (skillTypes[SkillType.DamageOverTime] == true and not isAttack and not isSpell)
		local isHit = baseFlags.hit
		if isHit == nil then
			isHit = (skillTypes[SkillType.Attack] == true) or (skillTypes[SkillType.Damage] == true) or (skillTypes[SkillType.Projectile] == true) or (skillTypes[SkillType.Hit] == true)
		end
		local isMinion = (skillTypes[SkillType.Minion] == true) or (skillTypes[SkillType.CreatesMinion] == true)
		local isTotem = (baseFlags.totem == true) or (skillTypes[SkillType.SummonsTotem] == true) or (skillTypes[SkillType.UsedByTotem] == true)
		local isTrap = (baseFlags.trap == true) or (skillTypes[SkillType.ThrowsTrap] == true) or (skillTypes[SkillType.TriggeredByTrap] == true)
		local isWarcry = (baseFlags.warcry == true) or (skillTypes[SkillType.Warcry] == true)
		local isChannel = (baseFlags.channel == true) or (skillTypes[SkillType.Channel] == true)
		local isTriggered = (skillTypes[SkillType.Triggered] == true)
		local isCrossbow = (skillTypes[SkillType.CrossbowSkill] == true) or (skillTypes[SkillType.CrossbowAmmoSkill] == true)
		local isShieldAtk = (baseFlags.shieldAttack == true) or (skillTypes[SkillType.RequiresShield] == true)
		local isPersistent = (skillTypes[SkillType.Persistent] == true) or (skillTypes[SkillType.Buff] == true)
		local isIgnite = (skillTypes[SkillType.Ignite] == true)
		local isBleed = (skillTypes[SkillType.Bleed] == true)
		local isPoison = (skillTypes[SkillType.Poison] == true)

		local gFlags = 0
		if isSupport then gFlags = bit.bor(gFlags, 1) end
		if isAttack then gFlags = bit.bor(gFlags, 2) end
		if isSpell then gFlags = bit.bor(gFlags, 4) end
		if isMelee then gFlags = bit.bor(gFlags, 8) end
		if isProj then gFlags = bit.bor(gFlags, 16) end
		if isArea then gFlags = bit.bor(gFlags, 32) end
		if isDot then gFlags = bit.bor(gFlags, 64) end
		if isHit then gFlags = bit.bor(gFlags, 128) end
		if isMinion then gFlags = bit.bor(gFlags, 256) end
		if isTotem then gFlags = bit.bor(gFlags, 512) end
		if isTrap then gFlags = bit.bor(gFlags, 1024) end
		if isWarcry then gFlags = bit.bor(gFlags, 2048) end
		if isChannel then gFlags = bit.bor(gFlags, 4096) end
		if isTriggered then gFlags = bit.bor(gFlags, 8192) end
		if isCrossbow then gFlags = bit.bor(gFlags, 16384) end
		if isShieldAtk then gFlags = bit.bor(gFlags, 32768) end
		if isPersistent then gFlags = bit.bor(gFlags, 65536) end
		if isIgnite then gFlags = bit.bor(gFlags, 131072) end
		if isBleed then gFlags = bit.bor(gFlags, 262144) end
		if isPoison then gFlags = bit.bor(gFlags, 524288) end

		-- Exact PoB2 ModFlag & KeywordFlag for this skill
		local mf = 0
		if isHit then mf = OR64(mf, ModFlag.Hit) end
		if isAttack then
			mf = OR64(mf, ModFlag.Attack)
		else
			mf = OR64(mf, ModFlag.Cast)
			if isSpell then mf = OR64(mf, ModFlag.Spell) end
		end
		if isMelee then mf = OR64(mf, ModFlag.Melee) end
		if isProj then mf = OR64(mf, ModFlag.Projectile) end
		if isArea then mf = OR64(mf, ModFlag.Area) end
		if isDot then mf = OR64(mf, ModFlag.Dot) end

		local kf = 0
		if isHit then kf = bit.bor(kf, KeywordFlag.Hit) end
		if skillTypes[SkillType.Aura] then kf = bit.bor(kf, KeywordFlag.Aura) end
		if skillTypes[SkillType.AppliesCurse] then kf = bit.bor(kf, KeywordFlag.Curse) end
		if isWarcry then kf = bit.bor(kf, KeywordFlag.Warcry) end
		if skillTypes[SkillType.Movement] then kf = bit.bor(kf, KeywordFlag.Movement) end
		if skillTypes[SkillType.Lightning] then kf = bit.bor(kf, KeywordFlag.Lightning) end
		if skillTypes[SkillType.Cold] then kf = bit.bor(kf, KeywordFlag.Cold) end
		if skillTypes[SkillType.Fire] then kf = bit.bor(kf, KeywordFlag.Fire) end
		if skillTypes[SkillType.Chaos] then kf = bit.bor(kf, KeywordFlag.Chaos) end
		if skillTypes[SkillType.Physical] then kf = bit.bor(kf, KeywordFlag.Physical) end
		if isTotem then kf = bit.bor(kf, KeywordFlag.Totem) end
		if isTrap then kf = bit.bor(kf, KeywordFlag.Trap) end
		if isAttack then kf = bit.bor(kf, KeywordFlag.Attack) end
		if isSpell then kf = bit.bor(kf, KeywordFlag.Spell) end
		if isMinion then kf = bit.bor(kf, KeywordFlag.Minion) end

		-- Gem tag bitmask for `+X to Level of ... Skills` resolution
		local tagBits = GEM_TAG_BIT.all
		if g and type(g.tags) == "table" then
			for tk, tv in pairs(g.tags) do
				if tv then
					local tb = GEM_TAG_BIT[tostring(tk):lower()]
					if tb then tagBits = bit.bor(tagBits, tb) end
				end
			end
		end
		if isAttack then tagBits = bit.bor(tagBits, GEM_TAG_BIT.attack) end
		if isSpell then tagBits = bit.bor(tagBits, GEM_TAG_BIT.spell) end
		if isMelee then tagBits = bit.bor(tagBits, GEM_TAG_BIT.melee) end
		if isProj then tagBits = bit.bor(tagBits, GEM_TAG_BIT.projectile) end
		if isArea then tagBits = bit.bor(tagBits, GEM_TAG_BIT.area) end
		if isMinion then tagBits = bit.bor(tagBits, GEM_TAG_BIT.minion) end
		if isTotem then tagBits = bit.bor(tagBits, GEM_TAG_BIT.totem) end
		if isTrap then tagBits = bit.bor(tagBits, GEM_TAG_BIT.trap) end
		if isWarcry then tagBits = bit.bor(tagBits, GEM_TAG_BIT.warcry) end
		if skillTypes[SkillType.Physical] then tagBits = bit.bor(tagBits, GEM_TAG_BIT.physical) end
		if skillTypes[SkillType.Fire] then tagBits = bit.bor(tagBits, GEM_TAG_BIT.fire, GEM_TAG_BIT.elemental) end
		if skillTypes[SkillType.Cold] then tagBits = bit.bor(tagBits, GEM_TAG_BIT.cold, GEM_TAG_BIT.elemental) end
		if skillTypes[SkillType.Lightning] then tagBits = bit.bor(tagBits, GEM_TAG_BIT.lightning, GEM_TAG_BIT.elemental) end
		if skillTypes[SkillType.Chaos] then tagBits = bit.bor(tagBits, GEM_TAG_BIT.chaos) end

		-- Allowed weapon type mask
		local wMask = 0
		if type(ge.weaponTypes) == "table" then
			for wt, ok in pairs(ge.weaponTypes) do
				if ok and WEAPON_TYPE_BIT[wt] then
					wMask = bit.bor(wMask, WEAPON_TYPE_BIT[wt])
				end
			end
		end

		-- Skill types flat slice
		local stStart = sktyCount
		local stIds = {}
		for stId, en in pairs(skillTypes) do
			if en and type(stId) == "number" and stId >= 0 and stId < 65535 then
				stIds[#stIds + 1] = stId
			end
		end
		table.sort(stIds)
		for _, stId in ipairs(stIds) do
			putU16(sktyBuf, stId)
			sktyCount = sktyCount + 1
		end
		local stLen = #stIds
		if stLen == 0 then stStart = 0 end

		-- Level 1..35 scaling table (supports with 1 level emit 1 row; active skills emit 1..min(maxLvl, 35))
		local lvlStart = glvlCount
		local maxLvl = 1
		if type(ge.levels) == "table" then
			for k in pairs(ge.levels) do
				if type(k) == "number" and k > maxLvl then maxLvl = k end
			end
		end
		if maxLvl > 35 then maxLvl = 35 end
		if isSupport and maxLvl > 1 then
			-- Check if support actually varies across levels (most PoE2 supports have level 1 only)
			if not ge.levels[2] then maxLvl = 1 end
		end

		local lvlCount = 0
		local gemSlvlStart = 0
		local gemSlvlLen = 0
		local gemExtraFlags = 0
		for lvl = 1, maxLvl do
			local gl = (ge.levels and (ge.levels[lvl] or ge.levels[1])) or {}
			local sl = (ss and ss.levels and (ss.levels[lvl] or ss.levels[1])) or {}

			local ml = new("ModList"):ModList()
			local eff = {
				grantedEffect = ge,
				gemData = g,
				level = lvl,
				quality = 0,
				srcInstance = {},
			}
			if ss then
				pcall(calcs.mergeSkillInstanceMods, dummyEnv, ml, eff, ss)
			end
			-- Crossbow shooting skills (`<Name>Player`) inherit `CrossbowBoltCount` and `ReloadSpeed` from their
			-- sibling `<Name>AmmoPlayer` skill (`CalcOffence.lua:462`); merge them so Rust `poe2_calcs` gets exact clip sizes!
			if isCrossbow and type(ge.id) == "string" and ml:Sum("BASE", nil, "CrossbowBoltCount") <= 0 then
				local ammoId = ge.id:gsub("Player$", "AmmoPlayer")
				local ammoGe = (ammoId ~= ge.id) and data.skills and data.skills[ammoId] or nil
				local ammoSs = ammoGe and ammoGe.statSets and ammoGe.statSets[1]
				if ammoGe and ammoSs then
					local ammoMl = new("ModList"):ModList()
					local ammoEff = { grantedEffect = ammoGe, gemData = g, level = lvl, quality = 0, srcInstance = {} }
					pcall(calcs.mergeSkillInstanceMods, dummyEnv, ammoMl, ammoEff, ammoSs)
					local bolts = ammoMl:Sum("BASE", nil, "CrossbowBoltCount")
					if bolts > 0 then
						ml:NewMod("CrossbowBoltCount", "BASE", bolts, "Skill:" .. ammoId)
					end
				end
			end
			-- Also include grantedEffectLevel damageMultiplier as MORE attack damage (CalcActiveSkill.lua:978)
			local dmgMultVal = gl.damageMultiplier or sl.damageMultiplier
			if type(dmgMultVal) == "number" and dmgMultVal ~= 0 then
				ml:NewMod("Damage", "MORE", dmgMultVal, "Skill:" .. (ge.id or gid), ModFlag.Attack)
			end

			local sData = {}
			local lmStart, lmLen, lsStart, lsLen = appendModList(ml, "Skill:" .. (ge.id or gid), sData)
			if lvl == 1 and lsLen > 0 then
				gemSlvlStart = lsStart
				gemSlvlLen = lsLen
			end
			if lvl == 1 then
				if sData.minionUseBowAndQuiver then gemExtraFlags = bit.bor(gemExtraFlags, 8) end
			end

			local bMin = {
				cleanNum(sData.PhysicalMin),
				cleanNum(sData.LightningMin),
				cleanNum(sData.ColdMin),
				cleanNum(sData.FireMin),
				cleanNum(sData.ChaosMin),
			}
			local bMax = {
				cleanNum(sData.PhysicalMax),
				cleanNum(sData.LightningMax),
				cleanNum(sData.ColdMax),
				cleanNum(sData.FireMax),
				cleanNum(sData.ChaosMax),
			}

			local baseMult = cleanNumOrNil(gl.baseMultiplier) or cleanNumOrNil(sl.baseMultiplier) or 1.0
			local dmgEff = cleanNumOrNil(sData.damageEffectiveness) or cleanNumOrNil(gl.damageEffectiveness) or cleanNumOrNil(sl.damageEffectiveness) or (isAttack and baseMult or 1.0)
			local critC = cleanNumOrNil(gl.critChance) or cleanNumOrNil(sl.critChance) or cleanNumOrNil(sData.CritChance) or 0.0
			local manaC = 0.0
			if type(gl.cost) == "table" and type(gl.cost.Mana) == "number" then
				manaC = gl.cost.Mana
			elseif type(sl.cost) == "table" and type(sl.cost.Mana) == "number" then
				manaC = sl.cost.Mana
			end
			local castT = cleanNumOrNil(sData.castTimeOverride) or cleanNumOrNil(gl.castTime) or cleanNumOrNil(ge.castTime) or 1.0
			local atkTimeMs = cleanNumOrNil(sData.attackTime) or cleanNumOrNil(gl.attackTime) or cleanNumOrNil(sl.attackTime) or 0.0
			local atkSpdM = cleanNumOrNil(gl.attackSpeedMultiplier) or cleanNumOrNil(sl.attackSpeedMultiplier) or 0.0
			local addAtkT = cleanNumOrNil(gl.additionalAttackTime) or cleanNumOrNil(sl.additionalAttackTime) or 0.0
			local cdVal = cleanNumOrNil(sData.cooldown) or cleanNumOrNil(gl.cooldown) or cleanNumOrNil(sl.cooldown) or 0.0
			local minChanT = cleanNumOrNil(sData.minChannelTime) or 0.0
			local hitTimeOv = cleanNumOrNil(sData.hitTimeOverride) or cleanNumOrNil(sData.timeOverride) or 0.0
			local maxHitRate = cleanNumOrNil(sData.maxHitRatePerEnemy) or 0.0
			-- Mirror Official spreadRain() (1-storm baseline) + maxHitRatePerEnemy clamp (`rain_bolt_spread`).
			local rainLimit = ({ FirestormPlayer = 1, IcestormPlayer = 1, RainOfArrowsPlayer = 1 })[ge.id]
			if rainLimit then
				local r1 = cleanNumOrNil(sData.radius)
				local r2 = cleanNumOrNil(sData.radiusSecondary)
				local baseDelay = hitTimeOv
				if ge.id == "IcestormPlayer" and (not r2 or baseDelay <= 0) then
					r2 = r2 or 26
					if baseDelay <= 0 then baseDelay = 0.15 end
				end
				if r1 and r2 and baseDelay > 0 then
					local impact = math.min(r1, r2)
					local storm = math.max(r1, r2)
					local delay = baseDelay / math.min(1, ((impact + 5) / storm) ^ 2)
					hitTimeOv = math.max(delay / rainLimit, math.min(baseDelay, maxHitRate))
				end
			end
			if hitTimeOv > 0 and maxHitRate > 0 and hitTimeOv < maxHitRate then
				hitTimeOv = maxHitRate
			end
			local storedUses = cleanNumOrNil(gl.storedUses) or cleanNumOrNil(sl.storedUses) or 1
			local reqLvl = cleanNumOrNil(gl.levelRequirement) or 0

			local eFlags = 0
			if sData.attackSpeedCannotBeModified then eFlags = bit.bor(eFlags, 1) end
			if sData.showAverage then eFlags = bit.bor(eFlags, 2) end
			if sData.doubleHitsWhenDualWielding then eFlags = bit.bor(eFlags, 4) end
			if sData.combinesHitsWhenDualWielding then eFlags = bit.bor(eFlags, 8) end
			if sData.castTimeOverridesAttackTime then eFlags = bit.bor(eFlags, 16) end
			if sData.channelRelease or (type(baseFlags) == "table" and baseFlags.channelRelease) then eFlags = bit.bor(eFlags, 32) end

			for di = 1, 5 do putF32(glvlBuf, bMin[di]) end
			for di = 1, 5 do putF32(glvlBuf, bMax[di]) end
			putF32(glvlBuf, baseMult)
			putF32(glvlBuf, dmgEff)
			putF32(glvlBuf, critC)
			putF32(glvlBuf, manaC)
			putF32(glvlBuf, castT)
			putF32(glvlBuf, atkTimeMs)
			putF32(glvlBuf, atkSpdM)
			putF32(glvlBuf, addAtkT)
			putF32(glvlBuf, cdVal)
			putF32(glvlBuf, minChanT)
			putF32(glvlBuf, hitTimeOv)
			putU32(glvlBuf, lmStart)
			putU16(glvlBuf, lmLen)
			putU16(glvlBuf, reqLvl)
			putU8(glvlBuf, lvl)
			putU8(glvlBuf, math.min(255, math.max(1, math.floor(storedUses))))
			putU16(glvlBuf, eFlags)
			glvlCount = glvlCount + 1
			lvlCount = lvlCount + 1
		end
		if lvlCount == 0 then lvlStart = 0 end

		-- Quality=20 delta mods (diff between quality=20 and quality=0 at level 1)
		local qModStart, qModLen = 0, 0
		if ss and type(ge.qualityStats) == "table" and #ge.qualityStats > 0 then
			local qStats = {}
			for _, qs in ipairs(ge.qualityStats) do
				if type(qs) == "table" and type(qs[1]) == "string" and type(qs[2]) == "number" then
					local qv = math.modf(qs[2] * 20)
					if qv ~= 0 then
						qStats[qs[1]] = (qStats[qs[1]] or 0) + qv
					end
				end
			end
			if next(qStats) ~= nil then
				local qml = new("ModList"):ModList()
				for stName, stVal in pairs(qStats) do
					local map = (type(ss.statMap) == "table" and ss.statMap[stName]) or (data.skillStatMap and data.skillStatMap[stName])
					if type(map) == "table" then
						for _, modOrGroup in ipairs(map) do
							if modOrGroup.name then
								local cm = copyTable(modOrGroup, true)
								cm.source = "Quality:" .. (ge.id or gid)
								local computedVal = map.value or (stVal * (map.mult or 1) / (map.div or 1) + (map.base or 0))
								if type(cm.value) == "table" and type(cm.value.mod) == "table" and cm.value.mod.value == nil then
									cm.value.mod.value = computedVal
								elseif type(cm.value) ~= "table" then
									cm.value = computedVal
								end
								qml:AddMod(cm)
							elseif type(modOrGroup) == "table" then
								for _, subMod in ipairs(modOrGroup) do
									if type(subMod) == "table" and subMod.name then
										local cm = copyTable(subMod, true)
										cm.source = "Quality:" .. (ge.id or gid)
										local computedVal = modOrGroup.value or (stVal * (modOrGroup.mult or 1) / (modOrGroup.div or 1) + (modOrGroup.base or 0))
										if type(cm.value) == "table" and type(cm.value.mod) == "table" and cm.value.mod.value == nil then
											cm.value.mod.value = computedVal
										elseif type(cm.value) ~= "table" then
											cm.value = computedVal
										end
										qml:AddMod(cm)
									end
								end
							end
						end
					end
				end
				if #qml > 0 then
					qModStart, qModLen = appendModList(qml, "Quality:" .. (ge.id or gid))
				end
			end
		end

		-- Write GEMS record (72 bytes, 8-byte aligned)
		putU64(gemsBuf, mf)
		putU32(gemsBuf, internStr(gid))
		putU32(gemsBuf, internStr((g and g.name) or ge.name or gid))
		putU32(gemsBuf, internStr(ge.id or gid))
		putU32(gemsBuf, gFlags)
		putU32(gemsBuf, kf)
		putU32(gemsBuf, tagBits)
		putU32(gemsBuf, wMask)
		putU32(gemsBuf, qModStart) -- qual20_mod_start
		putU32(gemsBuf, stStart)
		putU32(gemsBuf, lvlStart)
		putF32(gemsBuf, cleanNum(ge.castTime or 0))
		putU16(gemsBuf, qModLen) -- qual20_mod_len
		putU16(gemsBuf, stLen)
		putU16(gemsBuf, lvlCount)
		putU16(gemsBuf, cleanNum(g and g.reqStr or 0))
		putU16(gemsBuf, cleanNum(g and g.reqDex or 0))
		putU16(gemsBuf, cleanNum(g and g.reqInt or 0))
		putU8(gemsBuf, math.min(255, cleanNum(g and g.naturalMaxLevel or 20)))
		putU8(gemsBuf, math.min(255, cleanNum(ge.color or 4)))
		putZeros(gemsBuf, 6)

		-- Write paired GMNI record (24 bytes, 8-byte aligned)
		local defMinionIdx = 0xFFFFFFFF
		if type(ge.minionList) == "table" and ge.minionList[1] ~= nil then
			local mIdx = minionKeyToIdx[ge.minionList[1]]
			if mIdx ~= nil then defMinionIdx = mIdx end
		end
		local gRefLvl = (ge.levels and (ge.levels[20] or ge.levels[1])) or {}
		local sRefLvl = (ss and ss.levels and (ss.levels[20] or ss.levels[1])) or {}
		local spiritResFlat = cleanNum(gRefLvl.spiritReservationFlat or sRefLvl.spiritReservationFlat or 0)
		local isSpectreOrBeast = (ge.id == "SummonBeastPlayer") or (tostring(ge.name or ""):match("^Spectre") ~= nil) or (tostring(ge.name or ""):match("^Companion") ~= nil) or (baseFlags.summonBeast == true)
		if isSpectreOrBeast then gemExtraFlags = bit.bor(gemExtraFlags, 4) end
		if skillTypes[SkillType.CreatesGasCloud] then gemExtraFlags = bit.bor(gemExtraFlags, 2) end
		local limitStatId = 65535
		local defActCount = 0
		if ge.id == "RagingSpiritsPlayer" then
			limitStatId = internStat("ActiveRagingSpiritLimit")
		elseif ge.id == "RavenousSwarmPlayer" then
			limitStatId = internStat("RavenousSwarmLimit")
			defActCount = 1
		elseif ge.id == "WolfPackPlayer" then
			limitStatId = internStat("ActiveWolfLimit")
		elseif isSpectreOrBeast then
			defActCount = 1
		end
		putU32(gmniBuf, defMinionIdx)
		putF32(gmniBuf, spiritResFlat)
		putU32(gmniBuf, gemSlvlStart)
		putU16(gmniBuf, gemSlvlLen)
		putU16(gmniBuf, gemExtraFlags)
		putU16(gmniBuf, limitStatId)
		putU16(gmniBuf, defActCount)
		putU32(gmniBuf, 0)

		gemsCount = gemsCount + 1
	end

	-- =========================================================================
	-- 5. Base Items (`BASE`) — All data.itemBases with PoB2 ModParser implicits!
	-- =========================================================================
	local baseKeys = {}
	for bid, base in pairs(data.itemBases or {}) do
		if type(base) == "table" and type(base.name) == "string" then
			baseKeys[#baseKeys + 1] = bid
		end
	end
	table.sort(baseKeys)

	local baseBuf = newBuf(#baseKeys * 128 + 64)
	local baseNameToIdx = {}
	local baseIdToIdx = {}

	local function computeWeaponModFlags(base)
		local info = data.weaponTypeInfo and data.weaponTypeInfo[base.type]
		if not info then return 0 end
		local mf = ModFlag[info.flag] or 0
		if base.type ~= "None" then
			mf = OR64(mf, ModFlag.Weapon)
			if info.oneHand then
				mf = OR64(mf, ModFlag.Weapon1H)
			else
				mf = OR64(mf, ModFlag.Weapon2H)
			end
			if info.melee then
				mf = OR64(mf, ModFlag.WeaponMelee)
			else
				mf = OR64(mf, ModFlag.WeaponRanged)
			end
		end
		return mf
	end

	local function resolveBaseSlotAndKind(base)
		local t = base.type or ""
		local tags = base.tags or {}
		local slot = SLOT_CODE[t] or 0
		local kind = 0
		local bFlags = 0
		if base.weapon or t == "Wand" or t == "Sceptre" or t == "Staff" then
			slot = 1
			kind = base.weapon and 1 or 0
			local info = data.weaponTypeInfo and data.weaponTypeInfo[t]
			if info and not info.oneHand then bFlags = bit.bor(bFlags, 1) end
			if t == "Staff" or t == "Quarterstaff" or t == "Bow" or t == "Crossbow" or t == "Two Hand Mace" or t == "Two Hand Sword" or t == "Two Hand Axe" or t == "Talisman" then
				bFlags = bit.bor(bFlags, 1)
			end
			if t == "Wand" or t == "Sceptre" or t == "Staff" then bFlags = bit.bor(bFlags, 16) end
			if t == "Bow" then bFlags = bit.bor(bFlags, 32) end
			if t == "Crossbow" then bFlags = bit.bor(bFlags, 64) end
		elseif t == "Quiver" then
			slot = 2; kind = 0; bFlags = bit.bor(bFlags, 4)
		elseif tags.shield or t == "Focus" or t == "Buckler" or t == "Targe" or t == "Crest Shield" or t == "Tower Shield" then
			slot = 2; kind = 2
			if t == "Focus" then
				bFlags = bit.bor(bFlags, 8)
			else
				bFlags = bit.bor(bFlags, 2)
			end
		elseif base.armour then
			kind = 2
		elseif t == "Jewel" then
			slot = 10; kind = 3
		elseif base.flask or t == "Flask" then
			slot = 11; kind = 4
		elseif base.charm or t == "Charm" then
			slot = 12; kind = 5
		end
		return slot, kind, bFlags
	end

	for idx0, bid in ipairs(baseKeys) do
		local base = data.itemBases[bid]
		local bIdx = idx0 - 1
		baseIdToIdx[bid] = bIdx
		if baseNameToIdx[base.name] == nil then
			baseNameToIdx[base.name] = bIdx
		end

		local impMods = {}
		if type(base.implicit) == "string" and base.implicit ~= "" then
			for line in base.implicit:gmatch("[^\r\n]+") do
				local midLine = applyRangeMidpoint(line)
				local parsed = modLib.parseMod(midLine)
				if type(parsed) == "table" then
					for _, pm in ipairs(parsed) do impMods[#impMods + 1] = pm end
				end
			end
		end
		local imStart, imLen, isStart, isLen = appendModList(impMods, "Base:" .. base.name)
		local wmf = computeWeaponModFlags(base)
		local slotCode, itemKind, bFlags = resolveBaseSlotAndKind(base)
		local w = base.weapon or {}
		local a = base.armour or {}
		local r = base.req or {}

		putU64(baseBuf, wmf)
		putU32(baseBuf, internStr(bid))
		putU32(baseBuf, internStr(base.name))
		putU32(baseBuf, internStr(base.type or ""))
		putU32(baseBuf, imStart)
		putU32(baseBuf, isStart)
		putF32(baseBuf, cleanNum(w.PhysicalMin))
		putF32(baseBuf, cleanNum(w.LightningMin))
		putF32(baseBuf, cleanNum(w.ColdMin))
		putF32(baseBuf, cleanNum(w.FireMin))
		putF32(baseBuf, cleanNum(w.ChaosMin))
		putF32(baseBuf, cleanNum(w.PhysicalMax))
		putF32(baseBuf, cleanNum(w.LightningMax))
		putF32(baseBuf, cleanNum(w.ColdMax))
		putF32(baseBuf, cleanNum(w.FireMax))
		putF32(baseBuf, cleanNum(w.ChaosMax))
		putF32(baseBuf, cleanNum(w.AttackRateBase))
		putF32(baseBuf, cleanNum(w.CritChanceBase))
		putF32(baseBuf, cleanNum(w.ReloadTimeBase))
		putF32(baseBuf, cleanNum(a.Armour))
		putF32(baseBuf, cleanNum(a.Evasion))
		putF32(baseBuf, cleanNum(a.EnergyShield))
		putF32(baseBuf, cleanNum(a.Ward))
		putF32(baseBuf, cleanNum(a.BlockChance))
		putF32(baseBuf, cleanNum(base.spirit))
		putU16(baseBuf, imLen)
		putU16(baseBuf, isLen)
		putU16(baseBuf, cleanNum(r.level))
		putU16(baseBuf, cleanNum(r.str))
		putU16(baseBuf, cleanNum(r.dex))
		putU16(baseBuf, cleanNum(r.int))
		putU8(baseBuf, slotCode)
		putU8(baseBuf, itemKind)
		putU8(baseBuf, cleanNum(base.quality or 20))
		putU8(baseBuf, cleanNum(base.socketLimit or 0))
		putU8(baseBuf, bFlags)
		putZeros(baseBuf, 7)
	end
	local baseCount = #baseKeys

	-- =========================================================================
	-- 6. Uniques (`UNIQ`) — Pre-parsed by PoB2's OWN Item.lua (`main.uniqueDB.list`)!
	-- =========================================================================
	local uniqKeys = {}
	for uk, it in pairs((main.uniqueDB and main.uniqueDB.list) or {}) do
		if type(it) == "table" and it.base then
			uniqKeys[#uniqKeys + 1] = uk
		end
	end
	table.sort(uniqKeys)

	local uniqBuf = newBuf(#uniqKeys * 128 + 64)
	for _, uk in ipairs(uniqKeys) do
		local it = main.uniqueDB.list[uk]
		local ml = it.modList or (it.slotModList and it.slotModList[1]) or {}
		local mStart, mLen, sStart, sLen = appendModList(ml, "Unique:" .. (it.title or uk))
		local bIdx = baseNameToIdx[it.baseName or (it.base and it.base.name) or ""] or 0xFFFFFFFF
		local wmf = computeWeaponModFlags(it.base)
		local slotCode, itemKind, uFlags = resolveBaseSlotAndKind(it.base)
		local wd = (it.weaponData and it.weaponData[1]) or {}
		local ad = it.armourData or {}
		local rq = it.requirements or {}

		putU64(uniqBuf, wmf)
		putU32(uniqBuf, internStr(it.name or uk))
		putU32(uniqBuf, internStr(it.title or it.name or uk))
		putU32(uniqBuf, bIdx)
		putU32(uniqBuf, mStart)
		putU32(uniqBuf, sStart)
		putF32(uniqBuf, cleanNum(wd.PhysicalMin))
		putF32(uniqBuf, cleanNum(wd.LightningMin))
		putF32(uniqBuf, cleanNum(wd.ColdMin))
		putF32(uniqBuf, cleanNum(wd.FireMin))
		putF32(uniqBuf, cleanNum(wd.ChaosMin))
		putF32(uniqBuf, cleanNum(wd.PhysicalMax))
		putF32(uniqBuf, cleanNum(wd.LightningMax))
		putF32(uniqBuf, cleanNum(wd.ColdMax))
		putF32(uniqBuf, cleanNum(wd.FireMax))
		putF32(uniqBuf, cleanNum(wd.ChaosMax))
		putF32(uniqBuf, cleanNum(wd.AttackRate))
		putF32(uniqBuf, cleanNum(wd.CritChance))
		putF32(uniqBuf, cleanNum(wd.ReloadTime))
		putF32(uniqBuf, cleanNum(ad.Armour))
		putF32(uniqBuf, cleanNum(ad.Evasion))
		putF32(uniqBuf, cleanNum(ad.EnergyShield))
		putF32(uniqBuf, cleanNum(ad.Ward))
		putF32(uniqBuf, cleanNum(ad.BlockChance))
		putF32(uniqBuf, cleanNum(it.spiritValue))
		putU16(uniqBuf, mLen)
		putU16(uniqBuf, sLen)
		putU16(uniqBuf, cleanNum(rq.level))
		putU16(uniqBuf, cleanNum(rq.str))
		putU16(uniqBuf, cleanNum(rq.dex))
		putU16(uniqBuf, cleanNum(rq.int))
		putU8(uniqBuf, slotCode)
		putU8(uniqBuf, itemKind)
		putU8(uniqBuf, uFlags)
		putZeros(uniqBuf, 9)
	end
	local uniqCount = #uniqKeys

	-- =========================================================================
	-- 7. Runes & Soul Cores (`RUNE`) — All data.itemMods.Runes via ModParser.lua!
	-- =========================================================================
	local runeEntries = {}
	for rName, slotMap in pairs((data.itemMods and data.itemMods.Runes) or {}) do
		if type(slotMap) == "table" then
			for sCat, sDef in pairs(slotMap) do
				if type(sDef) == "table" then
					runeEntries[#runeEntries + 1] = { name = rName, cat = sCat, def = sDef }
				end
			end
		end
	end
	table.sort(runeEntries, function(a, b)
		if a.name ~= b.name then return a.name < b.name end
		return a.cat < b.cat
	end)

	local runeBuf = newBuf(#runeEntries * 24 + 64)
	for _, re in ipairs(runeEntries) do
		local def = re.def
		local rMods = {}
		for i = 1, #def do
			local line = def[i]
			if type(line) == "string" then
				local midLine = applyRangeMidpoint(line)
				local parsed = modLib.parseMod(midLine)
				if type(parsed) == "table" then
					for _, pm in ipairs(parsed) do rMods[#rMods + 1] = pm end
				end
			end
		end
		local mStart, mLen, sStart, sLen = appendModList(rMods, "Rune:" .. re.name)
		local rFlags = 0
		if def.localMod == true then rFlags = bit.bor(rFlags, 1) end
		if def.type == "SoulCore" then rFlags = bit.bor(rFlags, 2) end
		putU32(runeBuf, internStr(re.name))
		putU32(runeBuf, internStr(re.cat))
		putU32(runeBuf, mStart)
		putU32(runeBuf, sStart)
		putU16(runeBuf, mLen)
		putU16(runeBuf, sLen)
		putU16(runeBuf, rFlags)
		putU16(runeBuf, cleanNum(def.levelReq))
	end
	local runeCount = #runeEntries

	-- =========================================================================
	-- 8. Standard Rare Affix Tier Lines (`AFFX`) — All data.itemMods.Item (+ Jewels)!
	-- =========================================================================
	local affixKeys = {}
	local affixSrcTables = {}
	if data.itemMods and data.itemMods.Item then
		affixSrcTables[#affixSrcTables + 1] = { tbl = data.itemMods.Item, prefix = "" }
	end
	if data.itemMods and data.itemMods.Jewel then
		affixSrcTables[#affixSrcTables + 1] = { tbl = data.itemMods.Jewel, prefix = "Jewel:" }
	end
	if data.itemMods and data.itemMods.Veiled then
		affixSrcTables[#affixSrcTables + 1] = { tbl = data.itemMods.Veiled, prefix = "Veiled:" }
	end
	if data.itemMods and data.itemMods.Corrupted then
		affixSrcTables[#affixSrcTables + 1] = { tbl = data.itemMods.Corrupted, prefix = "Corrupted:" }
	end
	for _, st in ipairs(affixSrcTables) do
		for aid, adef in pairs(st.tbl) do
			if type(adef) == "table" and type(adef[1]) == "string" then
				affixKeys[#affixKeys + 1] = { id = st.prefix .. tostring(aid), def = adef }
			end
		end
	end
	table.sort(affixKeys, function(a, b) return a.id < b.id end)

	local LOCAL_WEAPON_STATS = {
		PhysicalDamage = true, LocalLightningDamage = true, LocalColdDamage = true,
		LocalFireDamage = true, LocalElementalDamage = true,
		PhysicalMin = true, PhysicalMax = true, LightningMin = true, LightningMax = true,
		ColdMin = true, ColdMax = true, FireMin = true, FireMax = true,
		ChaosMin = true, ChaosMax = true, Speed = true, CritChance = true, ReloadSpeed = true,
	}
	local LOCAL_ARMOUR_STATS = {
		Armour = true, Evasion = true, EnergyShield = true, Ward = true,
		ArmourAndEvasion = true, EvasionAndEnergyShield = true, ArmourAndEnergyShield = true,
		Defences = true, BlockChance = true,
	}

	local affxBuf = newBuf(#affixKeys * 48 + 64)
	for _, ae in ipairs(affixKeys) do
		local def = ae.def
		local rawLines = {}
		local parsedAll = {}
		local mid0, mid1, minV, maxV, numCount = 0, 0, 0, 0, 0
		for i = 1, #def do
			local ln = def[i]
			if type(ln) == "string" then
				rawLines[#rawLines + 1] = ln
				local mLine, m0, m1, mn, mx, cnt = applyRangeMidpoint(ln)
				if i == 1 then
					mid0, mid1, minV, maxV, numCount = m0, m1, mn, mx, cnt
				end
				local parsed = modLib.parseMod(mLine)
				if type(parsed) == "table" then
					for _, pm in ipairs(parsed) do parsedAll[#parsedAll + 1] = pm end
				end
			end
		end
		local fullText = table.concat(rawLines, "\n")
		local tmpl = normalizeTemplate(fullText)
		local mStart, mLen, sStart, sLen = appendModList(parsedAll, "Affix:" .. ae.id)

		local aFlags = 0
		if def.type == "Prefix" then aFlags = bit.bor(aFlags, 1) end
		if def.type == "Suffix" then aFlags = bit.bor(aFlags, 2) end
		local isLocW, isLocA = false, false
		for _, pm in ipairs(parsedAll) do
			if type(pm) == "table" and #pm == 0 and (pm.keywordFlags or 0) == 0 then
				if LOCAL_WEAPON_STATS[pm.name] and ((pm.flags or 0) == 0 or (pm.name == "Speed" and pm.flags == ModFlag.Attack)) then
					isLocW = true
				end
				if LOCAL_ARMOUR_STATS[pm.name] and (pm.flags or 0) == 0 then
					isLocA = true
				end
			end
		end
		if isLocW then aFlags = bit.bor(aFlags, 4) end
		if isLocA then aFlags = bit.bor(aFlags, 8) end
		if numCount >= 2 then aFlags = bit.bor(aFlags, 16) end

		putU32(affxBuf, internStr(ae.id))
		putU32(affxBuf, internStr(def.group or ""))
		putU32(affxBuf, internStr(fullText))
		putU32(affxBuf, internStr(tmpl))
		putU32(affxBuf, mStart)
		putU32(affxBuf, sStart)
		putF32(affxBuf, mid0)
		putF32(affxBuf, mid1)
		putF32(affxBuf, minV)
		putF32(affxBuf, maxV)
		putU16(affxBuf, mLen)
		putU16(affxBuf, sLen)
		putU16(affxBuf, aFlags)
		putU16(affxBuf, cleanNum(def.level))
	end
	local affxCount = #affixKeys

	-- =========================================================================
	-- 9. Pack interned string-ID index tables (`STAT`, `COND`, `MULT`, `SFLG`, `SRCS`)
	-- =========================================================================
	local function packStrIdList(list)
		local b = newBuf(#list * 4 + 16)
		for i = 1, #list do
			putU32(b, internStr(list[i]))
		end
		return b, #list
	end

	local statBuf, statCount = packStrIdList(statList)
	local condBuf, condCount = packStrIdList(condList)
	local multBuf, multCount = packStrIdList(multList)
	local sflgBuf, sflgCount = packStrIdList(sflgList)
	local srcsBuf, srcsCount = packStrIdList(srcList)

	local treeVerStr = tostring(tree.treeVersion or latestTreeVersion or "1_0")
	local pobVerStr = tostring(commitHint or (launch and launch.versionNumber) or "preview-1.0")
	local treeVerId = internStr(treeVerStr)
	local pobVerId = internStr(pobVerStr)
	local pobCommitHash = fnv1a64(pobVerStr)

	-- =========================================================================
	-- 10. Assemble Final Aligned Binary File (`POE2PD01`)
	-- =========================================================================
	local sections = {
		{ tag = "STRS", buf = strBlob, count = strBlob.len },
		{ tag = "STAB", buf = strTab,  count = strCount },
		{ tag = "STAT", buf = statBuf, count = statCount },
		{ tag = "COND", buf = condBuf, count = condCount },
		{ tag = "MULT", buf = multBuf, count = multCount },
		{ tag = "SFLG", buf = sflgBuf, count = sflgCount },
		{ tag = "SRCS", buf = srcsBuf, count = srcsCount },
		{ tag = "MODS", buf = modsBuf, count = modsCount },
		{ tag = "TAGS", buf = tagsBuf, count = tagsCount },
		{ tag = "VLST", buf = vlstBuf, count = vlstCount },
		{ tag = "RAMP", buf = rampBuf, count = rampCount },
		{ tag = "SLVL", buf = slvlBuf, count = slvlCount },
		{ tag = "CONS", buf = consBuf, count = 1 },
		{ tag = "CLSS", buf = clssBuf, count = clssCount },
		{ tag = "NODE", buf = nodeBuf, count = nodeCount },
		{ tag = "AOPT", buf = aoptBuf, count = aoptCount },
		{ tag = "GEMS", buf = gemsBuf, count = gemsCount },
		{ tag = "GLVL", buf = glvlBuf, count = glvlCount },
		{ tag = "SKTY", buf = sktyBuf, count = sktyCount },
		{ tag = "BASE", buf = baseBuf, count = baseCount },
		{ tag = "UNIQ", buf = uniqBuf, count = uniqCount },
		{ tag = "RUNE", buf = runeBuf, count = runeCount },
		{ tag = "AFFX", buf = affxBuf, count = affxCount },
		{ tag = "MNTB", buf = mntbBuf, count = 1 },
		{ tag = "MINI", buf = miniBuf, count = miniCount },
		{ tag = "MLVL", buf = mlvlBuf, count = mlvlCount },
		{ tag = "GMNI", buf = gmniBuf, count = gemsCount },
	}

	local headerSize = 96
	local dirSize = #sections * 24
	local curOff = headerSize + dirSize
	if curOff % 8 ~= 0 then curOff = curOff + (8 - (curOff % 8)) end

	for _, sec in ipairs(sections) do
		sec.offset = curOff
		sec.byteLen = sec.buf.len
		curOff = curOff + sec.byteLen
		if curOff % 8 ~= 0 then curOff = curOff + (8 - (curOff % 8)) end
	end

	local out = newBuf(curOff + 64)
	-- Header (96 bytes)
	putBytes(out, "POE2PD01")
	putU32(out, 1) -- version
	putU32(out, 0) -- flags
	putU64(out, treeHash)
	putU64(out, pobCommitHash)
	putU32(out, treeVerId)
	putU32(out, pobVerId)
	putU32(out, #sections)
	putU32(out, 0)
	putZeros(out, 48)
	assert(out.len == 96, "header size mismatch")

	-- Section directory (#sections * 24 bytes)
	for _, sec in ipairs(sections) do
		putBytes(out, sec.tag)
		putU32(out, sec.count)
		putU64(out, sec.offset)
		putU64(out, sec.byteLen)
	end
	align8(out)

	-- Section payloads
	for _, sec in ipairs(sections) do
		assert(out.len == sec.offset, "section offset mismatch: " .. sec.tag)
		if sec.byteLen > 0 then
			bufReserve(out, sec.byteLen)
			ffi.copy(out.buf + out.len, sec.buf.buf, sec.byteLen)
			out.len = out.len + sec.byteLen
		end
		align8(out)
	end

	local fh, err = io.open(outPath, "wb")
	if not fh then
		return dkjson.encode({ ok = false, error = "Cannot open output file: " .. tostring(err) })
	end
	fh:write(ffi.string(out.buf, out.len))
	fh:close()

	local elapsed = os.clock() - t0
	return dkjson.encode({
		ok = true,
		path = outPath,
		bytes = out.len,
		elapsed_s = elapsed,
		tree_version = treeVerStr,
		pob_version = pobVerStr,
		counts = {
			strings = strCount,
			stats = statCount,
			conds = condCount,
			mults = multCount,
			skill_flags = sflgCount,
			sources = srcsCount,
			mods = modsCount,
			tags = tagsCount,
			var_lists = vlstCount,
			ramps = rampCount,
			skill_level_bonuses = slvlCount,
			classes = clssCount,
			nodes = nodeCount,
			attr_options = aoptCount,
			gems = gemsCount,
			gem_levels = glvlCount,
			skill_types = sktyCount,
			bases = baseCount,
			uniques = uniqCount,
			runes = runeCount,
			affixes = affxCount,
			minions = miniCount,
			minion_levels = mlvlCount,
			default_quest_nodes = #defaultQuestNodeIds,
		},
	})
end
