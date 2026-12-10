local json, check, common = ...
local tools = {}
local integer, finite = common.integer, common.finite
local max_string_bytes = 65536
local max_chunk_bytes = 256 * 1024
local max_track_page_bytes = 4 * 1024 * 1024 - 65536
local int_max = 2147483647
local uint_max = 0xffffffff

local function enumeration(...)
    local values = {}
    for _, value in ipairs({...}) do values[value] = true end
    return values
end

local function same_number(actual, expected)
    return actual == expected or math.abs(actual - expected) <= math.abs(expected) * 2e-7
end

local function same_value(actual, expected)
    if type(actual) == "number" and type(expected) == "number" and expected % 1 ~= 0 then
        return same_number(actual, expected)
    end
    return actual == expected
end

local function validate_number(value, spec, label)
    local lower, upper = spec[2], spec[3]
    local kind = spec[1]
    local valid
    if kind == "bool" then
        valid = value == 0 or value == 1
    elseif kind == "even" then
        valid = integer(value, lower, upper) and value % 2 == 0
    elseif kind == "int" then
        valid = integer(value, lower, upper)
    elseif kind == "enum" then
        valid = finite(value) and lower[value]
    else
        valid = finite(value) and value >= lower and value <= upper
    end
    check(valid, label .. " is outside its supported range.")
end

local function validate_string(value, maximum, label)
    check(type(value) == "string" and #value <= maximum and not value:find("\0", 1, true) and utf8.len(value),
        label .. " must be UTF-8 text of at most " .. maximum .. " bytes without NUL.")
end

local function valid_index(index, count, label)
    check(integer(index, 0, count - 1), label .. " is outside the available index range.")
end

local function is_master(project, track)
    return track == reaper.GetMasterTrack(project)
end

local function track_index(track)
    local index = reaper.GetMediaTrackInfo_Value(track, "IP_TRACKNUMBER")
    return index == -1 and -1 or index - 1
end

local function track_guid(track)
    return common.guid(reaper.GetTrackGUID(track))
end

local function numeric_track(track, key)
    local value = reaper.GetMediaTrackInfo_Value(track, key)
    check(finite(value), "REAPER could not read track property " .. key .. ".")
    return value
end

local function string_track(track, key, required)
    local ok, value = reaper.GetSetMediaTrackInfo_String(track, key, "", false)
    if required then check(ok, "REAPER could not read track property " .. key .. ".") end
    if ok then
        check(type(value) == "string" and #value <= max_string_bytes, "Track property " .. key .. " exceeds the string size limit.")
        return value
    end
end

local track_numbers = {
    B_MUTE = {"bool"}, B_PHASE = {"bool"}, B_SOLO_DEFEAT = {"bool"},
    I_SOLO = {"enum", enumeration(0, 1, 2, 5, 6), regular = true}, I_FXEN = {"bool"},
    I_RECARM = {"bool", regular = true}, I_RECINPUT = {"int", -1, 8191, regular = true},
    I_RECMODE = {"int", 0, 16, regular = true}, I_RECMODE_FLAGS = {"int", 0, 3, regular = true},
    I_RECMON = {"int", 0, 2, regular = true}, I_RECMONITEMS = {"bool", regular = true},
    B_AUTO_RECARM = {"bool", regular = true}, I_VUMODE = {"int", 0, 63},
    I_AUTOMODE = {"int", 0, 5}, I_NCHAN = {"even", 2, 128}, I_SELECTED = {"bool"},
    I_FOLDERCOMPACT = {"int", 0, 2, regular = true},
    I_MIDIHWOUT = {"int", -1, 1023, regular = true}, I_MIDIHWOUT_SLOT = {"int", -1, int_max, regular = true},
    I_MIDI_INPUT_CHANMAP = {"enum", enumeration(-1, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16), regular = true},
    I_MIDI_CTL_CHAN = {"int", -1, 16, regular = true}, I_MIDI_TRACKSEL_FLAG = {"int", 0, 7, regular = true},
    I_PERFFLAGS = {"int", 0, 3}, I_CUSTOMCOLOR = {"int", 0, 0x1ffffff},
    I_HEIGHTOVERRIDE = {"int", 0, 65535}, I_SPACER = {"bool", regular = true}, B_HEIGHTLOCK = {"bool"},
    D_VOL = {"number", 0, 1000}, D_PAN = {"number", -1, 1}, D_WIDTH = {"number", -1, 1},
    D_DUALPANL = {"number", -1, 1}, D_DUALPANR = {"number", -1, 1},
    I_PANMODE = {"enum", enumeration(-1, 0, 3, 5, 6)}, D_PANLAW = {"number", -1, 1000},
    I_PANLAW_FLAGS = {"int", 0, 3}, B_SHOWINMIXER = {"bool", regular = true}, B_SHOWINTCP = {"bool", regular = true},
    B_TCPPIN = {"bool"}, B_MAINSEND = {"bool", regular = true},
    C_MAINSEND_OFFS = {"int", 0, 127, regular = true}, C_MAINSEND_NCH = {"int", 0, 128, regular = true},
    I_FREEMODE = {"int", 0, 2, regular = true, structural = true},
    I_NUMFIXEDLANES = {"int", 0, 128, regular = true, structural = true},
    C_LANESCOLLAPSED = {"int", 0, 2, regular = true}, C_LANESETTINGS = {"int", 0, 63, regular = true},
    C_ALLLANESPLAY = {"int", 0, 1, regular = true, structural = true},
    C_BEATATTACHMODE = {"int", -1, 2, regular = true},
    F_MCP_FXSEND_SCALE = {"number", 0, 1}, F_MCP_FXPARM_SCALE = {"number", 0, 1},
    F_MCP_SENDRGN_SCALE = {"number", 0, 1}, F_TCP_FXPARM_SCALE = {"number", 0, 1},
    I_PLAY_OFFSET_FLAG = {"int", 0, 3, regular = true}, D_PLAY_OFFSET = {"number", -int_max, int_max, regular = true},
}
local numeric_read_only = enumeration("B_RECMON_IN_EFFECT", "IP_TRACKNUMBER", "I_WNDH", "I_TCPH", "I_TCPY",
    "I_TCPSCREENY", "I_MCPW", "I_MCPH", "I_MCPX", "I_MCPY", "I_MCPSCREENX", "I_FOLDERDEPTH", "I_FREEZECOUNT")
local ordinary_strings = enumeration("P_NAME", "P_ICON", "P_MCP_LAYOUT", "P_TCP_LAYOUT", "P_RAZOREDITS", "P_RAZOREDITS_EXT")

-- Ordered to set track pan mode and offset units before their specialized values.
local track_properties = {
    {"name", "P_NAME", "string", true}, {"color", "I_CUSTOMCOLOR"}, {"selected", "I_SELECTED", "bool"},
    {"mute", "B_MUTE", "bool"}, {"solo", "I_SOLO"}, {"volume", "D_VOL"}, {"pan", "D_PAN"}, {"width", "D_WIDTH"},
    {"pan_mode", "I_PANMODE"}, {"dual_pan_left", "D_DUALPANL"}, {"dual_pan_right", "D_DUALPANR"},
    {"phase", "B_PHASE", "bool"}, {"channels", "I_NCHAN"}, {"folder_compact", "I_FOLDERCOMPACT"},
    {"show_tcp", "B_SHOWINTCP", "bool"}, {"show_mcp", "B_SHOWINMIXER", "bool"},
    {"record_arm", "I_RECARM", "bool"}, {"record_input", "I_RECINPUT"}, {"record_mode", "I_RECMODE"},
    {"record_monitor", "I_RECMON"}, {"automation_mode", "I_AUTOMODE"}, {"main_send", "B_MAINSEND", "bool"},
    {"main_send_offset", "C_MAINSEND_OFFS"}, {"main_send_channels", "C_MAINSEND_NCH"}, {"fx_enabled", "I_FXEN", "bool"},
    {"height", "I_HEIGHTOVERRIDE"}, {"play_offset_flags", "I_PLAY_OFFSET_FLAG"}, {"play_offset", "D_PLAY_OFFSET"},
}
local track_fields = {}
for _, property in ipairs(track_properties) do track_fields[property[1]] = property end

local function master_visibility(field)
    local flags = reaper.GetMasterTrackVisibility()
    if field == "show_tcp" then return flags & 1 ~= 0 end
    return flags & 2 == 0
end

local function set_master_visibility(field, value)
    local tcp, mcp = master_visibility("show_tcp"), master_visibility("show_mcp")
    if field == "show_tcp" then tcp = value else mcp = value end
    reaper.SetMasterTrackVisibility((tcp and 1 or 0) | (mcp and 0 or 2))
end

local function visibility_field(field)
    return field == "show_tcp" or field == "show_mcp"
end

local function get_track_property(track, property, master, raw)
    local field, key, kind = table.unpack(property)
    if master and visibility_field(field) then return master_visibility(field) end
    if kind == "string" then
        local value = string_track(track, key, true)
        return raw and value or common.utf8_string(value)
    end
    local value = numeric_track(track, key)
    if kind == "bool" then return value ~= 0 end
    return value
end

local function property_available(property, master)
    local field, key, _, regular = table.unpack(property)
    return not master or visibility_field(field) or not (regular or track_numbers[key].regular)
end

local function validate_track_properties(value, master, optional)
    if value == nil and optional then return {} end
    check(json.is_object(value) and (optional or next(value)), "Expected a track properties object with values to set.")
    for field, argument in pairs(value) do
        local property = track_fields[field]
        check(property, "Unsupported track property " .. field .. ".")
        check(property_available(property, master), "Track property " .. field .. " is unavailable on the master track.")
        local key, kind = property[2], property[3]
        if kind == "string" then
            validate_string(argument, 1024, field)
        elseif kind == "bool" then
            check(type(argument) == "boolean", field .. " must be a boolean.")
        else
            validate_number(argument, track_numbers[key], field)
        end
    end
    return value
end

local function apply_track_properties(track, properties, master)
    for _, property in ipairs(track_properties) do
        local field, key, kind = table.unpack(property)
        local value = properties[field]
        if value ~= nil then
            local ok = true
            if master and visibility_field(field) then
                set_master_visibility(field, value)
            elseif kind == "string" then
                ok = reaper.GetSetMediaTrackInfo_String(track, key, value, true)
            else
                local written = value
                if kind == "bool" then written = value and 1 or 0 end
                ok = reaper.SetMediaTrackInfo_Value(track, key, written)
            end
            check(ok, "REAPER could not set track property " .. field .. ".")
        end
    end
    for field, expected in pairs(properties) do
        local actual = get_track_property(track, track_fields[field], master, true)
        check(same_value(actual, expected), "REAPER did not retain track property " .. field .. ".")
    end
end

local function track_summary(project, track)
    local master = is_master(project, track)
    local _, name = reaper.GetTrackName(track)
    check(type(name) == "string" and #name <= max_string_bytes, "REAPER could not read a bounded track name.")
    return {
        track_guid = track_guid(track), name = common.utf8_string(name), index = track_index(track),
        is_master = master, folder_depth = master and 0 or reaper.GetTrackDepth(track),
        folder_delta = master and 0 or numeric_track(track, "I_FOLDERDEPTH"), selected = reaper.IsTrackSelected(track),
    }
end

local function track_detail(project, track)
    local detail, properties = track_summary(project, track), {}
    for _, property in ipairs(track_properties) do
        if property_available(property, detail.is_master) then
            properties[property[1]] = get_track_property(track, property, detail.is_master, false)
        end
    end
    detail.properties = properties
    return detail
end

function tools.list_tracks(project, args)
    local offset, limit = common.pagination(args)
    local include_master = args.include_master
    check(include_master == nil or type(include_master) == "boolean", "include_master must be a boolean.")
    local first = include_master and -1 or 0
    local count = reaper.CountTracks(project)
    local tracks, size = json.array(), 0
    for index = first + offset, math.min(count - 1, first + offset + limit - 1) do
        local track = index == -1 and reaper.GetMasterTrack(project) or reaper.GetTrack(project, index)
        local row = track_summary(project, track)
        size = size + #json.encode(row) + 1
        check(size <= max_track_page_bytes, "This track page exceeds the response limit. Use a smaller limit.")
        tracks[#tracks + 1] = row
    end
    return {tracks = tracks, total = count - first}
end

function tools.get_track(project, args)
    return {track = track_detail(project, common.resolve(project, args.track_guid))}
end

function tools.set_track(project, args)
    local track = common.resolve(project, args.track_guid)
    local master = is_master(project, track)
    local props = validate_track_properties(args.properties, master)
    local prior = {}
    for field in pairs(props) do prior[field] = get_track_property(track, track_fields[field], master, true) end
    return common.edit(project, "MCP: Edit track", function()
        apply_track_properties(track, props, master)
        return {track = track_detail(project, track)}
    end, function() apply_track_properties(track, prior, master) end)
end

local function property_spec(track, master, key, kind, write)
    check(type(key) == "string" and #key <= 128 and #key > 0 and not key:find("[%z\r\n]"), "Invalid track property key.")
    check(kind == "number" or kind == "string", "kind must be number or string.")
    if kind == "number" then
        local lane = tonumber(key:match("^C_LANEPLAYS:(%d+)$"))
        local spec = track_numbers[key]
        if lane then
            valid_index(lane, numeric_track(track, "I_NUMFIXEDLANES"), "Fixed lane")
            spec = {"int", 0, 2, regular = true, structural = true}
        end
        check(spec or (not write and numeric_read_only[key]), "Unsupported or read-only numeric track property " .. key .. ".")
        check(not (master and spec and spec.regular), "This numeric property is unavailable on the master track.")
        return spec
    end
    local lane = tonumber(key:match("^P_LANENAME:(%d+)$"))
    if lane then valid_index(lane, numeric_track(track, "I_NUMFIXEDLANES"), "Fixed lane") end
    local ext = key:match("^P_EXT:[%w_.%-:]+$")
    local ui = key:match("^P_UI_RECT:[%w_.%-]+$")
    check(ordinary_strings[key] or lane or ext or (not write and (ui or key == "GUID")),
        "Unsupported or read-only string track property " .. key .. ".")
    check(not (master and (key == "P_NAME" or lane or key:match("^P_RAZOREDITS"))),
        "This string property is unavailable on the master track.")
end

function tools.get_track_property(project, args)
    local track = common.resolve(project, args.track_guid)
    local key, kind = args.key, args.kind
    property_spec(track, is_master(project, track), key, kind, false)
    if kind == "number" then return {value = numeric_track(track, key)} end
    local value = string_track(track, key, true)
    return {value = common.utf8_string(value)}
end

function tools.set_track_property(project, args)
    local track = common.resolve(project, args.track_guid)
    local key, kind, value = args.key, args.kind, args.value
    local spec = property_spec(track, is_master(project, track), key, kind, true)
    local get, set, original
    if kind == "number" then
        validate_number(value, spec, key)
        get = function() return numeric_track(track, key) end
        set = function(next_value) return reaper.SetMediaTrackInfo_Value(track, key, next_value) end
    else
        validate_string(value, key == "P_NAME" and 1024 or max_string_bytes, key)
        get = function() return string_track(track, key, not key:match("^P_EXT:")) or "" end
        set = function(next_value) return reaper.GetSetMediaTrackInfo_String(track, key, next_value, true) end
    end
    original = get()
    local function write(next_value)
        check(set(next_value), "REAPER could not set track property " .. key .. ".")
        if key == "I_FREEMODE" then reaper.UpdateTimeline() end
        local after = get()
        -- Selecting one lane in a one-lane track can come back as 'play exclusively'.
        check(same_value(after, next_value) or (key:match("^C_LANEPLAYS:") and next_value == 2 and after == 1
            and numeric_track(track, "I_NUMFIXEDLANES") == 1), "REAPER did not retain track property " .. key .. ".")
        return after
    end
    local rollback
    if not spec or not spec.structural then rollback = function() write(original) end end
    return common.edit(project, "MCP: Edit native track property", function()
        local actual = write(value)
        return {value = kind == "string" and common.utf8_string(actual) or actual}
    end, rollback, function()
        local restored = common.resolve(project, args.track_guid)
        check(numeric_track(restored, key) == original, "REAPER did not restore the original track property.")
    end)
end

local function track_rows(project)
    local rows, depth = {}, 0
    for index = 0, reaper.CountTracks(project) - 1 do
        local track = reaper.GetTrack(project, index)
        local delta = numeric_track(track, "I_FOLDERDEPTH")
        rows[#rows + 1] = {track = track, guid = track_guid(track), depth = depth, delta = delta,
            selected = reaper.IsTrackSelected(track)}
        depth = depth + delta
    end
    return rows
end

local function well_formed_folders(rows, delta_for)
    local depth = 0
    for index, row in ipairs(rows) do
        local delta = delta_for(index, row)
        check(integer(delta, -depth, 1), "Track folder structure has a closing marker without a matching parent.")
        depth = depth + delta
    end
    check(depth == 0, "Track folder structure must close all open folders.")
end

local function stored_delta(_, row) return row.delta end

local function verify_track_rows(project, rows)
    check(reaper.CountTracks(project) == #rows, "REAPER did not retain the expected track count.")
    for index, row in ipairs(rows) do
        local track = reaper.GetTrack(project, index - 1)
        check(track_guid(track) == row.guid, "REAPER changed the expected track order.")
    end
end

local function write_folder_deltas(project, rows, delta_for)
    verify_track_rows(project, rows)
    for index, row in ipairs(rows) do
        local track = reaper.GetTrack(project, index - 1)
        local delta = delta_for(index, row)
        if numeric_track(track, "I_FOLDERDEPTH") ~= delta then
            check(reaper.SetMediaTrackInfo_Value(track, "I_FOLDERDEPTH", delta), "REAPER could not update a folder marker.")
        end
    end
    for index, row in ipairs(rows) do
        local track = reaper.GetTrack(project, index - 1)
        check(numeric_track(track, "I_FOLDERDEPTH") == delta_for(index, row), "REAPER did not retain a folder marker.")
    end
end

local function delta_from_depths(rows, index, row)
    local next_row = rows[index + 1]
    return (next_row and next_row.depth or 0) - row.depth
end

local function assert_folders(project, rows)
    verify_track_rows(project, rows)
    for index, row in ipairs(rows) do
        check(numeric_track(reaper.GetTrack(project, index - 1), "I_FOLDERDEPTH") == row.delta,
            "REAPER did not restore the original folder markers.")
    end
end

local function select_tracks(project, tracks, master_selected)
    local master = reaper.GetMasterTrack(project)
    if reaper.IsTrackSelected(master) ~= master_selected then reaper.SetTrackSelected(master, master_selected) end
    for index = 0, reaper.CountTracks(project) - 1 do
        local track = reaper.GetTrack(project, index)
        local selected = tracks[track_guid(track)] == true
        if reaper.IsTrackSelected(track) ~= selected then reaper.SetTrackSelected(track, selected) end
        check(reaper.IsTrackSelected(track) == selected, "REAPER could not retain track selection.")
    end
    check(reaper.IsTrackSelected(master) == master_selected, "REAPER could not retain master track selection.")
end

local function selection(rows)
    local tracks = {}
    for _, row in ipairs(rows) do tracks[row.guid] = row.selected end
    return tracks
end

local function check_regular(project, track)
    check(not is_master(project, track), "This operation requires a regular track.")
end

function tools.create_track(project, args)
    local rows = track_rows(project)
    local index = args.index
    if index == nil then index = #rows end
    check(integer(index, 0, #rows), "Track creation index is outside the available insertion range.")
    local props = validate_track_properties(args.properties, false, true)
    local master_selected = reaper.IsTrackSelected(reaper.GetMasterTrack(project))
    local created
    return common.edit(project, "MCP: Create track", function()
        if reaper.InsertTrackInProject then reaper.InsertTrackInProject(project, index, 0)
        else reaper.InsertTrackAtIndex(index, false) end
        check(reaper.CountTracks(project) == #rows + 1, "REAPER could not insert a track.")
        created = reaper.GetTrack(project, index)
        check(created and track_index(created) == index, "REAPER did not return the new track at the requested index.")
        apply_track_properties(created, props, false)
        for old_index, row in ipairs(rows) do
            local actual_index = old_index - 1
            if actual_index >= index then actual_index = actual_index + 1 end
            local actual = reaper.GetTrack(project, actual_index)
            check(track_guid(actual) == row.guid and numeric_track(actual, "I_FOLDERDEPTH") == row.delta,
                "REAPER changed unrelated track order or folder markers during insertion.")
        end
        return {track = track_detail(project, created)}
    end, function()
        if created then reaper.DeleteTrack(created) end
        write_folder_deltas(project, rows, stored_delta)
        select_tracks(project, selection(rows), master_selected)
    end)
end

function tools.set_track_folder_structure(project, args)
    local entries = args.tracks
    check(json.is_array(entries) and #entries >= 1 and #entries <= 256, "Expected 1–256 track folder changes.")
    local rows = track_rows(project)
    local changes = {}
    for _, entry in ipairs(entries) do
        check(json.is_object(entry), "Expected a track folder change object.")
        local track, guid = common.resolve(project, entry.track_guid)
        check_regular(project, track)
        check(changes[guid] == nil, "A track can only appear once in a folder change.")
        check(integer(entry.folder_delta, -int_max, 1), "Invalid track folder delta.")
        changes[guid] = entry.folder_delta
    end
    local function desired_delta(_, row) return changes[row.guid] or row.delta end
    well_formed_folders(rows, desired_delta)
    return common.edit(project, "MCP: Edit track folders", function()
        write_folder_deltas(project, rows, desired_delta)
        return {}
    end, function() write_folder_deltas(project, rows, stored_delta) end)
end

local function subtree_end(rows, first)
    local final = first
    local depth = rows[first].depth
    while rows[final + 1] and rows[final + 1].depth > depth do final = final + 1 end
    return final
end

function tools.move_track(project, args)
    local track = common.resolve(project, args.track_guid)
    check_regular(project, track)
    local rows = track_rows(project)
    well_formed_folders(rows, stored_delta)
    local first = track_index(track) + 1
    local final = subtree_end(rows, first)
    local count = final - first + 1
    local index = args.index
    check(integer(index, 0, #rows - count), "Track move index cannot fit the track and its folder descendants.")
    if index == first - 1 then return {track = track_detail(project, track)} end

    local reordered, moving = {}, {}
    for row_index, row in ipairs(rows) do
        if row_index >= first and row_index <= final then
            moving[row.guid] = true
        else
            reordered[#reordered + 1] = row
        end
    end
    local target = reordered[index + 1]
    local depth_shift = (target and target.depth or 0) - rows[first].depth
    for row_index = final, first, -1 do
        local row = rows[row_index]
        table.insert(reordered, index + 1, {guid = row.guid, depth = row.depth + depth_shift})
    end
    local function desired_delta(i, row) return delta_from_depths(reordered, i, row) end
    well_formed_folders(reordered, desired_delta)
    local master_selected = reaper.IsTrackSelected(reaper.GetMasterTrack(project))
    local initially_selected = selection(rows)
    return common.edit(project, "MCP: Move track", function()
        select_tracks(project, moving, false)
        local before = index < first - 1 and index or index + count
        check(reaper.ReorderSelectedTracks(before, 0), "REAPER could not reorder the requested track.")
        write_folder_deltas(project, reordered, desired_delta)
        select_tracks(project, initially_selected, master_selected)
        return {track = track_detail(project, track)}
    end, nil, function()
        assert_folders(project, rows)
        select_tracks(project, initially_selected, master_selected)
    end)
end

function tools.delete_track(project, args)
    local track, guid = common.resolve(project, args.track_guid)
    check_regular(project, track)
    local rows = track_rows(project)
    well_formed_folders(rows, stored_delta)
    local first = track_index(track) + 1
    local final = subtree_end(rows, first)
    local remaining = {}
    for index, row in ipairs(rows) do
        if index ~= first then
            local depth = row.depth
            if index > first and index <= final then depth = depth - 1 end
            remaining[#remaining + 1] = {guid = row.guid, depth = depth}
        end
    end
    local function desired_delta(i, row) return delta_from_depths(remaining, i, row) end
    well_formed_folders(remaining, desired_delta)
    local master_selected = reaper.IsTrackSelected(reaper.GetMasterTrack(project))
    local initially_selected = selection(rows)
    return common.edit(project, "MCP: Delete track", function()
        reaper.DeleteTrack(track)
        write_folder_deltas(project, remaining, desired_delta)
        return {track_guid = guid}
    end, nil, function()
        assert_folders(project, rows)
        select_tracks(project, initially_selected, master_selected)
    end)
end

local group_names = {
    "MEDIA_EDIT_LEAD", "MEDIA_EDIT_FOLLOW", "VOLUME_LEAD", "VOLUME_FOLLOW", "VOLUME_VCA_LEAD", "VOLUME_VCA_FOLLOW",
    "PAN_LEAD", "PAN_FOLLOW", "WIDTH_LEAD", "WIDTH_FOLLOW", "MUTE_LEAD", "MUTE_FOLLOW", "SOLO_LEAD", "SOLO_FOLLOW",
    "RECARM_LEAD", "RECARM_FOLLOW", "POLARITY_LEAD", "POLARITY_FOLLOW", "AUTOMODE_LEAD", "AUTOMODE_FOLLOW",
    "VOLUME_REVERSE", "PAN_REVERSE", "WIDTH_REVERSE", "NO_LEAD_WHEN_FOLLOW", "VOLUME_VCA_FOLLOW_ISPREFX",
}
local supported_groups = enumeration(table.unpack(group_names))

local function group_membership(track, group)
    return {group = group, low = reaper.GetSetTrackGroupMembership(track, group, 0, 0) & uint_max,
        high = reaper.GetSetTrackGroupMembershipHigh(track, group, 0, 0) & uint_max}
end

function tools.list_track_groups(project, args)
    local track = common.resolve(project, args.track_guid)
    local groups = json.array()
    for _, group in ipairs(group_names) do groups[#groups + 1] = group_membership(track, group) end
    return {groups = groups}
end

function tools.set_track_group(project, args)
    local track = common.resolve(project, args.track_guid)
    local name, low, high = args.group, args.low, args.high
    check(supported_groups[name], "Unknown track grouping membership type.")
    check(integer(low, 0, uint_max) and integer(high, 0, uint_max), "Track group masks must be unsigned 32-bit integers.")
    local original = group_membership(track, name)
    local function write(next_low, next_high)
        reaper.GetSetTrackGroupMembership(track, name, uint_max, next_low)
        reaper.GetSetTrackGroupMembershipHigh(track, name, uint_max, next_high)
        local actual = group_membership(track, name)
        check(actual.low == next_low and actual.high == next_high, "REAPER did not retain the requested track group masks.")
        return actual
    end
    return common.edit(project, "MCP: Edit track grouping", function()
        return {group = write(low, high)}
    end, function() write(original.low, original.high) end)
end

local route_categories = {send = 0, receive = -1, hardware = 1}
local route_properties = {
    volume = {"D_VOL", "number", 0, 1000}, pan = {"D_PAN", "number", -1, 1},
    mute = {"B_MUTE", "bool"}, phase = {"B_PHASE", "bool"}, mono = {"B_MONO", "bool"},
    mode = {"I_SENDMODE", "enum", enumeration(0, 1, 2, 3, 8)},
    source_channels = {"I_SRCCHAN", "int", -1, int_max}, destination_channels = {"I_DSTCHAN", "int", 0, int_max},
    midi_flags = {"I_MIDIFLAGS", "int", 0, uint_max}, pan_law = {"D_PANLAW", "number", -1, 1000},
    automation_mode = {"I_AUTOMODE", "int", -1, 5}, slot_hint = {"I_SLOT_HINT", "int", -1, int_max},
}

local function route_category(category)
    local native = route_categories[category]
    check(native ~= nil, "category must be send, receive, or hardware.")
    return native
end

local function validate_route_properties(value, category, optional)
    if value == nil and optional then return {} end
    check(json.is_object(value) and next(value), "Expected a route properties object with values to set.")
    for key, argument in pairs(value) do
        local property = route_properties[key]
        check(property, "Unsupported route property " .. key .. ".")
        if property[2] == "bool" then
            check(type(argument) == "boolean", key .. " must be a boolean.")
        else
            validate_number(argument, {property[2], property[3], property[4]}, key)
        end
    end
    check(category ~= 1 or value.mode ~= 8, "Pre-receive mode is unavailable on hardware outputs.")
    return value
end

local function get_route(track, category, index)
    local properties = {}
    for name, spec in pairs(route_properties) do
        local value = reaper.GetTrackSendInfo_Value(track, category, index, spec[1])
        check(finite(value), "REAPER could not read route property " .. name .. ".")
        if spec[2] == "bool" then value = value ~= 0 end
        if name == "midi_flags" then value = value & uint_max end
        properties[name] = value
    end
    local source, destination = track, nil
    if category ~= 1 then
        source = reaper.GetTrackSendInfo_Value(track, category, index, "P_SRCTRACK")
        destination = reaper.GetTrackSendInfo_Value(track, category, index, "P_DESTTRACK")
        check(source and destination, "REAPER could not resolve the route endpoints.")
    end
    return {
        index = index, category = category == 0 and "send" or (category == -1 and "receive" or "hardware"),
        source_track_guid = track_guid(source), destination_track_guid = destination and track_guid(destination),
        properties = properties,
    }
end

local function apply_route_properties(track, category, index, properties)
    for field, value in pairs(properties) do
        local native = value
        if type(value) == "boolean" then native = value and 1 or 0 end
        if field == "midi_flags" and native > int_max then native = native - (uint_max + 1) end
        check(reaper.SetTrackSendInfo_Value(track, category, index, route_properties[field][1], native),
            "REAPER could not set route property " .. field .. ".")
    end
    local after = get_route(track, category, index)
    for field, expected in pairs(properties) do
        local value = after.properties[field]
        check(same_value(value, expected) or (field == "mode" and expected == 2 and value == 3),
            "REAPER did not retain route property " .. field .. ".")
    end
    return after
end

function tools.list_track_routes(project, args)
    local track = common.resolve(project, args.track_guid)
    local category = route_category(args.category)
    local offset, limit = common.pagination(args)
    local total = reaper.GetTrackNumSends(track, category)
    local routes = json.array()
    for index = offset, math.min(total - 1, offset + limit - 1) do
        routes[#routes + 1] = get_route(track, category, index)
    end
    return {routes = routes, total = total}
end

function tools.create_track_route(project, args)
    local track, guid = common.resolve(project, args.track_guid)
    local category = route_category(args.category)
    check(category ~= -1, "Create receives by adding a send from the source track.")
    local destination, destination_guid
    if category == 0 then
        destination, destination_guid = common.resolve(project, args.destination_track_guid)
        check(destination ~= track, "A track route requires different source and destination tracks.")
    else
        check(args.destination_track_guid == nil, "Hardware outputs do not have a destination track GUID.")
    end
    local properties = validate_route_properties(args.properties, category, true)
    local prior_count = reaper.GetTrackNumSends(track, category)
    local index
    return common.edit(project, "MCP: Create track route", function()
        index = reaper.CreateTrackSend(track, destination)
        check(integer(index, 0, prior_count) and reaper.GetTrackNumSends(track, category) == prior_count + 1,
            "REAPER could not add the requested track route.")
        local route = apply_route_properties(track, category, index, properties)
        check(route.source_track_guid == guid and route.destination_track_guid == destination_guid,
            "REAPER did not create the route between the requested endpoints.")
        return {route = route}
    end, function()
        if index and index >= 0 then
            check(reaper.RemoveTrackSend(track, category, index), "REAPER could not remove the incomplete route.")
        end
        check(reaper.GetTrackNumSends(track, category) == prior_count, "REAPER did not restore the original route count.")
    end)
end

function tools.set_track_route(project, args)
    local track = common.resolve(project, args.track_guid)
    local category = route_category(args.category)
    local index = args.index
    valid_index(index, reaper.GetTrackNumSends(track, category), "Route index")
    local properties = validate_route_properties(args.properties, category)
    local before = get_route(track, category, index)
    local original = {}
    for name in pairs(properties) do original[name] = before.properties[name] end
    return common.edit(project, "MCP: Edit track route", function()
        return {route = apply_route_properties(track, category, index, properties)}
    end, function() apply_route_properties(track, category, index, original) end)
end

function tools.delete_track_route(project, args)
    local track, guid = common.resolve(project, args.track_guid)
    local category = route_category(args.category)
    local count, index = reaper.GetTrackNumSends(track, category), args.index
    valid_index(index, count, "Route index")
    local before = get_route(track, category, index)
    return common.edit(project, "MCP: Delete track route", function()
        check(reaper.RemoveTrackSend(track, category, index) and reaper.GetTrackNumSends(track, category) == count - 1,
            "REAPER could not delete the requested track route.")
        return {}
    end, nil, function()
        local original = common.resolve(project, guid)
        check(reaper.GetTrackNumSends(original, category) == count, "REAPER did not restore the original route count.")
        local route = get_route(original, category, index)
        check(route.source_track_guid == before.source_track_guid and route.destination_track_guid == before.destination_track_guid,
            "REAPER did not restore the original track route endpoints.")
        for field, value in pairs(before.properties) do
            check(route.properties[field] == value, "REAPER did not restore route property " .. field .. ".")
        end
    end)
end

local function track_chunk(track)
    local ok, chunk = reaper.GetTrackStateChunk(track, "", false)
    check(ok and type(chunk) == "string" and #chunk > 0, "REAPER could not read the track state chunk.")
    check(#chunk <= max_chunk_bytes, "The track state exceeds the 262144-byte chunk limit.")
    return chunk
end

local function identities()
    return {items = {}, takes = {}, effects = {}, envelopes = {}}
end

local function record_identity(found, guid, label)
    check(not found[guid], "The track state contains a duplicate " .. label .. " GUID.")
    found[guid] = true
end

local function chunk_scope(name, parent)
    if not parent then return "track" end
    local scope = parent.scope
    if scope == "track" then
        if name == "ITEM" then return "item" end
        if name == "FXCHAIN" or name == "FXCHAIN_REC" then return "effects" end
    elseif scope == "item" or scope == "take" then
        if name == "TAKE" and scope == "item" then return "take" end
        if name == "TAKEFX" then return "effects" end
    elseif scope == "effects" then
        if name == "CONTAINER" then return "effects" end
        if name == "PARMENV" then return "envelope" end
    end
    if (scope == "track" or scope == "item" or scope == "take") and name:match("^[A-Z]+ENV[%dA-Z]*$") then
        return "envelope"
    end
    return "opaque"
end

local function chunk_identity(found, frame, keyword, value)
    local scope = frame.scope
    if scope == "item" and keyword == "IGUID" then
        check(not frame.has_item_guid, "A media item contains multiple IGUID fields.")
        frame.has_item_guid = true
        local guid = common.guid(value)
        check(not found.takes[guid], "An item and take in the track state share a GUID.")
        record_identity(found.items, guid, "item")
    elseif (scope == "item" or scope == "take") and keyword == "GUID" then
        check(not frame.has_take_guid, "A take contains multiple GUID fields.")
        frame.has_take_guid = true
        local guid = common.guid(value)
        check(not found.items[guid], "An item and take in the track state share a GUID.")
        record_identity(found.takes, guid, "take")
    elseif scope == "item" and keyword == "TAKE" then
        frame.has_take_guid = false
    elseif scope == "effects" and keyword == "FXID" then
        record_identity(found.effects, common.guid(value), "FX")
    elseif scope == "envelope" and keyword == "EGUID" then
        check(not frame.has_envelope_guid, "An envelope contains multiple EGUID fields.")
        frame.has_envelope_guid = true
        record_identity(found.envelopes, common.guid(value), "envelope")
    end
end

local function chunk_structure(chunk, found)
    check(not chunk:find("\0", 1, true), "Track state chunks cannot contain NUL bytes.")
    local stack = {}
    local root, guid, folder_delta
    for raw_line in (chunk .. "\n"):gmatch("([^\n]*)\n") do
        local line = raw_line:match("^%s*(.-)%s*$")
        local depth = #stack
        if line:sub(1, 1) == "<" then
            local name = line:match("^<([%w_]+)")
            check(name and depth < 128, "Invalid track state chunk nesting.")
            if depth == 0 then
                check(not root and (name == "TRACK" or name == "MASTERTRACK"), "Expected exactly one native track state block.")
                root = line
            end
            stack[depth + 1] = {scope = chunk_scope(name, stack[depth])}
        elseif line == ">" then
            check(depth > 0, "Invalid track state chunk closing marker.")
            stack[depth] = nil
        elseif line ~= "" then
            check(depth > 0, "Unexpected data outside the track state block.")
            local keyword, tail = line:match("^(%S+)%s*(.*)$")
            if depth == 1 then
                if keyword == "TRACKID" then
                    check(not guid, "Track state chunk contains multiple TRACKID fields.")
                    guid = common.guid(tail)
                elseif keyword == "ISBUS" then
                    check(folder_delta == nil, "Track state chunk contains multiple ISBUS fields.")
                    folder_delta = tonumber(tail:match("^[01]%s+(%-?%d+)$"))
                    check(integer(folder_delta, -int_max, 1), "Invalid native track folder delta.")
                end
            end
            if found then chunk_identity(found, stack[depth], keyword, tail) end
        end
    end
    check(root and #stack == 0 and guid and folder_delta ~= nil, "Track state chunk needs a complete header, TRACKID and ISBUS fields.")
    return root, guid, folder_delta
end

local function visit_item_identity(item, visit)
    local ok, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
    check(ok, "REAPER could not read a media item GUID.")
    visit("items", common.guid(guid), "item")
    for index = 0, reaper.CountTakes(item) - 1 do
        local take = reaper.GetTake(item, index)
        if take then
            local take_ok, take_guid = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
            check(take_ok, "REAPER could not read a take GUID.")
            visit("takes", common.guid(take_guid), "take")
        end
    end
end

local function check_external_identities(project, track, incoming)
    if not next(incoming.items) and not next(incoming.takes) then return end
    for index = 0, reaper.CountMediaItems(project) - 1 do
        local item = reaper.GetMediaItem(project, index)
        if reaper.GetMediaItemTrack(item) ~= track then
            visit_item_identity(item, function(_, guid, label)
                check(not incoming.items[guid] and not incoming.takes[guid],
                    "A replacement item or take GUID already belongs to an existing " .. label .. " on another track.")
            end)
        end
    end
end

local function verify_item_identities(track, expected)
    local actual = identities()
    for index = 0, reaper.CountTrackMediaItems(track) - 1 do
        local item = reaper.GetTrackMediaItem(track, index)
        visit_item_identity(item, function(kind, guid, label)
            check(expected[kind][guid], "REAPER returned an unexpected " .. label .. " GUID after loading track state.")
            record_identity(actual[kind], guid, label)
        end)
    end
    for _, kind in ipairs({"items", "takes"}) do
        for guid in pairs(expected[kind]) do
            check(actual[kind][guid], "REAPER did not retain a requested " .. kind .. " identity.")
        end
    end
end

local function canonical_chunk(chunk)
    chunk = chunk:gsub("\r\n", "\n"):gsub("\n[ \t]+", "\n")
    -- REAPER can materialize the default lane recording metadata on load and on Undo.
    return (chunk:gsub("\nLANEREC %-1 %-1 %-1 0\n", "\n"):gsub("[ \t\r\n]+$", ""))
end

function tools.get_track_state_chunk(project, args)
    local track, guid = common.resolve(project, args.track_guid)
    local chunk = track_chunk(track)
    return {track_guid = guid, data_hex = (chunk:gsub(".", function(byte) return string.format("%02x", byte:byte()) end)), byte_count = #chunk}
end

function tools.set_track_state_chunk(project, args)
    local track, guid = common.resolve(project, args.track_guid)
    local hex = args.data_hex
    check(type(hex) == "string" and #hex >= 2 and #hex <= max_chunk_bytes * 2 and #hex % 2 == 0 and not hex:find("[^%x]"),
        "Expected a hexadecimal track state chunk of at most 262144 decoded bytes.")
    local replacement = hex:gsub("..", function(byte) return string.char(tonumber(byte, 16)) end)
    local original = track_chunk(track)
    local root, original_guid, original_delta = chunk_structure(original)
    local incoming = identities()
    local new_root, new_guid, new_delta = chunk_structure(replacement, incoming)
    check(new_root == root and new_guid == guid and original_guid == guid and new_delta == original_delta,
        "A track chunk replacement must preserve track kind, GUID and folder delta.")
    check_external_identities(project, track, incoming)
    if original == replacement then return {track_guid = guid, byte_count = #original} end
    local original_state = canonical_chunk(original)
    local expected_state = canonical_chunk(replacement)
    return common.edit(project, "MCP: Replace track state", function()
        check(reaper.SetTrackStateChunk(track, replacement, false), "REAPER could not write the track state chunk.")
        local after = track_chunk(track)
        check(track_guid(track) == guid and canonical_chunk(after) == expected_state,
            "REAPER did not retain the requested track state chunk.")
        verify_item_identities(track, incoming)
        return {track_guid = guid, byte_count = #after}
    end, function()
        local restored = common.resolve(project, guid)
        if canonical_chunk(track_chunk(restored)) ~= original_state then
            check(reaper.SetTrackStateChunk(restored, original, false), "REAPER could not reload the original track state.")
        end
        check(canonical_chunk(track_chunk(restored)) == original_state, "REAPER did not restore the original track state.")
    end)
end

local handlers = {}
for name, tool in pairs(tools) do
    local mutates = not (name:match("^get_") or name:match("^list_"))
    handlers[name] = function(project, args)
        common.check_revision(project, args.expected_revision, mutates)
        local result = tool(project, args)
        result.revision = common.project_revision(project)
        return result
    end
end
return handlers
