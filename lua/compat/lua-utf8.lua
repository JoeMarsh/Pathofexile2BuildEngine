-- Pure-Lua fallback for the luautf8 C module (PoB2 ships it only as a Windows DLL).
-- Used on Linux/macOS when no native lua-utf8 module is available. Covers the subset
-- of the API Path of Building uses; pattern functions operate on bytes, which is
-- fine for the ASCII digits/separators PoB feeds them headlessly.
local M = {}
M.find, M.gsub, M.match, M.gmatch, M.byte, M.char, M.format, M.rep, M.lower, M.upper =
	string.find, string.gsub, string.match, string.gmatch, string.byte, string.char,
	string.format, string.rep, string.lower, string.upper

local function chars(s)
	local t = {}
	for c in s:gmatch("[%z\1-\127\194-\244][\128-\191]*") do t[#t + 1] = c end
	return t
end

function M.len(s)
	return #chars(s)
end

function M.reverse(s)
	local t = chars(s)
	for i = 1, math.floor(#t / 2) do t[i], t[#t - i + 1] = t[#t - i + 1], t[i] end
	return table.concat(t)
end

function M.sub(s, i, j)
	local t = chars(s)
	local n = #t
	i = i or 1; j = j or -1
	if i < 0 then i = n + i + 1 end
	if j < 0 then j = n + j + 1 end
	if i < 1 then i = 1 end
	if j > n then j = n end
	if i > j then return "" end
	return table.concat(t, "", i, j)
end

function M.next(s, idx, offset)
	-- Returns the byte index of the code point `offset` steps away from `idx`.
	offset = offset or 1
	idx = idx or 0
	local step = offset >= 0 and 1 or -1
	local count = math.abs(offset)
	local pos = idx
	while count > 0 do
		pos = pos + step
		if pos < 1 or pos > #s then return nil end
		local b = s:byte(pos)
		if b < 0x80 or b >= 0xC0 then count = count - 1 end
	end
	return pos
end

return M
