-- rome2-bridge battle script. The bridge sets it as the script of every campaign battle (game_interface:
-- add_custom_battlefield, as Consul Scriptum's /use_in_battle and TWAI do), so that the battle has a script state with
-- the engine's battle object (empire_battle). The battle's own state (battle_scripted.lua -> all_scripted.lua) has no
-- empire_battle and no UIComponent (seen 2026-12-07). Here the bridge loads again and ticks on a battle timer.
-- Replaces any script a campaign battle would have had (off switch: rome2_bridge_no_battle.txt in the game folder).

local function log(line)
	local f = io.open("rome2_bridge_log.txt", "a")
	if f then f:write(os.date("%H:%M:%S ") .. "[battle script] " .. tostring(line) .. "\n"); f:close() end
end

local ok, err = pcall(function()
	require("lua_scripts.Battle_Script_Header")
	bm = battle_manager:new(empire_battle:new())
end)
if not ok then log("battle library: " .. tostring(err)) end

ROME2_BRIDGE = ROME2_BRIDGE or {}
ROME2_BRIDGE.loader = ROME2_BRIDGE.loader or "battle script"
if ROME2_BRIDGE.battle_setup then
	pcall(ROME2_BRIDGE.battle_setup, "battle script")
else
	local loaded = false
	for _, name in ipairs({ "data.lua_scripts.rome2_bridge", "lua_scripts.rome2_bridge" }) do
		local okr, e = pcall(require, name)
		if okr then loaded = true; break end
		log("require " .. name .. ": " .. tostring(e))
	end
	log(loaded and "bridge loaded" or "bridge NOT loaded")
end
