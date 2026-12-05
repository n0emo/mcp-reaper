local json, check, common, item, installed_effect = ...
local tools = {}
local max_effects = 4096
local max_depth = 16
local container_bit = 0x2000000

local function named(take, address, key)
    if not reaper.TakeFX_GetNamedConfigParm then return nil end
    local ok, value = reaper.TakeFX_GetNamedConfigParm(take, address, key)
    if ok then return value end
    return nil
end

local function fx_guid(take, address)
    return common.guid(reaper.TakeFX_GetFXGUID(take, address))
end

local function tree(take)
    local root = {entries = {}, by_guid = {}, depth = 0}
    local count, total = reaper.TakeFX_GetCount(take), 0
    local function scan(parent, child_count)
        check(parent.depth <= max_depth and common.integer(child_count, 0, max_effects - total),
            "This take FX chain exceeds the bridge's depth or size limit.")
        for index = 0, child_count - 1 do
            total = total + 1
            local address, path, stride
            if parent == root then
                address, path, stride = index, index + 1, count + 1
            else
                path = parent.path + parent.stride * (index + 1)
                stride = parent.stride * (child_count + 1)
                check(common.integer(path, 1, 0x7fffff), "This FX container path is too large for REAPER.")
                address = tonumber(named(take, parent.address, "container_item." .. index)) or (container_bit | path)
            end
            local guid = fx_guid(take, address)
            check(not root.by_guid[guid], "This FX GUID is ambiguous on the take.")
            local children = tonumber(named(take, address, "container_count"))
            local entry = {
                address = address, path = path, stride = stride, guid = guid, index = index,
                parent = parent, depth = parent.depth + 1, children = children, entries = {},
            }
            root.by_guid[guid] = entry
            parent.entries[#parent.entries + 1] = entry
            if children and children > 0 then scan(entry, children) end
        end
    end
    scan(root, count)
    return root
end

local function container_or_root(root, guid)
    if guid == nil then return root end
    local found = root.by_guid[common.guid(guid)]
    check(found and found.children ~= nil, "parent_fx_guid must identify a take FX container.")
    return found
end

local function entry_for(root, guid)
    local found = root.by_guid[common.guid(guid)]
    check(found, "FX GUID was not found on the take.")
    return found
end

local function resolve(project, args, write)
    common.check_revision(project, args.expected_revision, write)
    local take, object = item.resolve_take(project, args.take_guid)
    local root = tree(take)
    return take, object, entry_for(root, args.fx_guid), root
end

local function row(take, entry)
    local _, name = reaper.TakeFX_GetFXName(take, entry.address, "")
    local _, preset = reaper.TakeFX_GetPreset(take, entry.address, "")
    local preset_index, preset_count = reaper.TakeFX_GetPresetIndex(take, entry.address)
    local kind, inputs, outputs = reaper.TakeFX_GetIOSize(take, entry.address)
    return {
        fx_guid = entry.guid, index = entry.index, parent_fx_guid = entry.parent.guid,
        name = common.utf8_string(name or ""), enabled = reaper.TakeFX_GetEnabled(take, entry.address),
        offline = reaper.TakeFX_GetOffline(take, entry.address),
        open = reaper.TakeFX_GetOpen(take, entry.address),
        parameter_count = math.max(0, reaper.TakeFX_GetNumParams(take, entry.address)),
        child_count = entry.children or 0, is_container = entry.children ~= nil,
        preset = common.utf8_string(preset or ""), preset_index = preset_index,
        preset_count = math.max(0, preset_count), input_pins = kind >= 0 and inputs or nil,
        output_pins = kind >= 0 and outputs or nil,
    }
end

local function order(parent)
    local result = {}
    for _, entry in ipairs(parent.entries) do result[#result + 1] = entry.guid end
    return result
end

local function validate_order(parent, expected)
    check(#parent.entries == #expected, "REAPER did not retain the expected take FX count.")
    for index, guid in ipairs(expected) do
        check(not guid or parent.entries[index].guid == guid, "REAPER changed the order of take effects.")
    end
end

local function insertion_address(parent, index)
    if not parent.guid then return index end
    local path = parent.path + parent.stride * (index + 1)
    check(common.integer(path, 1, 0x7fffff), "This FX container path is too large for REAPER.")
    return container_bit | path
end

function tools.list_take_fx(project, args)
    common.check_revision(project, args.expected_revision)
    local take = item.resolve_take(project, args.take_guid)
    local parent = container_or_root(tree(take), args.parent_fx_guid)
    local offset, limit = common.pagination(args)
    local effects = json.array()
    for index = offset + 1, math.min(#parent.entries, offset + limit) do
        effects[#effects + 1] = row(take, parent.entries[index])
    end
    return item.page(project, effects, "effects", offset, limit, #parent.entries)
end

function tools.add_take_fx(project, args)
    common.check_revision(project, args.expected_revision, true)
    local take, object = item.resolve_take(project, args.take_guid)
    local root = tree(take)
    local parent = container_or_root(root, args.parent_fx_guid)
    local index = args.index or #parent.entries
    check(common.integer(index, 0, #parent.entries), "Index is outside the destination take FX chain.")
    local effect = installed_effect(args.ident)
    local expected = order(parent)
    table.insert(expected, index + 1, false)
    local fx = item.edit(project, "MCP: Add take FX", object, function()
        local result = reaper.TakeFX_AddByName(take, effect.selector, -1000 - insertion_address(parent, index))
        check(result >= 0, "REAPER could not add this installed FX.")
        local updated = container_or_root(tree(take), args.parent_fx_guid)
        validate_order(updated, expected)
        local entry = updated.entries[index + 1]
        check(not root.by_guid[entry.guid], "REAPER reused an existing FX GUID.")
        local actual = row(take, entry)
        if effect.selector ~= effect.native_ident then
            check(actual.name == effect.name, "REAPER loaded a different FX for the shared installed identifier.")
        end
        return actual
    end)
    return item.result(project, {fx = fx})
end

function tools.delete_take_fx(project, args)
    local take, object, entry = resolve(project, args, true)
    local expected = order(entry.parent)
    table.remove(expected, entry.index + 1)
    item.edit(project, "MCP: Delete take FX", object, function()
        check(reaper.TakeFX_Delete(take, entry.address), "REAPER could not delete the take FX.")
        local updated = tree(take)
        validate_order(container_or_root(updated, entry.parent.guid), expected)
        check(not updated.by_guid[entry.guid], "REAPER retained the deleted FX.")
    end)
    return item.result(project, {fx_guid = entry.guid})
end

function tools.transfer_take_fx(project, args)
    local take, object, entry = resolve(project, args, true)
    local destination, destination_item = item.resolve_take(project, args.destination_take_guid)
    local source_parent = entry.parent
    local old_destination = tree(destination)
    local target_parent = container_or_root(old_destination, args.parent_fx_guid)
    local same_chain = take == destination and target_parent.guid == source_parent.guid
    local move = args.move == true
    local index = args.index or (#target_parent.entries - ((move and same_chain) and 1 or 0))
    check(common.integer(index, 0, #target_parent.entries - ((move and same_chain) and 1 or 0)),
        "Index is outside the destination take FX chain.")
    if take == destination then
        local ancestor = target_parent
        while ancestor do
            check(ancestor.guid ~= entry.guid, "An FX cannot be transferred into its own container subtree.")
            ancestor = ancestor.parent
        end
    end
    local source_order, destination_order = order(source_parent), order(target_parent)
    if move then table.remove(source_order, entry.index + 1) end
    if move and same_chain then destination_order = source_order end
    table.insert(destination_order, index + 1, move and entry.guid or false)
    local updated = item.edit(project, move and "MCP: Move take FX" or "MCP: Copy take FX", object, function()
        if not (move and same_chain and entry.index == index) then
            reaper.TakeFX_CopyToTake(take, entry.address, destination, insertion_address(target_parent, index), move)
        end
        local destination_tree = tree(destination)
        local actual_parent = container_or_root(destination_tree, args.parent_fx_guid)
        validate_order(actual_parent, destination_order)
        if move and not same_chain then
            validate_order(container_or_root(tree(take), source_parent.guid), source_order)
        end
        local actual = actual_parent.entries[index + 1]
        if not move then
            check(not old_destination.by_guid[actual.guid] and actual.guid ~= entry.guid,
                "REAPER reused an existing FX GUID.")
        end
        return row(destination, actual)
    end, destination_item)
    return item.result(project, {fx = updated})
end

function tools.set_take_fx(project, args)
    local take, object, entry = resolve(project, args, true)
    check(args.enabled ~= nil or args.offline ~= nil or args.preset_index ~= nil, "Specify an FX setting to change.")
    if args.preset_index ~= nil then
        local _, total = reaper.TakeFX_GetPresetIndex(take, entry.address)
        check(common.integer(args.preset_index, 0, total - 1), "Preset index is outside REAPER's preset list.")
        check(args.offline ~= true and (args.offline == false or not reaper.TakeFX_GetOffline(take, entry.address)),
            "Bring the FX online to set a preset.")
    end
    local actual = item.edit(project, "MCP: Edit take FX", object, function()
        if args.offline == false then reaper.TakeFX_SetOffline(take, entry.address, false) end
        if args.preset_index ~= nil then
            check(reaper.TakeFX_SetPresetByIndex(take, entry.address, args.preset_index), "REAPER rejected the preset.")
        end
        if args.enabled ~= nil then reaper.TakeFX_SetEnabled(take, entry.address, args.enabled) end
        if args.offline == true then reaper.TakeFX_SetOffline(take, entry.address, true) end
        local value = row(take, entry)
        check((args.offline == nil or value.offline == args.offline)
            and (args.enabled == nil or value.enabled == args.enabled)
            and (args.preset_index == nil or value.preset_index == args.preset_index),
            "REAPER did not retain the requested FX state.")
        return value
    end)
    return item.result(project, {fx = actual})
end

local function parameter_row(take, fx, index)
    local _, name = reaper.TakeFX_GetParamName(take, fx, index, "")
    local _, formatted = reaper.TakeFX_GetFormattedParamValue(take, fx, index, "")
    local ok, ident = reaper.TakeFX_GetParamIdent(take, fx, index, "")
    local value, minimum, maximum = reaper.TakeFX_GetParam(take, fx, index)
    return {
        index = index, ident = ok and common.utf8_string(ident) or nil, name = common.utf8_string(name or ""),
        formatted = common.utf8_string(formatted or ""), value = value, minimum = minimum, maximum = maximum,
        normalized = reaper.TakeFX_GetParamNormalized(take, fx, index),
    }
end

function tools.list_take_fx_parameters(project, args)
    local take, _, entry = resolve(project, args)
    local offset, limit = common.pagination(args)
    local total = reaper.TakeFX_GetNumParams(take, entry.address)
    local parameters = json.array()
    for index = offset, math.min(total, offset + limit) - 1 do
        parameters[#parameters + 1] = parameter_row(take, entry.address, index)
    end
    return item.page(project, parameters, "parameters", offset, limit, total)
end

function tools.set_take_fx_parameter(project, args)
    local take, object, entry = resolve(project, args, true)
    local index = args.index
    if args.ident then
        check(index == nil, "Choose one parameter selector.")
        item.text(args.ident, 1024, "parameter identifier")
        index = reaper.TakeFX_GetParamFromIdent(take, entry.address, args.ident)
    end
    check(common.integer(index, 0, reaper.TakeFX_GetNumParams(take, entry.address) - 1), "Unknown take FX parameter.")
    check(not reaper.TakeFX_GetOffline(take, entry.address), "Bring the take FX online to change parameters.")
    item.number(args.normalized, 0, 1, "normalized parameter value")
    local parameter = item.edit(project, "MCP: Set take FX parameter", object, function()
        check(reaper.TakeFX_SetParamNormalized(take, entry.address, index, args.normalized), "REAPER rejected the FX parameter value.")
        reaper.TakeFX_EndParamEdit(take, entry.address, index)
        return parameter_row(take, entry.address, index)
    end)
    return item.result(project, {parameter = parameter})
end

local read_config_keys = {
    fx_ident = true, fx_type = true, fx_name = true, original_name = true, renamed_name = true,
    container_count = true, parent_container = true, channel_config = true, container_nch = true,
    container_nch_in = true, container_nch_out = true, parallel = true, force_auto_bypass = true,
}

local function read_config(take, address, key)
    return item.text(named(take, address, key), 4096, "supported take FX config value", true)
end

function tools.get_take_fx_config(project, args)
    local take, _, entry = resolve(project, args)
    local key = item.text(args.key, 128, "FX config key")
    check(read_config_keys[key] or key:match("^container_item%.%d+$"), "This take FX config key is outside the allowlist.")
    return item.result(project, {value = read_config(take, entry.address, key)})
end

function tools.set_take_fx_config(project, args)
    local take, object, entry = resolve(project, args, true)
    local key = args.key
    local value = item.text(args.value, 1024, "FX config value", true)
    if key == "renamed_name" then
        check(not value:find("[\r\n]"), "FX name must fit on one line.")
    else
        local maximum = ({parallel = 2, force_auto_bypass = 1, container_nch = 128,
            container_nch_in = 128, container_nch_out = 128})[key]
        check(maximum and value:match("^%d+$") and common.integer(tonumber(value), 0, maximum),
            "This take FX config key or value is outside the writable range.")
    end
    check(reaper.TakeFX_SetNamedConfigParm, "This REAPER version does not expose take FX config writes.")
    local actual = item.edit(project, "MCP: Set take FX config", object, function()
        check(reaper.TakeFX_SetNamedConfigParm(take, entry.address, key, value), "REAPER rejected the FX config.")
        local readback = read_config(take, entry.address, key)
        check(readback == value or (key ~= "renamed_name" and tonumber(readback) == tonumber(value)),
            "REAPER did not retain the requested take FX config value.")
        return readback
    end)
    return item.result(project, {value = actual})
end

local function pin_address(take, fx, args)
    local output = args.direction == "output"
    local kind, inputs, outputs = reaper.TakeFX_GetIOSize(take, fx)
    local bank = args.bank or 0
    check((output or args.direction == "input") and common.integer(bank, 0, 1)
        and kind >= 0 and common.integer(args.pin, 0, (output and outputs or inputs) - 1),
        "This take FX does not expose the requested pin.")
    return output and 1 or 0, args.pin + bank * 0x1000000
end

local function pin_mask(take, fx, direction, pin)
    local low, high = reaper.TakeFX_GetPinMappings(take, fx, direction, pin)
    return {low = low & 0xffffffff, high = high & 0xffffffff}
end

local function signed_mask(value)
    return value < 0x80000000 and value or value - 0x100000000
end

function tools.get_take_fx_pin(project, args)
    local take, _, entry = resolve(project, args)
    local direction, pin = pin_address(take, entry.address, args)
    return item.result(project, pin_mask(take, entry.address, direction, pin))
end

function tools.set_take_fx_pin(project, args)
    local take, object, entry = resolve(project, args, true)
    local direction, pin = pin_address(take, entry.address, args)
    check(common.integer(args.low, 0, 0xffffffff) and common.integer(args.high, 0, 0xffffffff),
        "Take FX pin masks must be unsigned 32-bit integers.")
    local actual = item.edit(project, "MCP: Set take FX pin", object, function()
        check(reaper.TakeFX_SetPinMappings(take, entry.address, direction, pin, signed_mask(args.low),
            signed_mask(args.high)), "REAPER rejected the take FX pin mapping.")
        local value = pin_mask(take, entry.address, direction, pin)
        check(value.low == args.low and value.high == args.high, "REAPER did not retain the take FX pin mapping.")
        return value
    end)
    return item.result(project, actual)
end

local max_chain_bytes = 256 * 1024

local function block_line(line)
    if line:match("^%s*<[%w_]") then return 1 end
    if line:match("^%s*>%s*$") then return -1 end
    return 0
end

local function chain_range(chunk, take_guid)
    local depth, current, first = 0
    for start, line, after in chunk:gmatch("()([^\n]*)\n()") do
        local change = block_line(line)
        if depth == 1 then
            if line:match("^%s*TAKE%s") or line:match("^%s*TAKE%s*$") or change == -1 then
                if current == take_guid then return start, start end
                current = nil
            else
                local guid = line:match("^%s*GUID%s+({[^}]+})%s*$")
                if guid then current = guid:upper() end
                if current == take_guid and line:match("^%s*<TAKEFX%s*$") then first = start end
            end
        elseif depth == 2 and first and change == -1 then
            return first, after
        end
        depth = depth + change
    end
    error("Could not locate only the requested take's FX chain in the item state.", 0)
end

local function chain_result(project, guid, chunk)
    check(#chunk <= max_chain_bytes, "The take FX chain exceeds the bridge state size limit.")
    local hex = chunk:gsub(".", function(byte) return string.format("%02x", byte:byte()) end)
    return item.result(project, {take_guid = guid, data_hex = hex, bytes = #chunk})
end

function tools.get_take_fx_chain(project, args)
    common.check_revision(project, args.expected_revision)
    local take, object = item.resolve_take(project, args.take_guid)
    local guid, snapshot = item.take_guid(take), item.snapshot(object)
    local first, after = chain_range(snapshot, guid)
    return chain_result(project, guid, snapshot:sub(first, after - 1))
end

local function decode_chain(data)
    check(type(data) == "string" and #data <= max_chain_bytes * 2 and #data % 2 == 0
        and not data:find("[^%x]"), "Invalid take FX chain hex bytes.")
    local chunk = data:gsub("..", function(pair) return string.char(tonumber(pair, 16)) end)
    if chunk == "" then return chunk, {} end
    check(chunk:match("^%s*<TAKEFX\r?\n") and chunk:sub(-1) == "\n" and not chunk:find("\0", 1, true),
        "Expected a complete native TAKEFX block.")
    local expected, depth, count = {}, 0, 0
    for start, line, after in chunk:gmatch("()([^\n]*)\n()") do
        check(depth > 0 or start == 1, "The replacement contains data outside its take FX chain.")
        local guid = line:match("^%s*FXID%s+({[^}]+})%s*$")
        if guid then
            guid = common.guid(guid)
            check(not expected[guid], "The replacement contains duplicate FX GUIDs.")
            expected[guid], count = true, count + 1
        end
        depth = depth + block_line(line)
        check(depth >= 0 and depth <= max_depth + 4 and (depth ~= 0 or after == #chunk + 1),
            "The replacement take FX chain is not a single balanced block.")
    end
    check(depth == 0 and count > 0 and count <= max_effects, "Expected a nonempty native take FX chain.")
    return chunk, expected
end

function tools.replace_take_fx_chain(project, args)
    common.check_revision(project, args.expected_revision, true)
    local take, object = item.resolve_take(project, args.take_guid)
    local guid, snapshot = item.take_guid(take), item.snapshot(object)
    local replacement, expected = decode_chain(args.data_hex)
    local first, after = chain_range(snapshot, guid)
    local prefix, suffix = snapshot:sub(1, first - 1), snapshot:sub(after)
    if replacement == snapshot:sub(first, after - 1) then return chain_result(project, guid, replacement) end
    for index = 0, reaper.CountMediaItems(project) - 1 do
        local candidate = reaper.GetMediaItem(project, index)
        for take_index = 0, reaper.CountTakes(candidate) - 1 do
            local other = reaper.GetTake(candidate, take_index)
            if other and other ~= take and reaper.TakeFX_GetCount(other) > 0 then
                for fx_guid in pairs(tree(other).by_guid) do
                    check(not expected[fx_guid], "A replacement FX GUID already belongs to another take.")
                end
            end
        end
    end
    local actual = item.edit(project, "MCP: Replace take FX chain", object, function()
        check(reaper.SetItemStateChunk(object, prefix .. replacement .. suffix, false),
            "REAPER rejected the replacement take FX chain.")
        local current = item.resolve_take(project, guid)
        local updated = item.snapshot(object)
        local new_first, new_after = chain_range(updated, guid)
        check(updated:sub(1, new_first - 1) == prefix and updated:sub(new_after) == suffix,
            "REAPER changed item state outside the replacement take FX chain.")
        local actual_tree = tree(current)
        for fx_guid in pairs(expected) do check(actual_tree.by_guid[fx_guid], "REAPER did not retain a replacement FX GUID.") end
        for fx_guid in pairs(actual_tree.by_guid) do check(expected[fx_guid], "REAPER loaded an unexpected FX GUID.") end
        local result = updated:sub(new_first, new_after - 1)
        check(#result <= max_chain_bytes, "The loaded take FX chain exceeds the bridge state size limit.")
        return result
    end)
    return chain_result(project, guid, actual)
end

local show_modes = {hide_chain = 0, show_chain = 1, hide_float = 2, show_float = 3}

function tools.show_take_fx_window(project, args)
    local take, _, entry = resolve(project, args, true)
    local mode = show_modes[args.mode]
    check(mode, "Unknown take FX window mode.")
    reaper.TakeFX_Show(take, entry.address, mode)
    return item.result(project, {
        chain_index = reaper.TakeFX_GetChainVisible(take),
        floating = reaper.TakeFX_GetFloatingWindow(take, entry.address) ~= nil,
        open = reaper.TakeFX_GetOpen(take, entry.address),
    })
end

return tools
