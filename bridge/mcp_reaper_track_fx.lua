local json, check, common = ...
local tools = {}
local input_bit = 0x1000000
local container_bit = 0x2000000
local max_fx = 4096
local max_depth = 16
local max_chain_bytes = 256 * 1024
local max_snapshot_bytes = 4 * 1024 * 1024
local max_config_bytes = 64 * 1024
local chain_tags = { main = "FXCHAIN", input = "FXCHAIN_REC" }

local function checked_text(value, max_length, label, empty)
    check(type(value) == "string" and (empty or #value > 0) and #value <= max_length
        and not value:find("\0", 1, true) and utf8.len(value), "Invalid " .. label .. ".")
    return value
end

local function chain_count(track, chain)
    if chain == "input" then return reaper.TrackFX_GetRecCount(track) end
    return reaper.TrackFX_GetCount(track)
end

local function chain_offset(chain)
    return chain == "input" and input_bit or 0
end

local function is_monitor(project, track, chain)
    return chain == "input" and track == reaper.GetMasterTrack(project)
end

local function writable_chain(project, track, chain)
    check(not is_monitor(project, track, chain),
        "REAPER's application-wide monitoring FX chain is read-only through this bridge.")
end

local function named(track, address, key)
    if not reaper.TrackFX_GetNamedConfigParm then return nil end
    local ok, value = reaper.TrackFX_GetNamedConfigParm(track, address, key)
    if ok then return value end
    return nil
end

local function fx_guid(track, address)
    local guid = reaper.TrackFX_GetFXGUID(track, address)
    check(guid and guid ~= "", "REAPER could not address an FX in this chain.")
    return common.guid(guid)
end

local function fx_tree(track, chain)
    check(chain_tags[chain], "chain must be main or input.")
    local tree = { chain = chain, entries = {}, by_guid = {}, depth = 0 }
    local count = chain_count(track, chain)
    local offset = chain_offset(chain)
    local total = 0
    local function scan(parent, child_count)
        check(parent.depth <= max_depth and common.integer(child_count, 0, max_fx - total),
            "This FX chain exceeds the bridge's depth or size limit.")
        for index = 0, child_count - 1 do
            total = total + 1
            check(total <= max_fx, "This FX chain exceeds the bridge's size limit.")
            local path, stride, address
            if parent == tree then
                path, stride, address = index + 1, count + 1, offset + index
            else
                path = parent.path + parent.stride * (index + 1)
                stride = parent.stride * (child_count + 1)
                address = tonumber(named(track, parent.address, "container_item." .. index))
                    or (container_bit | offset | path)
                check(common.integer(path, 1, 0x7fffff), "This FX container path is too large for REAPER.")
            end
            local guid = fx_guid(track, address)
            check(not tree.by_guid[guid], "This FX GUID is ambiguous in its chain.")
            local children = tonumber(named(track, address, "container_count"))
            local entry = {
                chain = chain, address = address, index = index, guid = guid, parent = parent,
                children = children, entries = {}, depth = parent.depth + 1, path = path, stride = stride,
            }
            tree.by_guid[guid] = entry
            parent.entries[#parent.entries + 1] = entry
            if children and children > 0 then scan(entry, children) end
        end
    end
    scan(tree, count)
    return tree
end

local function lookup_on_track(track, guid)
    local main = fx_tree(track, "main")
    local input = fx_tree(track, "input")
    local regular, record = main.by_guid[guid], input.by_guid[guid]
    check(not (regular and record), "This FX GUID is ambiguous on the track.")
    check(regular or record, "FX GUID was not found on the specified track.")
    return regular or record, (regular and main or input)
end

local function resolve(project, args)
    local track = common.resolve(project, args.track_guid)
    local entry, tree = lookup_on_track(track, common.guid(args.fx_guid))
    return track, entry, tree
end

function tools.resolve_fx(project, track_guid, guid)
    local track, entry = resolve(project, { track_guid = track_guid, fx_guid = guid })
    return track, entry.address, is_monitor(project, track, entry.chain)
end

local function container_or_root(tree, guid)
    if guid == nil then return tree end
    local entry = tree.by_guid[common.guid(guid)]
    check(entry and entry.children ~= nil, "parent_fx_guid must identify a container in the destination chain.")
    return entry
end

local function child_address(parent, index)
    if not parent.guid then return chain_offset(parent.chain) + index end
    local path = parent.path + parent.stride * (index + 1)
    check(common.integer(path, 1, 0x7fffff), "This FX container path is too large for REAPER.")
    return container_bit | chain_offset(parent.chain) | path
end

local function fx_row(track, entry)
    local address = entry.address
    local _, name = reaper.TrackFX_GetFXName(track, address, "")
    local _, preset = reaper.TrackFX_GetPreset(track, address, "")
    local preset_index, preset_count = reaper.TrackFX_GetPresetIndex(track, address)
    return {
        fx_guid = entry.guid, name = common.utf8_string(name or ""), index = entry.index,
        chain = entry.chain, parent_fx_guid = entry.parent.guid,
        enabled = reaper.TrackFX_GetEnabled(track, address),
        offline = reaper.TrackFX_GetOffline(track, address),
        parameter_count = math.max(0, reaper.TrackFX_GetNumParams(track, address)),
        child_count = entry.children or 0, preset = common.utf8_string(preset or ""),
        preset_index = preset_index or -1, preset_count = math.max(0, preset_count or 0),
    }
end

local function installed_inventory()
    check(reaper.EnumInstalledFX, "This REAPER version does not expose the installed FX inventory.")
    local rows, groups = {}, {}
    for index = 0, 65535 do
        local ok, name, ident = reaper.EnumInstalledFX(index)
        if not ok then
            for _, row in ipairs(rows) do
                local group = groups[row.native_ident]
                if group.separate then
                    row.ident = row.native_ident .. "\n" .. row.name
                    row.selector = row.name
                else
                    row.ident = row.native_ident
                    row.selector = row.native_ident
                end
            end
            return rows
        end
        local group = groups[ident]
        if group then
            if name ~= group.name and not (name:match("^JS:") and group.name:match("^JS:")) then
                group.separate = true
            end
        else
            groups[ident] = { name = name }
        end
        rows[#rows + 1] = { name = name, native_ident = ident }
    end
    error("The installed FX inventory exceeds the bridge's size limit.", 0)
end

local function installed_effect(ident)
    checked_text(ident, 4096, "FX identifier")
    for _, row in ipairs(installed_inventory()) do
        if row.ident == ident then return row end
    end
    error("FX identifier was not found in the installed FX inventory.", 0)
end

local function snapshot(track)
    local ok, text = reaper.GetTrackStateChunk(track, "", false)
    check(ok and #text < max_snapshot_bytes and text:match("\n>%s*$"),
        "REAPER could not snapshot the full track within the bridge size limit.")
    return text
end

local function normalized_snapshot(text)
    -- REAPER may write this default lane-recording record explicitly after a native state load.
    return (text:gsub("\nLANEREC %-1 %-1 %-1 0\n", "\n"))
end

local function restore(track, text)
    if snapshot(track) == text then return end
    check(reaper.SetTrackStateChunk(track, text, false)
        and normalized_snapshot(snapshot(track)) == normalized_snapshot(text),
        "Could not verify restoration of the track FX state.")
end

local function fx_edit(project, description, track, operation, other)
    local original = snapshot(track)
    local other_original
    if other and other ~= track then other_original = snapshot(other) end
    return common.edit(project, "MCP: " .. description, operation, function()
        if not other_original then
            restore(track, original)
            return
        end
        local first_ok, first_error = pcall(restore, track, original)
        local second_ok, second_error = pcall(restore, other, other_original)
        check(first_ok, first_error)
        check(second_ok, second_error)
    end)
end

local function insertion_index(value, maximum)
    if value == nil then return maximum end
    check(common.integer(value, 0, maximum), "index is outside the destination FX list.")
    return value
end

local function order(parent)
    local guids = {}
    for i, entry in ipairs(parent.entries) do guids[i] = entry.guid end
    return guids
end

local function check_order(parent, expected)
    check(#parent.entries == #expected, "REAPER returned an unexpected FX count after the edit.")
    for i, guid in ipairs(expected) do
        check(not guid or parent.entries[i].guid == guid, "REAPER returned an unexpected FX order after the edit.")
    end
end

local function same_subtree(source_track, source, destination_track, destination, move)
    check((source.guid == destination.guid) == move
        and #source.entries == #destination.entries, "REAPER returned an unexpected transferred FX.")
    if not move then
        local _, source_name = reaper.TrackFX_GetFXName(source_track, source.address, "")
        local _, destination_name = reaper.TrackFX_GetFXName(destination_track, destination.address, "")
        check(source_name == destination_name, "REAPER copied a different FX.")
    end
    for i, entry in ipairs(source.entries) do
        same_subtree(source_track, entry, destination_track, destination.entries[i], move)
    end
end

function tools.list_installed_fx(_, args)
    local offset, limit = common.pagination(args)
    local query = args.query and checked_text(args.query, 4096, "FX query", true):lower()
    local effects = json.array()
    local total = 0
    for _, effect in ipairs(installed_inventory()) do
        if not query or effect.name:lower():find(query, 1, true) or effect.ident:lower():find(query, 1, true) then
            if total >= offset and #effects < limit then
                effects[#effects + 1] = {
                    name = common.utf8_string(effect.name), ident = common.utf8_string(effect.ident),
                }
            end
            total = total + 1
        end
    end
    return { effects = effects, total = total }
end

function tools.list_track_fx(project, args)
    local track = common.resolve(project, args.track_guid)
    local parent = container_or_root(fx_tree(track, args.chain), args.parent_fx_guid)
    local offset, limit = common.pagination(args)
    local effects = json.array()
    for i = offset + 1, math.min(#parent.entries, offset + limit) do
        effects[#effects + 1] = fx_row(track, parent.entries[i])
    end
    return { effects = effects, total = #parent.entries }
end

function tools.add_track_fx(project, args)
    local track = common.resolve(project, args.track_guid)
    writable_chain(project, track, args.chain)
    local tree = fx_tree(track, args.chain)
    local parent = container_or_root(tree, args.parent_fx_guid)
    local index = insertion_index(args.index, #parent.entries)
    local effect = installed_effect(args.ident)
    local expected = order(parent)
    table.insert(expected, index + 1, false)
    local address = child_address(parent, index) & ~input_bit

    return fx_edit(project, "Add track FX", track, function()
        local result = reaper.TrackFX_AddByName(track, effect.selector, args.chain == "input", -1000 - address)
        check(result >= 0, "REAPER could not add this installed FX.")
        local updated = container_or_root(fx_tree(track, args.chain), args.parent_fx_guid)
        check_order(updated, expected)
        local entry = updated.entries[index + 1]
        check(not tree.by_guid[entry.guid], "REAPER reused an existing FX GUID.")
        local result = fx_row(track, entry)
        if effect.selector ~= effect.native_ident then
            check(result.name == effect.name, "REAPER loaded a different FX for the shared installed identifier.")
        end
        return { fx = result }
    end)
end

function tools.delete_track_fx(project, args)
    local track, entry = resolve(project, args)
    writable_chain(project, track, entry.chain)
    local expected = order(entry.parent)
    table.remove(expected, entry.index + 1)

    return fx_edit(project, "Delete track FX", track, function()
        check(reaper.TrackFX_Delete(track, entry.address), "REAPER could not delete the FX.")
        local tree = fx_tree(track, entry.chain)
        check(not tree.by_guid[entry.guid], "The deleted FX is still present in the chain.")
        check_order(container_or_root(tree, entry.parent.guid), expected)
        return {}
    end)
end

function tools.transfer_track_fx(project, args)
    check(args.mode == "move" or args.mode == "copy", "mode must be move or copy.")
    local move = args.mode == "move"
    local source_track, source = resolve(project, args)
    local destination_track = common.resolve(project, args.destination_track_guid)
    writable_chain(project, destination_track, args.chain)
    writable_chain(project, source_track, source.chain)
    local destination_tree = fx_tree(destination_track, args.chain)
    local parent = container_or_root(destination_tree, args.parent_fx_guid)
    local same_chain = source_track == destination_track and source.chain == args.chain
    if same_chain then
        local ancestor = parent
        while ancestor do
            check(ancestor.guid ~= source.guid, "An FX cannot be transferred into its own container subtree.")
            ancestor = ancestor.parent
        end
    end
    local same_parent = same_chain and source.parent.guid == parent.guid
    local expected_source = order(source.parent)
    local expected_dest = order(parent)
    if move then
        table.remove(expected_source, source.index + 1)
        if same_parent then expected_dest = expected_source end
    end
    local index = insertion_index(args.index, #expected_dest)
    if move and same_parent and index == source.index then return { fx = fx_row(source_track, source) } end
    table.insert(expected_dest, index + 1, move and source.guid or false)
    local destination_address = child_address(parent, index)

    return fx_edit(project, move and "Move track FX" or "Copy track FX", destination_track, function()
        reaper.TrackFX_CopyToTrack(source_track, source.address, destination_track, destination_address, move)
        local updated_dest = fx_tree(destination_track, args.chain)
        local updated_parent = container_or_root(updated_dest, args.parent_fx_guid)
        check_order(updated_parent, expected_dest)
        local destination = updated_parent.entries[index + 1]
        if move then
            same_subtree(source_track, source, destination_track, destination, true)
            if not same_parent then
                local updated_source = same_chain and updated_dest or fx_tree(source_track, source.chain)
                check_order(container_or_root(updated_source, source.parent.guid), expected_source)
                if not same_chain then
                    check(not updated_source.by_guid[source.guid], "The moved FX remains in its source chain.")
                end
            end
        else
            check(not destination_tree.by_guid[destination.guid], "REAPER reused an existing FX GUID.")
            local updated_source = same_chain and updated_dest or fx_tree(source_track, source.chain)
            local current_source = updated_source.by_guid[source.guid]
            check(current_source, "The original FX was lost during a copy.")
            same_subtree(source_track, current_source, destination_track, destination, false)
            if not same_parent then
                check_order(container_or_root(updated_source, source.parent.guid), expected_source)
            end
        end
        return { fx = fx_row(destination_track, destination) }
    end, move and source_track or nil)
end

function tools.set_track_fx(project, args)
    local track, entry = resolve(project, args)
    writable_chain(project, track, entry.chain)
    local address = entry.address
    local preset, preset_index, enabled, offline = args.preset, args.preset_index, args.enabled, args.offline
    check(preset ~= nil or preset_index ~= nil or enabled ~= nil or offline ~= nil, "Specify an FX setting to change.")
    check(enabled == nil or type(enabled) == "boolean", "enabled must be a boolean.")
    check(offline == nil or type(offline) == "boolean", "offline must be a boolean.")
    check(preset == nil or preset_index == nil, "Choose one preset selector.")
    if preset ~= nil then
        checked_text(preset, 4096, "preset name")
        check(not preset:find("[/\\\r\n]") and not preset:match("^%a:"),
            "Choose a preset name or index from REAPER's preset dropdown.")
    end
    if preset_index ~= nil then
        local _, maximum = reaper.TrackFX_GetPresetIndex(track, address)
        check(common.integer(preset_index, 0, maximum - 1), "preset_index is outside REAPER's preset list.")
    end
    check(not (offline == true and (preset or preset_index)), "A preset requires the FX to remain online.")
    check(offline == false or not (preset or preset_index) or not reaper.TrackFX_GetOffline(track, address),
        "Bring the FX online to set a preset.")

    return fx_edit(project, "Set track FX", track, function()
        if offline == false then reaper.TrackFX_SetOffline(track, address, false) end
        if preset then
            check(reaper.TrackFX_SetPreset(track, address, preset), "REAPER could not select the named preset.")
            local _, actual = reaper.TrackFX_GetPreset(track, address, "")
            local basename = actual and actual:match("[^/\\]+$")
            check(actual == preset or (basename and basename:gsub("%.vstpreset$", "") == preset),
                "REAPER did not retain the requested preset.")
        elseif preset_index then
            check(reaper.TrackFX_SetPresetByIndex(track, address, preset_index)
                and reaper.TrackFX_GetPresetIndex(track, address) == preset_index,
                "REAPER did not retain the requested preset index.")
        end
        if enabled ~= nil then reaper.TrackFX_SetEnabled(track, address, enabled) end
        if offline == true then reaper.TrackFX_SetOffline(track, address, true) end
        local result = fx_row(track, entry)
        check((enabled == nil or result.enabled == enabled) and (offline == nil or result.offline == offline),
            "REAPER did not retain the requested FX state.")
        return { fx = result }
    end)
end

local function host_parameter_ids(track, address)
    local ids = {}
    if reaper.TrackFX_GetParamFromIdent then
        for _, name in ipairs({ ":wet", ":bypass", ":delta" }) do
            local index = reaper.TrackFX_GetParamFromIdent(track, address, name)
            if index >= 0 then ids[index] = name end
        end
    end
    return ids
end

local function parameter_ident(track, address, index, host_ids)
    if host_ids[index] then return host_ids[index] end
    local _, ident = reaper.TrackFX_GetParamIdent(track, address, index, "")
    return common.utf8_string(ident or "")
end

local function parameter_row(track, address, index, host_ids)
    local _, name = reaper.TrackFX_GetParamName(track, address, index, "")
    local _, formatted = reaper.TrackFX_GetFormattedParamValue(track, address, index, "")
    local normalized = reaper.TrackFX_GetParamNormalized(track, address, index)
    check(common.finite(normalized) and normalized >= 0 and normalized <= 1,
        "REAPER returned an invalid normalized parameter value.")
    return {
        index = index, ident = parameter_ident(track, address, index, host_ids),
        name = common.utf8_string(name or ""), formatted = common.utf8_string(formatted or ""),
        normalized = normalized,
    }
end

function tools.list_track_fx_parameters(project, args)
    local track, entry = resolve(project, args)
    local offset, limit = common.pagination(args)
    local total = reaper.TrackFX_GetNumParams(track, entry.address)
    local parameters = json.array()
    local host_ids = host_parameter_ids(track, entry.address)
    for index = offset, math.min(total, offset + limit) - 1 do
        parameters[#parameters + 1] = parameter_row(track, entry.address, index, host_ids)
    end
    return { parameters = parameters, total = total }
end

function tools.set_track_fx_parameters(project, args)
    local track, entry = resolve(project, args)
    writable_chain(project, track, entry.chain)
    local address = entry.address
    check(not reaper.TrackFX_GetOffline(track, address), "Bring the FX online to set parameters.")
    local changes = args.parameters
    check(json.is_array(changes) and #changes >= 1 and #changes <= 256, "Supply 1 to 256 parameter changes.")
    local seen = {}
    local total = reaper.TrackFX_GetNumParams(track, address)
    local host_ids = host_parameter_ids(track, address)
    for _, change in ipairs(changes) do
        check(json.is_object(change) and common.integer(change.index, 0, total - 1),
            "Parameter index is outside the FX parameter list.")
        check(not seen[change.index], "A parameter index can be changed only once per request.")
        seen[change.index] = true
        check(common.finite(change.normalized) and change.normalized >= 0 and change.normalized <= 1,
            "normalized must be a number from 0 to 1.")
        if change.ident ~= nil then
            checked_text(change.ident, 4096, "parameter identifier", true)
            local actual = parameter_ident(track, address, change.index, host_ids)
            check(change.ident == actual, "The parameter identifier does not match the requested index.")
        end
    end

    return fx_edit(project, "Set track FX parameters", track, function()
        for _, change in ipairs(changes) do
            check(reaper.TrackFX_SetParamNormalized(track, address, change.index, change.normalized),
                "REAPER could not set parameter " .. change.index .. ".")
        end
        local parameters = json.array()
        local updated_host_ids = host_parameter_ids(track, address)
        for _, change in ipairs(changes) do
            local row = parameter_row(track, address, change.index, updated_host_ids)
            check(change.ident == nil or change.ident == row.ident, "An FX parameter changed identity during the edit.")
            -- A plug-in may quantize the requested value. Report the actual normalized value.
            parameters[#parameters + 1] = row
        end
        return { parameters = parameters }
    end)
end

local config_reads = {
    pdc = true, fx_type = true, fx_ident = true, fx_name = true, original_name = true, au_ids = true,
    GainReduction_dB = true, is_instrument = true, parent_container = true, container_count = true,
    chain_pdc_actual = true, chain_pdc_reporting = true, param_hovered = true,
    focused = true, last_touched = true, chain_sel = true,
}

local config_integer_ranges = {
    force_auto_bypass = {0, 1}, parallel = {0, 2},
    instance_oversample_shift = {0, 4}, chain_oversample_shift = {0, 4}, chain_pdc_mode = {0, 3},
    container_nch = {2, 128}, container_nch_in = {2, 128}, container_nch_out = {2, 128},
    container_nch_feedback = {0, 128}, want_all_kb = {0, 1}, slot_hint = {-1, 2147483647},
    TRUEPEAK = {0, 1},
}
local config_numbers = { THRESHOLD = true, CEILING = true }
local config_strings = { renamed_name = true }
local config_chunks = { vst_chunk = true, vst_chunk_program = true, clap_chunk = true }
local parameter_reads = { automatable = true, default_value = true, ["container_map.hint_id"] = true }
local modulation_fields = {
    lfo = { active = true, dir = true, phase = true, speed = true, strength = true, temposync = true,
        free = true, shape = true },
    acs = { active = true, dir = true, strength = true, attack = true, release = true, dblo = true,
        dbhi = true, chan = true, stereo = true, x2 = true, y2 = true },
    plink = { active = true, scale = true, offset = true, effect = true, param = true, midi_bus = true,
        midi_chan = true, midi_msg = true, midi_msg2 = true },
    mod = { active = true, baseline = true, visible = true },
    learn = { midi1 = true, midi2 = true, osc = true, mode = true, flags = true },
    container_map = { fx_index = true, fx_parm = true, aliased_name = true },
}

local function confirm_config_key(track, entry, key, write)
    checked_text(key, 128, "FX config key")
    local range = config_integer_ranges[key]
    if range then return "integer", range end
    if config_numbers[key] then return "number" end
    if config_strings[key] then return "text" end
    if config_chunks[key] then return "chunk" end
    if key == "channel_config" then return "channel_config" end
    if key:match("^BANDENABLED%d+$") then return "integer", {0, 1} end
    if key:match("^BANDTYPE%d+$") then return "integer", {0, 10} end
    if not write and (config_reads[key] or key:match("^container_item%.%d+$")
        or key:match("^in_pin_%d+$") or key:match("^out_pin_%d+$")) then
        return "readonly"
    end
    local parameter, path = key:match("^param%.(%d+)%.(.+)$")
    if parameter then
        local namespace, field = path:match("^([%a_]+)%.([%a_][%a_%d]*)$")
        local fields = modulation_fields[namespace]
        check(common.integer(tonumber(parameter), 0, reaper.TrackFX_GetNumParams(track, entry.address) - 1),
            "The named configuration parameter index is invalid.")
        if not write and parameter_reads[path] then return "readonly" end
        if fields and fields[field] then
            if path == "learn.osc" or path == "container_map.aliased_name" then return "text" end
            return "number"
        end
    end
    error("This named FX configuration key is outside the bridge allowlist.", 0)
end

local function read_config(track, address, key)
    local value = named(track, address, key)
    check(value ~= nil, "REAPER does not expose this configuration key on the selected FX.")
    return checked_text(value, max_config_bytes, "FX configuration value", true)
end

function tools.get_track_fx_config(project, args)
    local track, entry = resolve(project, args)
    confirm_config_key(track, entry, args.key, false)
    return { value = read_config(track, entry.address, args.key) }
end

function tools.set_track_fx_config(project, args)
    local track, entry = resolve(project, args)
    writable_chain(project, track, entry.chain)
    local kind, range = confirm_config_key(track, entry, args.key, true)
    local value = checked_text(args.value, 65536, "FX configuration value", true)
    local number, channels, channel_mode
    if kind == "integer" or kind == "number" then
        number = tonumber(value)
        check(value:match("^[%d.eE+%-]+$") and common.finite(number) and math.abs(number) <= 2147483647,
            "The named FX configuration value must be numeric.")
        if range then check(common.integer(number, range[1], range[2]), "The named FX value is outside its allowed range.") end
    elseif kind == "channel_config" then
        local count, mode = value:match("^(%d+) +(%d+)$")
        channels, channel_mode = tonumber(count or value:match("^%d+$")), tonumber(mode)
        check(common.integer(channels, 0, 128)
            and (not mode or common.integer(channel_mode, 0, 2)), "Invalid FX channel configuration.")
    elseif kind == "chunk" then
        check(#value > 0 and #value % 4 == 0 and value:match("^[A-Za-z0-9+/]+=?=?$"),
            "The plugin state must be a base64 string.")
    else
        check(not value:find("[\r\n]"), "This named FX configuration value must fit one line.")
    end
    check(reaper.TrackFX_SetNamedConfigParm, "This REAPER version does not expose named FX configuration writes.")

    return fx_edit(project, "Set track FX configuration", track, function()
        check(reaper.TrackFX_SetNamedConfigParm(track, entry.address, args.key, value),
            "REAPER could not set this named FX configuration value.")
        local actual = read_config(track, entry.address, args.key)
        local actual_number = tonumber(actual)
        local matches = actual == value
        if number and actual_number then matches = math.abs(number - actual_number) <= 1e-6 end
        if channels then
            local actual_channels, actual_mode = actual:match("^(%d+)%s+(%d+)%s+%d+$")
            matches = tonumber(actual_channels) == channels and (not channel_mode or tonumber(actual_mode) == channel_mode)
        end
        check(matches, "REAPER did not retain the requested named FX configuration value.")
        return { value = actual }
    end)
end

local function pin_address(track, entry, args)
    check(args.direction == "input" or args.direction == "output", "direction must be input or output.")
    local bank = args.bank or 0
    check(common.integer(bank, 0, 1), "bank must be 0 or 1.")
    local output = args.direction == "output"
    local kind, inputs, outputs = reaper.TrackFX_GetIOSize(track, entry.address)
    check(kind >= 0 and common.integer(args.pin, 0, (output and outputs or inputs) - 1),
        "This FX does not expose the requested pin.")
    return output and 1 or 0, bank * input_bit + args.pin
end

local function read_pin(track, address, direction, pin)
    local low, high = reaper.TrackFX_GetPinMappings(track, address, direction, pin)
    return { low = low & 0xffffffff, high = high & 0xffffffff }
end

function tools.get_track_fx_pin(project, args)
    local track, entry = resolve(project, args)
    local direction, pin = pin_address(track, entry, args)
    return read_pin(track, entry.address, direction, pin)
end

local function signed_mask(value)
    if value >= 0x80000000 then return value - 0x100000000 end
    return value
end

function tools.set_track_fx_pin(project, args)
    local track, entry = resolve(project, args)
    writable_chain(project, track, entry.chain)
    local direction, pin = pin_address(track, entry, args)
    check(common.integer(args.low, 0, 0xffffffff) and common.integer(args.high, 0, 0xffffffff),
        "FX pin masks must be unsigned 32-bit integers.")

    return fx_edit(project, "Set track FX pin mapping", track, function()
        check(reaper.TrackFX_SetPinMappings(track, entry.address, direction, pin, signed_mask(args.low),
            signed_mask(args.high)), "REAPER could not set this FX pin mapping.")
        local result = read_pin(track, entry.address, direction, pin)
        check(result.low == args.low and result.high == args.high, "REAPER did not retain the requested FX pin mapping.")
        return result
    end)
end

local function block_name(line)
    return line:match("^%s*<([A-Z][A-Z0-9_]*)")
end

local function track_chain_range(text, tag)
    check(text:match("^<TRACK[%s>]"), "REAPER did not return a native track state block.")
    local depth = 0
    local chain_start, chain_end, track_end
    for start, line, finish in text:gmatch("()([^\n]*)\n()") do
        if line:match("^%s*>%s*$") then
            if depth == 2 and chain_start and not chain_end then chain_end = finish end
            if depth == 1 then track_end = start end
            depth = depth - 1
            check(depth >= 0, "REAPER returned an unbalanced track state block.")
        else
            local block = block_name(line)
            if block then
                if depth == 1 and block == tag then
                    check(not chain_start, "REAPER returned duplicate FX chain sections.")
                    chain_start = start
                end
                depth = depth + 1
            end
        end
    end
    check(depth == 0 and track_end and (not chain_start or chain_end), "REAPER returned an incomplete track state block.")
    return chain_start or track_end, chain_end or track_end
end

local effect_blocks = {
    VST = true, AU = true, CLAP = true, JS = true, DX = true, LV2 = true, CONTAINER = true,
    VIDEO_EFFECT = true,
}
local chain_metadata_blocks = { PROGRAMENV = true, PARMENV = true, PARMLINK = true, IN_PINS = true, OUT_PINS = true }
local invalid_track_fields = {
    TRACKID = true, NAME = true, VOLPAN = true, MUTESOLO = true, REC = true,
    NCHAN = true, AUXRECV = true, MIDIOUT = true, MAINSEND = true, HWOUT = true,
}

local function parse_replacement(value, tag, old_tree, old_chain)
    local text = checked_text(value, max_chain_bytes, "FX chain text", true):gsub("\r\n", "\n")
    check(not text:find("[\1-\8\11-\31]"), "FX chain text contains an unsupported control character.")
    local expected = { entries = {} }
    if text == "" then return text, expected end
    if text:sub(-1) ~= "\n" then text = text .. "\n" end
    check(text:match("^<" .. tag .. "\n"), "FX chain text must start with the matching native chain block.")
    local stack = {}
    local ids, envelope_ids, old_envelope_ids = {}, {}, {}
    for guid in old_chain:gmatch("\n%s*EGUID%s+(%S+)") do old_envelope_ids[guid:upper()] = true end
    local parts = {}
    local count = 0
    for input_line in text:gmatch("([^\n]*)\n") do
        local line = input_line
        local parent = stack[#stack]
        local block = block_name(line)
        if block then
            check(not line:find("[%z\r]"), "Invalid FX chain block header.")
            local node = { kind = block }
            if #stack == 0 then
                check(#parts == 0 and block == tag, "FX chain text must contain exactly one chain block.")
                node.entries = expected.entries
            elseif effect_blocks[block] then
                check(parent.entries and not parent.pending, "An FX block must follow a complete entry in its chain.")
                count = count + 1
                check(count <= max_fx, "This replacement exceeds the FX chain size limit.")
                node.entries = block == "CONTAINER" and {} or nil
                local entry = { entries = node.entries or {} }
                parent.entries[#parent.entries + 1] = entry
                parent.pending = entry
            else
                check(parent.entries and chain_metadata_blocks[block],
                    "An unsupported nested block appears in the FX chain text.")
            end
            stack[#stack + 1] = node
            check(#stack <= max_depth + 2, "This replacement exceeds the FX chain nesting limit.")
        elseif line:match("^%s*>%s*$") then
            check(parent and not parent.pending, "FX chain text is unbalanced or missing an FX GUID.")
            stack[#stack] = nil
        else
            check(parent and not line:match("^%s*[<>]"), "FX chain text contains an invalid line.")
            local field = line:match("^%s*(%u[%u%d_]*)%s")
            if parent.entries then
                check(not invalid_track_fields[field], "A track-level field appears in the FX chain text.")
            end
            if field == "FXID" and parent.entries then
                local guid = common.guid(line:match("^%s*FXID%s+(%S+)%s*$"))
                check(parent.pending and not ids[guid], "FX chain text contains an unexpected or duplicate FX GUID.")
                ids[guid] = true
                if not old_tree.by_guid[guid] then guid = common.guid(reaper.genGuid()) end
                parent.pending.guid = guid
                parent.pending = nil
                line = "FXID " .. guid
            elseif field == "EGUID" and parent.kind == "PARMENV" then
                local guid = common.guid(line:match("^%s*EGUID%s+(%S+)%s*$"))
                check(not envelope_ids[guid], "FX chain text contains a duplicate envelope GUID.")
                envelope_ids[guid] = true
                if not old_envelope_ids[guid] then guid = common.guid(reaper.genGuid()) end
                line = "EGUID " .. guid
            end
        end
        parts[#parts + 1] = line
    end
    check(#stack == 0, "FX chain text has an unclosed block.")
    return table.concat(parts, "\n") .. "\n", expected
end

local function verify_chain_entries(actual, expected)
    check(#actual == #expected, "REAPER did not retain the replacement FX structure.")
    for i, effect in ipairs(expected) do
        check(actual[i].guid == effect.guid, "REAPER changed an FX GUID during chain replacement.")
        verify_chain_entries(actual[i].entries, effect.entries)
    end
end

function tools.get_track_fx_chain(project, args)
    local track = common.resolve(project, args.track_guid)
    local tag = chain_tags[args.chain]
    check(tag, "chain must be main or input.")
    check(not is_monitor(project, track, args.chain), "REAPER does not expose a native state block for monitoring FX.")
    local text = snapshot(track)
    local first, following = track_chain_range(text, tag)
    local chain_text = checked_text(text:sub(first, following - 1), max_chain_bytes, "native FX chain text", true)
    return { chain_text = chain_text }
end

function tools.replace_track_fx_chain(project, args)
    local track = common.resolve(project, args.track_guid)
    writable_chain(project, track, args.chain)
    local tag = chain_tags[args.chain]
    local tree = fx_tree(track, args.chain)
    local original = snapshot(track)
    local first, following = track_chain_range(original, tag)
    local replacement, expected = parse_replacement(args.chain_text, tag, tree, original:sub(first, following - 1))
    local text = original:sub(1, first - 1) .. replacement .. original:sub(following)
    check(#text < max_snapshot_bytes, "The replacement exceeds the native track state size limit.")
    if text == original then return { total = #tree.entries } end

    return common.edit(project, "MCP: Replace track FX chain", function()
        check(reaper.SetTrackStateChunk(track, text, false), "REAPER could not replace the FX chain.")
        local updated = fx_tree(track, args.chain)
        verify_chain_entries(updated.entries, expected.entries)
        return { total = #updated.entries }
    end, function() restore(track, original) end)
end

local mutations = {
    add_track_fx = true, delete_track_fx = true, transfer_track_fx = true,
    set_track_fx = true, set_track_fx_parameters = true, set_track_fx_config = true,
    set_track_fx_pin = true, replace_track_fx_chain = true,
}
for name, handler in pairs(tools) do
    if name ~= "resolve_fx" then
        tools[name] = function(project, args)
            common.check_revision(project, args.expected_revision, mutations[name])
            local result = handler(project, args)
            result.revision = common.project_revision(project)
            return result
        end
    end
end

return tools, installed_effect
