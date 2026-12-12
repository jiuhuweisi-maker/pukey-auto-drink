-- AutoDrinkBridge for PUKEY GODDESS SHOT TRICK (UE4SS 4.0.0)
-- 直接绑定 mgs.Player / mgs.Bartender / mgs.GlassPlacementHandler / mgs.Board 与 PersistentLevel.BP_Glass_C

local MOD_NAME = "AutoDrinkBridge"

local function log_msg(msg)
    print(string.format("[%s] %s\n", MOD_NAME, tostring(msg)))
end

local function get_saved_dir()
    local local_app = os.getenv("LOCALAPPDATA") or ""
    if local_app == "" then
        return "."
    end
    local dir = local_app .. "\\PUKEY_GODDESS_SHOT_TRICK\\Saved"
    os.execute(string.format('if not exist "%s" mkdir "%s"', dir, dir))
    return dir
end

local SAVED_DIR = get_saved_dir()
local STATE_PATH = SAVED_DIR .. "\\trainer_state.json"
local STATE_TMP = SAVED_DIR .. "\\trainer_state.json.tmp"
local CMD_PATH = SAVED_DIR .. "\\trainer_cmd.json"
local EXACT_FIELDS_PATH = SAVED_DIR .. "\\ue4ss_exact_fields.txt"
local SAMPLE_GLASS_PATH = SAVED_DIR .. "\\ue4ss_sample_glass.txt"
local SKILL_FIELDS_PATH = SAVED_DIR .. "\\ue4ss_skill_fields.txt"
local state_flags = {
    god_mode = false,
    speed_scale = 1.0,
    last_cmd_seq = -1,
    init_reset_done = false,
    logged_first_read = false,
    exact_fields_written = false,
    sample_glass_written = false,
    skill_fields_written = false,
}

local cached = {
    mgs = nil,
    pps = nil,
    gph = nil,
    board = nil,
    glasses = {},     -- 缓存 BP_Glass_C 对象，避免每次 tick 全图 FindAllOf
    glass_ts = 0,
    scan_ts = 0,
}
local SCAN_INTERVAL = 2.0   -- 子系统/杯子全图扫描最短间隔（秒）
local POLL_INTERVAL = 280   -- 主轮询 280ms（原 120ms 太激进，UE4SS 反射把游戏拖卡）

local function parse_simple_cmd(raw)
    if not raw or raw == "" then return nil, nil, nil, nil end
    local action = raw:match('"action"%s*:%s*"([^"]+)"')
    local seq = tonumber(raw:match('"seq"%s*:%s*(%d+)'))
    local ts = tonumber(raw:match('"ts"%s*:%s*([%d%.]+)'))
    local val_str = raw:match('"value"%s*:%s*([^,%}%s]+)')
    local val = val_str
    if val_str == "true" then val = true
    elseif val_str == "false" then val = false
    elseif tonumber(val_str) ~= nil then val = tonumber(val_str)
    elseif type(val_str) == "string" then val = val_str:gsub('"', '')
    end
    return action, val, seq, ts
end

local function parse_cmd_list(raw)
    local items = {}
    if not raw or raw == "" then return items end
    local recent_body = raw:match('"recent"%s*:%s*%[(.*)%]')
    if recent_body then
        for obj_str in recent_body:gmatch("%b{}") do
            local act, val, seq, ts = parse_simple_cmd(obj_str)
            if act and seq ~= nil then
                table.insert(items, {action = act, value = val, seq = seq, ts = ts})
            end
        end
    end
    if #items == 0 then
        local act, val, seq, ts = parse_simple_cmd(raw)
        if act then
            table.insert(items, {action = act, value = val, seq = seq, ts = ts})
        end
    else
        table.sort(items, function(a, b) return (a.seq or 0) < (b.seq or 0) end)
    end
    return items
end

do
    local cf = io.open(CMD_PATH, "r")
    if cf then
        local content = cf:read("*all")
        cf:close()
        local _, _, seq = parse_simple_cmd(content)
        if seq ~= nil then
            state_flags.last_cmd_seq = seq
            log_msg("Init baseline last_cmd_seq = " .. tostring(seq))
        end
    end
end

local function safe_is_valid(obj)
    if obj == nil then return false end
    local ok, res = pcall(function() return obj:IsValid() end)
    return ok and res == true
end

local function safe_call(obj, method_name, ...)
    if not safe_is_valid(obj) then return false, nil end
    local args = {...}
    local ok, res = pcall(function()
        local fn = obj[method_name]
        if fn == nil then
            error("missing method " .. tostring(method_name))
        end
        return fn(obj, table.unpack(args))
    end)
    return ok, res
end

local function safe_get(obj, prop)
    if not safe_is_valid(obj) then return nil end
    local ok, val = pcall(function() return obj[prop] end)
    if ok and val ~= nil then
        return val
    end
    return nil
end

local function safe_set(obj, prop, val)
    if not safe_is_valid(obj) then return false end
    local ok = pcall(function() obj[prop] = val end)
    return ok
end

local function get_full_name(obj)
    if not safe_is_valid(obj) then return "" end
    local fn = ""
    pcall(function() fn = obj:GetFullName() end)
    return fn
end

local function refresh_subsystems()
    if safe_is_valid(cached.mgs) and safe_is_valid(cached.pps) then return end
    local now = os.time()
    if now - cached.scan_ts < SCAN_INTERVAL then return end
    cached.scan_ts = now
    pcall(function()
        if not safe_is_valid(cached.mgs) then
            local list = FindAllOf("Subsystem")
            if list then
                for _, obj in ipairs(list) do
                    if safe_is_valid(obj) then
                        local fn = get_full_name(obj)
                        if not fn:find("Default__") and fn:find("BCS_MainGameSubsystem") then
                            cached.mgs = obj
                        end
                    end
                end
            end
        end
        if not safe_is_valid(cached.pps) then
            local list = FindAllOf("GameInstanceSubsystem")
            if list then
                for _, obj in ipairs(list) do
                    if safe_is_valid(obj) then
                        local fn = get_full_name(obj)
                        if not fn:find("Default__") and fn:find("BCS_PlayerProgressSubsystem") then
                            cached.pps = obj
                        end
                    end
                end
            end
        end
    end)
end

-- 缓存子对象：对象失效或父属性换了才重新取，避免每 tick 反射查找
local function get_cached_subobj(obj, prop, key)
    if not safe_is_valid(obj) then return nil end
    local cur = safe_get(obj, prop)
    if not safe_is_valid(cur) then return nil end
    if safe_is_valid(cached[key]) then
        if get_full_name(cur) ~= get_full_name(cached[key]) then cached[key] = cur end
    else
        cached[key] = cur
    end
    return cached[key]
end

local function dump_object_hierarchy(lines, label, obj)
    if not safe_is_valid(obj) then
        table.insert(lines, label .. ": <invalid>")
        return
    end
    table.insert(lines, "=== " .. label .. ": " .. get_full_name(obj) .. " ===")
    pcall(function()
        local cls = obj:GetClass()
        for depth = 1, 3 do
            if not safe_is_valid(cls) then break end
            local cname = get_full_name(cls)
            if cname:find("/Script/Engine") or cname:find("/Script/CoreUObject") then break end
            table.insert(lines, "  [Class L" .. tostring(depth) .. "] " .. cname)
            cls:ForEachProperty(function(prop)
                local pn = prop:GetFName():ToString()
                local pv = safe_get(obj, pn)
                table.insert(lines, string.format("    .%s = %s", pn, tostring(pv)))
            end)
            cls = cls:GetSuperStruct()
        end
    end)
end

local function read_num_props(obj, props)
    if not safe_is_valid(obj) then return nil end
    for _, p in ipairs(props) do
        local v = safe_get(obj, p)
        if type(v) == "number" then
            return math.floor(v)
        end
    end
    return nil
end

local function read_glass_degree(glass)
    if not safe_is_valid(glass) then return nil end
    for _, m in ipairs({"GetBlessedAlcohol", "GetAlcohol"}) do
        local ok, v = safe_call(glass, m)
        if ok and type(v) == "number" then
            return math.floor(v)
        end
    end
    local direct = read_num_props(glass, {"BlessedAlcohol", "CurrentAlcohol", "Alcohol", "DefaultAlcohol", "Degree", "AlcoholPower"})
    if direct ~= nil then return direct end

    for _, sub_p in ipairs({"DrinkData", "Drink", "DrinkDataAsset", "DataAsset", "DrinkAsset", "CurrentDrink"}) do
        local sub_obj = safe_get(glass, sub_p)
        if safe_is_valid(sub_obj) then
            for _, m in ipairs({"GetBlessedAlcohol", "GetAlcohol"}) do
                local ok, v = safe_call(sub_obj, m)
                if ok and type(v) == "number" then
                    return math.floor(v)
                end
            end
            local sv = read_num_props(sub_obj, {"DefaultAlcohol", "Alcohol", "BlessedAlcohol", "CurrentAlcohol", "AlcoholPower"})
            if sv ~= nil then return sv end
        end
    end
    return nil
end

local function read_drinker(drinker)
    if not safe_is_valid(drinker) then return nil, nil end
    local cur, cap = nil, nil

    local ok_c, vc = safe_call(drinker, "GetAlcohol")
    if ok_c and type(vc) == "number" then cur = math.floor(vc) end
    local ok_m, vm = safe_call(drinker, "GetAlcoholMax")
    if ok_m and type(vm) == "number" then cap = math.floor(vm) end

    if cur == nil then
        cur = read_num_props(drinker, {"AlcoholCurrent", "CurrentAlcohol", "Alcohol"})
    end
    if cap == nil then
        cap = read_num_props(drinker, {"AlcoholMax", "CurrentAlcoholMax", "MaxAlcohol"})
        if cap ~= nil and cap <= 0 then cap = nil end
    end

    -- 探测子对象/组件（DrinkerStatus / AttributeSet / AlcoholComponent 等）
    if cur == nil or cap == nil then
        for _, sub_p in ipairs({"DrinkerStatus", "Status", "DrinkerComponent", "AlcoholComponent", "AttributeSet", "AbilitySystemComponent"}) do
            local sub = safe_get(drinker, sub_p)
            if safe_is_valid(sub) then
                if cur == nil then
                    cur = read_num_props(sub, {"AlcoholCurrent", "CurrentAlcohol", "Alcohol", "CurrentValue"})
                end
                if cap == nil then
                    local cm = read_num_props(sub, {"AlcoholMax", "CurrentAlcoholMax", "MaxAlcohol", "MaxValue"})
                    if cm ~= nil and cm > 0 then cap = cm end
                end
            end
        end
    end
    return cur, cap
end

local function set_drinker_alcohol(drinker, target_val)
    if not safe_is_valid(drinker) then return false end
    target_val = math.floor(target_val)
    local cur = read_drinker(drinker)
    local targets = {drinker}
    local st = safe_get(drinker, "DrinkerStatus")
    if safe_is_valid(st) then
        table.insert(targets, st)
    end

    for _, tgt in ipairs(targets) do
        if safe_call(tgt, "SetCurrentAlcohol", target_val) then
            local after = read_drinker(drinker)
            if after == target_val then return true end
        end
        if cur ~= nil and safe_call(tgt, "AddCurrentAlcohol", target_val - cur) then
            local after = read_drinker(drinker)
            if after == target_val then return true end
        end
        if safe_set(tgt, "AlcoholCurrent", target_val) then
            local after = read_drinker(drinker)
            if after == target_val then return true end
        end
        if safe_set(tgt, "CurrentAlcohol", target_val) then
            local after = read_drinker(drinker)
            if after == target_val then return true end
        end
    end
    return false
end

local function extract_tarray_objects(arr)
    local out = {}
    if arr == nil then return out end
    pcall(function()
        if type(arr.ForEach) == "function" or arr.ForEach ~= nil then
            arr:ForEach(function(_idx, elem)
                local obj = nil
                pcall(function() obj = elem:get() end)
                if not safe_is_valid(obj) then obj = elem end
                if safe_is_valid(obj) then
                    table.insert(out, obj)
                end
            end)
        end
    end)
    if #out == 0 then
        pcall(function()
            for i = 1, 3 do
                local obj = arr[i]
                if safe_is_valid(obj) then
                    table.insert(out, obj)
                end
            end
        end)
    end
    return out
end

local function write_sample_glass_once(glass)
    if state_flags.sample_glass_written or not safe_is_valid(glass) then return end
    state_flags.sample_glass_written = true
    local lines = {}
    dump_object_hierarchy(lines, "SampleGlass", glass)
    local f = io.open(SAMPLE_GLASS_PATH, "w")
    if f then
        f:write(table.concat(lines, "\n"))
        f:close()
        log_msg("Wrote sample glass fields -> " .. SAMPLE_GLASS_PATH)
    end
end

-- 只接受未销毁、未隐藏的酒杯；已销毁对象 IsValid() 会失败
local function is_live_glass(obj)
    if not safe_is_valid(obj) then return false end
    local ok_hidden, hidden = safe_call(obj, "K2_GetActorHiddenInGame")
    if ok_hidden and hidden == true then return false end
    local ok_is, is_hidden = safe_call(obj, "IsHidden")
    if ok_is and is_hidden == true then return false end
    if safe_get(obj, "bHidden") == true then return false end
    if safe_get(obj, "bIsVisible") == false then return false end
    return true
end

local function glass_world_x(obj)
    local x = nil
    pcall(function()
        local loc = obj:K2_GetActorLocation()
        if loc then x = tonumber(loc.X) end
    end)
    if x == nil then
        local ok, loc = safe_call(obj, "GetActorLocation")
        if ok and loc then x = tonumber(loc.X) end
    end
    return x or 0
end

local function collect_glass_candidates(mgs, gph, board)
    local list, seen = {}, {}
    local function eat(obj)
        if not is_live_glass(obj) then return end
        local key = get_full_name(obj)
        if key == "" then key = tostring(obj) end
        if seen[key] then return end
        seen[key] = true
        table.insert(list, {obj = obj, x = glass_world_x(obj)})
    end
    if safe_is_valid(gph) then
        for _, m in ipairs({"GetGlassLeft", "GetGlassCenter", "GetGlassRight"}) do
            local ok, g = safe_call(gph, m)
            if ok then eat(g) end
        end
        for _, ap in ipairs({"GlassesOnBoard", "Glasses"}) do
            for _, g in ipairs(extract_tarray_objects(safe_get(gph, ap))) do eat(g) end
        end
    end
    if safe_is_valid(board) then
        for _, ap in ipairs({"GlassesOnBoard", "Glasses"}) do
            for _, g in ipairs(extract_tarray_objects(safe_get(board, ap))) do eat(g) end
        end
    end
    -- 兜底全图扫描：2 秒一次，且只缓存有效对象；每次使用前仍查 IsValid
    local now = os.time()
    if now - cached.glass_ts >= 2 or #cached.glasses == 0 then
        cached.glass_ts = now
        local fresh = {}
        pcall(function()
            local all = FindAllOf("BP_Glass_C")
            if all then
                for _, g in ipairs(all) do
                    if is_live_glass(g) then
                        local fn = get_full_name(g)
                        if fn:find("PersistentLevel") and not fn:find("LS_GlassShuffle") and not fn:find("Default__") then
                            table.insert(fresh, g)
                        end
                    end
                end
            end
        end)
        cached.glasses = fresh
    end
    for _, g in ipairs(cached.glasses) do eat(g) end
    -- 严格按世界 X 从左到右排序；X 相同时用名字稳定次序，绝不按 Y 判断方向
    table.sort(list, function(a, b)
        if a.x == b.x then return get_full_name(a.obj) < get_full_name(b.obj) end
        return a.x < b.x
    end)
    return list
end

local function read_three_glasses(mgs)
    local cups = {nil, nil, nil}
    if not safe_is_valid(mgs) then return cups, {} end
    local gph = get_cached_subobj(mgs, "GlassPlacementHandler", "gph")
    local board = get_cached_subobj(mgs, "Board", "board")
    local list = collect_glass_candidates(mgs, gph, board)
    local objs = {}
    for i = 1, math.min(3, #list) do
        objs[i] = list[i].obj
        cups[i] = read_glass_degree(objs[i])
    end
    -- 任何一杯读不到都返回 nil 位，Python 端会等待重读；绝不把部分读数提前当成完整结果
    if cups[1] == nil and cups[2] == nil and cups[3] == nil and safe_is_valid(objs[1]) then
        write_sample_glass_once(objs[1])
    end
    return cups, objs
end

local function read_three_drinks(mgs)
    local drinks = {nil, nil, nil}
    if not safe_is_valid(mgs) then return drinks end

    local candidates = {}
    local played = extract_tarray_objects(safe_get(mgs, "PlayerDrinksPlayedThisRound"))
    for _, obj in ipairs(played) do table.insert(candidates, obj) end

    if #candidates == 0 then
        local dph = safe_get(mgs, "DrinkPlacementHandler")
        if safe_is_valid(dph) then
            for _, ap in ipairs({"DrinksOnBoard", "Drinks", "SpawnedDrinks"}) do
                local arr = extract_tarray_objects(safe_get(dph, ap))
                for _, obj in ipairs(arr) do table.insert(candidates, obj) end
                if #candidates > 0 then break end
            end
        end
    end

    if #candidates == 0 then
        local hand = extract_tarray_objects(safe_get(mgs, "PlayerDrinkHand"))
        for _, obj in ipairs(hand) do table.insert(candidates, obj) end
    end

    for i = 1, math.min(3, #candidates) do
        drinks[i] = read_glass_degree(candidates[i])
    end
    return drinks
end

local function write_skill_fields_once(mgs)
    if state_flags.skill_fields_written or not safe_is_valid(mgs) then return end
    local pd = safe_get(mgs, "Player")
    local dskill = safe_is_valid(pd) and safe_get(pd, "DrinkerSkill") or nil
    local siph = safe_get(mgs, "SkillItemPlacementHandler")
    local dph = safe_get(mgs, "DrinkPlacementHandler")
    if not safe_is_valid(dskill) and not safe_is_valid(siph) and not safe_is_valid(dph) then return end

    state_flags.skill_fields_written = true
    local lines = {}
    pcall(function()
        dump_object_hierarchy(lines, "Player.DrinkerSkill", dskill)
        dump_object_hierarchy(lines, "SkillItemPlacementHandler", siph)
        dump_object_hierarchy(lines, "DrinkPlacementHandler", dph)
    end)
    local f = io.open(SKILL_FIELDS_PATH, "w")
    if f then
        f:write(table.concat(lines, "\n"))
        f:close()
        log_msg("Wrote skill/drink fields -> " .. SKILL_FIELDS_PATH)
    end
end

-- TArray 长度（只调 GetArrayNum / #，不碰元素属性）
local function arr_num(arr)
    local n = -1
    if arr == nil then
        return n
    end
    pcall(function() n = arr:GetArrayNum() end)
    if n < 0 then
        pcall(function() n = #arr end)
    end
    return n
end

local function write_exact_fields_once(mgs, sample_glass)
    if state_flags.exact_fields_written then return end
    if not safe_is_valid(mgs) then return end
    local pd = safe_get(mgs, "Player")
    local fd = safe_get(mgs, "Bartender")
    local gph = safe_get(mgs, "GlassPlacementHandler")
    local board = safe_get(mgs, "Board")
    if not safe_is_valid(pd) and not safe_is_valid(gph) then return end

    state_flags.exact_fields_written = true
    local lines = {}
    dump_object_hierarchy(lines, "Player (mgs.Player)", pd)
    dump_object_hierarchy(lines, "Bartender (mgs.Bartender)", fd)
    dump_object_hierarchy(lines, "GlassPlacementHandler (mgs.GlassPlacementHandler)", gph)
    dump_object_hierarchy(lines, "Board (mgs.Board)", board)
    if safe_is_valid(sample_glass) then
        dump_object_hierarchy(lines, "SampleGlass", sample_glass)
    end
    local f = io.open(EXACT_FIELDS_PATH, "w")
    if f then
        f:write(table.concat(lines, "\n"))
        f:close()
        log_msg("Wrote exact fields -> " .. EXACT_FIELDS_PATH)
    end
end

local function apply_time_dilation(scale)
    scale = tonumber(scale) or 1.0
    if scale < 0.1 then scale = 0.1 end
    if scale > 10.0 then scale = 10.0 end
    state_flags.speed_scale = scale

    pcall(function()
        local world = nil
        local pc = FindFirstOf("PlayerController")
        if safe_is_valid(pc) then
            world = pc:GetWorld()
        end
        local gs = StaticFindObject("/Script/Engine.Default__GameplayStatics")
        if safe_is_valid(gs) and safe_is_valid(world) then
            pcall(function() gs:SetGlobalTimeDilation(world, scale) end)
        end
        local ws_list = FindAllOf("WorldSettings")
        if ws_list then
            for _, ws in ipairs(ws_list) do
                if safe_is_valid(ws) then
                    safe_set(ws, "TimeDilation", scale)
                end
            end
        end
    end)
end

local function json_escape(str)
    local out = tostring(str or "")
    out = out:gsub("\\", "\\\\")
    out = out:gsub('"', '\\"')
    out = out:gsub("[\r\n\t]", " ")
    return out
end

-- 手牌：优先 pps.CurrentSkillItems（BCS_PlayerProgressSubsystem 的玩家数据数组，
-- 实机 hand_src=pps，与手牌 UI 是否展开无关），退回 widget.ActivatableSkillDatas（屏幕上的牌）。
-- 该读取放在 read_game_snapshot 的无条件段：对决/弃牌/调配/过场全阶段都实时输出 hand[]；
-- 桥瞬间读到空数组时 Python 侧 SessionState.known_hand 会沿用记忆，不会被这里清空。
local function read_hand_items(mgs)
    local arr, src = nil, "none"
    if safe_is_valid(cached.pps) then
        arr = safe_get(cached.pps, "CurrentSkillItems")
        if arr ~= nil then
            src = "pps"
        end
    end
    if arr == nil then
        local w = safe_get(safe_get(mgs, "MainGameDirector"), "HandCardsWidget")
        if safe_is_valid(w) then
            arr = safe_get(w, "ActivatableSkillDatas")
            if arr ~= nil then
                src = "w"
            end
        end
    end
    local out = {}
    for _, o in ipairs(extract_tarray_objects(arr)) do
        if safe_is_valid(o) then
            local name = ""
            pcall(function()
                local t = o.ItemName
                if t ~= nil then
                    name = t:ToString()
                end
            end)
            local id, req, can, fd, sealed = 0, 0, false, false, false
            pcall(function() id = math.floor(tonumber(o.SkillItemID) or 0) end)
            pcall(function() req = math.floor(tonumber(o.RequiredAlcohol) or 0) end)
            pcall(function() can = (o.bCanSelect == true) end)
            pcall(function() fd = (o.bIsFaceDown == true) end)
            pcall(function() sealed = (o.bIsSealed == true) end)
            table.insert(out, {name = name, id = id, req = req, can = can, fd = fd, sealed = sealed})
        end
    end
    return out, src, arr_num(arr)
end

local function read_sw_active(mgs)
    local w = safe_get(safe_get(mgs, "MainGameDirector"), "HandCardsWidget")
    if not safe_is_valid(w) then return -1 end
    local tree = safe_get(w, "WidgetTree")
    if not safe_is_valid(tree) then return -1 end
    local root = safe_get(tree, "RootWidget")
    if not safe_is_valid(root) then return -1 end
    local sw = nil
    pcall(function() sw = root:GetChildAt(1) end)
    if not safe_is_valid(sw) then return -1 end
    local ai = -1
    pcall(function() ai = sw:GetActiveWidgetIndex() end)
    return ai or -1
end

local function hand_json(hand)
    local parts = {}
    for _, h in ipairs(hand) do
        table.insert(parts, string.format(
            '{"id":%d,"name":"%s","req":%d,"can":%s,"fd":%s,"sealed":%s}',
            h.id, json_escape(h.name), h.req,
            h.can and "true" or "false", h.fd and "true" or "false", h.sealed and "true" or "false"
        ))
    end
    return "[" .. table.concat(parts, ",") .. "]"
end

-- 通用：把 FText/FName/string 安全转成文本（ItemName 等已验证安全）
local function safe_text(v)
    if v == nil then return nil end
    local ok, s = pcall(function()
        if type(v) == "string" then return v end
        if v.ToString then return v:ToString() end
        return tostring(v)
    end)
    if ok and type(s) == "string" and s ~= "" and s ~= "nil" then return s end
    return nil
end

-- 梵诡规则状态：白名单读取 CurrentFamSkill / CurrentFamSkills 的 DataAsset 名与 ID
-- （BCS_FamSkillItemDataAsset 与手牌卡同族，ItemName:ToString() 是已验证安全读法）。
-- 绝不遍历 UMG / 全属性（曾闪退）。规则名交给 Python 侧按攻略关键字表判定。
local function read_rule_state(mgs)
    local names, ids, seen = {}, {}, {}
    local function eat(obj)
        if not safe_is_valid(obj) then return end
        local nm, id = nil, nil
        pcall(function()
            for _, key in ipairs({"ItemName", "SkillName", "RuleName", "DisplayName", "Name"}) do
                nm = safe_text(obj[key])
                if nm ~= nil then break end
            end
        end)
        pcall(function()
            for _, key in ipairs({"SkillItemID", "SkillID", "ItemID", "ID"}) do
                local v = obj[key]
                if type(v) == "number" then id = math.floor(v); break end
            end
        end)
        if nm ~= nil or id ~= nil then
            local key = tostring(id or 0) .. "|" .. tostring(nm or "")
            if not seen[key] then
                seen[key] = true
                table.insert(names, nm or "")
                table.insert(ids, id or 0)
            end
        end
    end
    eat(safe_get(mgs, "CurrentFamSkill"))
    for _, o in ipairs(extract_tarray_objects(safe_get(mgs, "CurrentFamSkills"))) do eat(o) end
    local gauge = read_num_props(mgs, {"FamRuleGauge"})
    return names, ids, gauge
end

local function json_str_array(tbl)
    local parts = {}
    for _, s in ipairs(tbl or {}) do
        table.insert(parts, '"' .. json_escape(tostring(s)) .. '"')
    end
    return "[" .. table.concat(parts, ",") .. "]"
end

local function json_num_array(tbl)
    local parts = {}
    for _, v in ipairs(tbl or {}) do
        table.insert(parts, tostring(math.floor(tonumber(v) or 0)))
    end
    return "[" .. table.concat(parts, ",") .. "]"
end

local function read_game_snapshot()
    refresh_subsystems()

    local p_cur, p_max = nil, nil
    local f_cur, f_max = nil, nil
    local coins = nil
    local cups = {nil, nil, nil}
    local drinks = {nil, nil, nil}
    local phase = nil
    local turn = nil
    local reverse_select = false
    local event_scene = false

    if safe_is_valid(cached.mgs) then
        local pd = safe_get(cached.mgs, "Player")
        local fd = safe_get(cached.mgs, "Bartender")

        if safe_is_valid(pd) then
            p_cur, p_max = read_drinker(pd)
            if state_flags.god_mode and p_cur ~= nil then
                local cap = p_max or 30
                local safe_limit = math.max(0, cap - 2)
                if p_cur > safe_limit then
                    if set_drinker_alcohol(pd, safe_limit) then
                        p_cur = safe_limit
                    end
                end
            end
        end
        if safe_is_valid(fd) then
            f_cur, f_max = read_drinker(fd)
        end

        local glass_objs = {}
        cups, glass_objs = read_three_glasses(cached.mgs)
        drinks = read_three_drinks(cached.mgs)
        phase = read_num_props(cached.mgs, {"CurrentPhase"})
        turn = read_num_props(cached.mgs, {"CurrentTurn"})
        reverse_select = (safe_get(cached.mgs, "bIsReverseGlassSelect") == true)
        event_scene = (safe_get(cached.mgs, "bIsEventScene") == true)
        write_exact_fields_once(cached.mgs, glass_objs and glass_objs[1] or nil)
        write_skill_fields_once(cached.mgs)
        -- 手牌深度探测已禁用：遍历 HandCardsWidget(UMG) 属性会导致游戏崩溃
    end

    if safe_is_valid(cached.pps) then
        local ok_coin, cval = safe_call(cached.pps, "GetCoin")
        if ok_coin and type(cval) == "number" then
            coins = math.floor(cval)
        end
    end

    if (cups[1] ~= nil or p_cur ~= nil or f_cur ~= nil) and not state_flags.logged_first_read then
        state_flags.logged_first_read = true
        log_msg(string.format("Live read -> cups=[%s,%s,%s] YOU=%s/%s FEMME=%s/%s coins=%s",
            tostring(cups[1]), tostring(cups[2]), tostring(cups[3]),
            tostring(p_cur), tostring(p_max), tostring(f_cur), tostring(f_max), tostring(coins)))
    end

    local hand, hand_src, hand_num = {}, "none", -1
    local sw_active = -1
    local rule_names, rule_ids, fam_rule_gauge = {}, {}, nil
    if safe_is_valid(cached.mgs) then
        hand, hand_src, hand_num = read_hand_items(cached.mgs)
        sw_active = read_sw_active(cached.mgs)
        rule_names, rule_ids, fam_rule_gauge = read_rule_state(cached.mgs)
    end

    return {
        hand = hand,
        hand_src = hand_src,
        hand_num = hand_num,
        sw_active = sw_active,
        rule_names = rule_names,
        rule_ids = rule_ids,
        fam_rule_gauge = fam_rule_gauge,
        p_cur = p_cur,
        p_max = p_max,
        f_cur = f_cur,
        f_max = f_max,
        coins = coins,
        cups = cups,
        drinks = drinks,
        phase = phase,
        turn = turn,
        reverse_select = reverse_select,
        event_scene = event_scene,
    }
end

local function json_num_or_null(v)
    if v == nil then return "null" end
    return tostring(math.floor(v))
end

local function write_state_json(snap)
    local json_str = string.format(
        '{\n  "timestamp": %.3f,\n  "bridge": "ue4ss",\n  "cups": [%s, %s, %s],\n  "drinks": [%s, %s, %s],\n  "player_cur": %s,\n  "player_max": %s,\n  "femme_cur": %s,\n  "femme_max": %s,\n  "coins": %s,\n  "phase": %s,\n  "turn": %s,\n  "reverse_select": %s,\n  "event_scene": %s,\n  "hand": %s,\n  "hand_src": "%s",\n  "hand_num": %s,\n  "sw_active": %s,\n  "rule_names": %s,\n  "rule_ids": %s,\n  "fam_rule_gauge": %s,\n  "god_mode": %s,\n  "speed_scale": %.2f\n}\n',
        os.time() + (os.clock() % 1.0),
        json_num_or_null(snap.cups[1]),
        json_num_or_null(snap.cups[2]),
        json_num_or_null(snap.cups[3]),
        json_num_or_null(snap.drinks[1]),
        json_num_or_null(snap.drinks[2]),
        json_num_or_null(snap.drinks[3]),
        json_num_or_null(snap.p_cur),
        json_num_or_null(snap.p_max),
        json_num_or_null(snap.f_cur),
        json_num_or_null(snap.f_max),
        json_num_or_null(snap.coins),
        json_num_or_null(snap.phase),
        json_num_or_null(snap.turn),
        snap.reverse_select and "true" or "false",
        snap.event_scene and "true" or "false",
        hand_json(snap.hand or {}),
        tostring(snap.hand_src or "none"),
        json_num_or_null(snap.hand_num),
        json_num_or_null(snap.sw_active),
        json_str_array(snap.rule_names),
        json_num_array(snap.rule_ids),
        json_num_or_null(snap.fam_rule_gauge),
        state_flags.god_mode and "true" or "false",
        state_flags.speed_scale
    )
    local f = io.open(STATE_TMP, "w")
    if f then
        f:write(json_str)
        f:close()
        -- Windows 下目标存在时 rename 会失败：先尝试直接 rename，失败再删后改名，仍失败则直写兜底
        local ok = os.rename(STATE_TMP, STATE_PATH)
        if not ok then
            os.remove(STATE_PATH)
            ok = os.rename(STATE_TMP, STATE_PATH)
        end
        if not ok then
            local f2 = io.open(STATE_PATH, "w")
            if f2 then
                f2:write(json_str)
                f2:close()
            end
        end
    end
end

local function handle_command(action, val)
    if action == "god_mode" then
        state_flags.god_mode = (val == true or val == 1 or val == "true")
        log_msg("god_mode = " .. tostring(state_flags.god_mode))
    elseif action == "set_speed" then
        apply_time_dilation(tonumber(val) or 1.0)
        log_msg("speed_scale = " .. tostring(state_flags.speed_scale))
    elseif action == "instant_win" then
        refresh_subsystems()
        local fd = safe_is_valid(cached.mgs) and safe_get(cached.mgs, "Bartender") or nil
        if safe_is_valid(fd) then
            local _, f_max = read_drinker(fd)
            local target_val = (f_max or 168) + 15
            local ok_set = set_drinker_alcohol(fd, target_val)
            log_msg("instant_win -> femme target=" .. tostring(target_val) .. " ok=" .. tostring(ok_set))
        else
            log_msg("instant_win failed: mgs.Bartender invalid")
        end
    elseif action == "add_coins" then
        refresh_subsystems()
        local delta = math.floor(tonumber(val) or 500)
        if safe_is_valid(cached.pps) then
            local ok_add = safe_call(cached.pps, "AddCoin", delta)
            if not ok_add then
                local ok_c, cur = safe_call(cached.pps, "GetCoin")
                if ok_c and type(cur) == "number" then
                    safe_call(cached.pps, "SetCoin", math.floor(cur) + delta)
                end
            end
            log_msg("add_coins +" .. tostring(delta))
        end
    end
end

local udp_sock = nil
local ok_sock, socket_mod = pcall(require, "socket")
if ok_sock and socket_mod then
    pcall(function()
        udp_sock = socket_mod.udp()
        udp_sock:setsockname("127.0.0.1", 29471)
        udp_sock:settimeout(0)
        log_msg("UDP listener active on 127.0.0.1:29471")
    end)
else
    log_msg("luasocket unavailable; using trainer_cmd.json channel")
end

LoopAsync(POLL_INTERVAL, function()
    local pending_cmds = {}

    if udp_sock then
        for _ = 1, 8 do
            local ok_recv, data = pcall(function() return udp_sock:receive() end)
            if ok_recv and data then
                local act, val = parse_simple_cmd(data)
                if act then
                    table.insert(pending_cmds, {action = act, value = val})
                end
            else
                break
            end
        end
    end

    local cf = io.open(CMD_PATH, "r")
    if cf then
        local content = cf:read("*all")
        cf:close()
        local cmds = parse_cmd_list(content)
        for _, item in ipairs(cmds) do
            local fresh = (item.ts == nil) or (math.abs(os.time() - item.ts) <= 10)
            if item.seq ~= nil and item.seq > state_flags.last_cmd_seq then
                state_flags.last_cmd_seq = item.seq
                if fresh then
                    table.insert(pending_cmds, {action = item.action, value = item.value})
                end
            end
        end
    end

    ExecuteInGameThread(function()
        -- 全量 pcall：任何一次悬空对象访问都不能冒泡成 UE4 崩溃
        local ok, err = pcall(function()
            if not state_flags.init_reset_done then
                state_flags.init_reset_done = true
                apply_time_dilation(1.0)
            end
            for _, c in ipairs(pending_cmds) do
                handle_command(c.action, c.value)
            end
            local snap = read_game_snapshot()
            write_state_json(snap)
        end)
        if not ok then
            log_msg("snapshot/cmd failed (protected): " .. tostring(err))
        end
    end)

    return false
end)

log_msg("AutoDrinkBridge (Exact mgs.Player/Bartender/Glass) loaded. State path: " .. STATE_PATH)
