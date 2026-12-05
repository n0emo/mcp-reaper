local json, check, common = ...
local tools = {}
local item = {}
local max_seconds = 1000000000
local max_chunk = 4 * 1024 * 1024

function item.text(value, maximum, label, empty)
    check(type(value) == "string" and (empty or #value > 0) and #value <= maximum
        and not value:find("\0", 1, true) and utf8.len(value), "Invalid " .. label .. ".")
    return value
end

function item.number(value, minimum, maximum, label)
    check(common.finite(value) and value >= minimum and value <= maximum, "Invalid " .. label .. ".")
    return value
end

function item.guid(object)
    local ok, guid = reaper.GetSetMediaItemInfo_String(object, "GUID", "", false)
    check(ok, "REAPER could not read the item GUID.")
    return common.guid(guid)
end

function item.take_guid(take)
    local ok, guid = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
    check(ok, "REAPER could not read the take GUID.")
    return common.guid(guid)
end

function item.resolve(project, guid)
    local found
    local expected = common.guid(guid)
    for index = 0, reaper.CountMediaItems(project) - 1 do
        local candidate = reaper.GetMediaItem(project, index)
        if item.guid(candidate) == expected then
            check(not found, "Item GUID is ambiguous in the project.")
            found = candidate
        end
    end
    check(found, "Item GUID was not found in the project.")
    return found
end

function item.resolve_take(project, guid)
    local found, owner
    local expected = common.guid(guid)
    for index = 0, reaper.CountMediaItems(project) - 1 do
        local object = reaper.GetMediaItem(project, index)
        for take_index = 0, reaper.CountTakes(object) - 1 do
            local candidate = reaper.GetTake(object, take_index)
            if candidate and item.take_guid(candidate) == expected then
                check(not found, "Take GUID is ambiguous in the project.")
                found, owner = candidate, object
            end
        end
    end
    check(found, "Take GUID was not found in the project.")
    return found, owner
end

function item.track(project, guid)
    local track = common.resolve(project, guid)
    check(track ~= reaper.GetMasterTrack(project), "The master track cannot hold media items.")
    return track
end

function item.snapshot(object)
    local ok, chunk = reaper.GetItemStateChunk(object, "", false)
    check(ok and #chunk <= max_chunk and chunk:match(">[%s]*$"), "REAPER could not snapshot the item within the state size limit.")
    return chunk
end

function item.edit(project, description, object, operation, second)
    local original = item.snapshot(object)
    local original_track = reaper.GetMediaItemTrack(object)
    local other = second and second ~= object and item.snapshot(second)
    return common.edit(project, description, operation, function()
        if reaper.GetMediaItemTrack(object) ~= original_track then
            check(reaper.MoveMediaItemToTrack(object, original_track), "Could not restore the item's track.")
        end
        check(reaper.SetItemStateChunk(object, original, false), "Could not restore the original item state.")
        if other then
            check(reaper.SetItemStateChunk(second, other, false), "Could not restore the other item state.")
        end
    end)
end

local item_properties = {
    position_seconds = {"D_POSITION", 0, max_seconds},
    length_seconds = {"D_LENGTH", 0.000000001, max_seconds},
    snap_offset_seconds = {"D_SNAPOFFSET", 0, max_seconds},
    fade_in_seconds = {"D_FADEINLEN", 0, max_seconds},
    fade_out_seconds = {"D_FADEOUTLEN", 0, max_seconds},
    fade_in_shape = {"C_FADEINSHAPE", 0, 6, "integer"},
    fade_out_shape = {"C_FADEOUTSHAPE", 0, 6, "integer"},
    volume = {"D_VOL", 0, 16},
    group_id = {"I_GROUPID", 0, 2147483647, "integer"},
    color_native = {"I_CUSTOMCOLOR", 0, 0x1ffffff, "integer"},
    muted = {"B_MUTE", nil, nil, "boolean"},
    selected = {"B_UISEL", nil, nil, "boolean"},
    loop_source = {"B_LOOPSRC", nil, nil, "boolean"},
    all_takes_play = {"B_ALLTAKESPLAY", nil, nil, "boolean"},
}

local take_properties = {
    source_offset_seconds = {"D_STARTOFFS", -max_seconds, max_seconds},
    volume = {"D_VOL", 0, 16},
    pan = {"D_PAN", -1, 1},
    play_rate = {"D_PLAYRATE", 0.001, 1000},
    pitch_semitones = {"D_PITCH", -120, 120},
    preserve_pitch = {"B_PPITCH", nil, nil, "boolean"},
    channel_mode = {"I_CHANMODE", 0, 67, "integer"},
    color_native = {"I_CUSTOMCOLOR", 0, 0x1ffffff, "integer"},
}

local function read_properties(object, attributes, getter)
    local result = {}
    for key, setting in pairs(attributes) do
        local value = getter(object, setting[1])
        if setting[4] == "boolean" then value = value ~= 0 end
        result[key] = value
    end
    return result
end

local function validate_properties(properties, attributes, extra)
    check(json.is_object(properties) and next(properties), "Expected at least one property.")
    for key, value in pairs(properties) do
        local setting = attributes[key]
        if setting then
            if setting[4] == "boolean" then
                check(type(value) == "boolean", "Invalid " .. key .. ".")
            elseif setting[4] == "integer" then
                check(common.integer(value, setting[2], setting[3]), "Invalid " .. key .. ".")
            else
                item.number(value, setting[2], setting[3], key)
            end
        else
            local maximum = extra[key]
            check(maximum, "Unknown property " .. key .. ".")
            item.text(value, maximum, key, true)
        end
    end
end

local function set_properties(object, properties, attributes, setter, getter)
    for key, value in pairs(properties) do
        local setting = attributes[key]
        if setting then
            local expected = value
            if setting[4] == "boolean" then expected = value and 1 or 0 end
            check(setter(object, setting[1], expected), "REAPER rejected " .. key .. ".")
            check(math.abs(getter(object, setting[1]) - expected) <= math.max(1e-8, math.abs(expected) * 1e-7),
                "REAPER did not retain " .. key .. ".")
        end
    end
end

local function set_string(object, key, value, accessor)
    check(accessor(object, key, value, true), "REAPER rejected " .. key .. ".")
    local ok, actual = accessor(object, key, "", false)
    check((ok or value == "") and (actual or "") == value, "REAPER did not retain " .. key .. ".")
end

local function item_row(object)
    local track = reaper.GetMediaItemTrack(object)
    local active_take = reaper.GetActiveTake(object)
    local _, notes = reaper.GetSetMediaItemInfo_String(object, "P_NOTES", "", false)
    local properties = read_properties(object, item_properties, reaper.GetMediaItemInfo_Value)
    properties.notes = common.utf8_string(notes or "")
    properties.locked = (math.tointeger(reaper.GetMediaItemInfo_Value(object, "C_LOCK")) & 1) ~= 0
    return {
        item_guid = item.guid(object), track_guid = common.guid(reaper.GetTrackGUID(track)),
        active_take_guid = active_take and item.take_guid(active_take),
        take_count = reaper.CountTakes(object), properties = properties,
    }
end

local function source_row(source, midi)
    local length, in_qn = reaper.GetMediaSourceLength(source)
    local path = reaper.GetMediaSourceFileName(source)
    local parent = reaper.GetMediaSourceParent(source)
    if parent and (not path or path == "") then path = reaper.GetMediaSourceFileName(parent) end
    local result = {
        type = common.utf8_string(reaper.GetMediaSourceType(source, "") or ""),
        path = common.utf8_string(path or ""), length = length, length_unit = in_qn and "qn" or "seconds",
        sample_rate = reaper.GetMediaSourceSampleRate(source), channels = reaper.GetMediaSourceNumChannels(source),
        is_midi = midi,
    }
    if reaper.PCM_Source_GetSectionInfo then
        local section, offset, duration, reversed = reaper.PCM_Source_GetSectionInfo(source)
        if section then result.section = {offset_seconds = offset, length_seconds = duration, reversed = reversed} end
    end
    return result
end

local function take_row(take, object)
    local source = reaper.GetMediaItemTake_Source(take)
    local properties = read_properties(take, take_properties, reaper.GetMediaItemTakeInfo_Value)
    properties.name = common.utf8_string(reaper.GetTakeName(take) or "")
    return {
        take_guid = item.take_guid(take), item_guid = item.guid(object),
        index = reaper.GetMediaItemTakeInfo_Value(take, "IP_TAKENUMBER"),
        active = reaper.GetActiveTake(object) == take,
        stretch_marker_count = reaper.GetTakeNumStretchMarkers(take),
        fx_count = reaper.TakeFX_GetCount(take),
        properties = properties, source = source and source_row(source, reaper.TakeIsMIDI(take)),
    }
end

local function result(project, value)
    value.revision = common.project_revision(project)
    return value
end

local function page(project, rows, key, offset, limit, total)
    return result(project, {[key] = rows, total = total, offset = offset, limit = limit,
        next_offset = offset + #rows < total and offset + #rows or nil})
end

function tools.list_items(project, args)
    common.check_revision(project, args.expected_revision)
    local offset, limit = common.pagination(args)
    local track = args.track_guid and item.track(project, args.track_guid)
    local rows, total, bytes, full = json.array(), 0, 0, false
    local count = track and reaper.CountTrackMediaItems(track) or reaper.CountMediaItems(project)
    for index = 0, count - 1 do
        local object = track and reaper.GetTrackMediaItem(track, index) or reaper.GetMediaItem(project, index)
        if not args.selected_only or reaper.IsMediaItemSelected(object) then
            if not full and total >= offset and #rows < limit then
                local row = item_row(object)
                local size = #json.encode(row)
                check(size <= 512 * 1024, "An individual item exceeds the bridge's item read size limit.")
                if size + bytes > 512 * 1024 then
                    full = true
                else
                    rows[#rows + 1] = row
                    bytes = bytes + size
                end
            end
            total = total + 1
        end
    end
    return page(project, rows, "items", offset, limit, total)
end

function tools.get_item(project, args)
    common.check_revision(project, args.expected_revision)
    return result(project, {item = item_row(item.resolve(project, args.item_guid))})
end

local function set_range(object, position, length)
    check(position + length > position and position + length <= max_seconds, "Invalid item time range.")
    check(reaper.SetMediaItemPosition(object, position, false) and reaper.SetMediaItemLength(object, length, false),
        "REAPER rejected the item time range.")
    check(math.abs(reaper.GetMediaItemInfo_Value(object, "D_POSITION") - position) <= 1e-8
        and math.abs(reaper.GetMediaItemInfo_Value(object, "D_LENGTH") - length) <= 1e-8,
        "REAPER did not retain the item time range.")
end

local function create(project, track, description, operation)
    local object
    local created = common.edit(project, description, function()
        object = reaper.AddMediaItemToTrack(track)
        check(object, "REAPER could not create the item.")
        return operation(object)
    end, function()
        if object then check(reaper.DeleteTrackMediaItem(track, object), "Could not remove the incomplete item.") end
    end)
    return result(project, created)
end

function tools.create_empty_item(project, args)
    common.check_revision(project, args.expected_revision, true)
    local track = item.track(project, args.track_guid)
    local position = item.number(args.position_seconds, 0, max_seconds, "position_seconds")
    local length = item.number(args.length_seconds, 0.000000001, max_seconds, "length_seconds")
    return create(project, track, "MCP: Create empty item", function(object)
        set_range(object, position, length)
        return {item = item_row(object)}
    end)
end

function item.absolute_path(value)
    item.text(value, 4096, "absolute path")
    local windows = package.config:sub(1, 1) == "\\"
    local absolute = windows and (value:match("^%a:[/\\]") or value:match("^[/\\][/\\]"))
        or not windows and value:sub(1, 1) == "/"
    check(absolute, "Expected an absolute local path.")
    return value
end

local function with_audio_source(path, operation)
    item.absolute_path(path)
    local source = reaper.PCM_Source_CreateFromFileEx(path, true)
    check(source, "REAPER could not open the media source.")
    local attached = false
    local ok, value = pcall(function()
        local length, qn = reaper.GetMediaSourceLength(source)
        check(not qn and common.finite(length) and length > 0 and reaper.GetMediaSourceSampleRate(source) > 0
            and reaper.GetMediaSourceNumChannels(source) > 0, "The file must contain readable sampled audio.")
        return operation(length, function(take)
            local previous = reaper.GetMediaItemTake_Source(take)
            check(reaper.SetMediaItemTake_Source(take, source), "REAPER rejected the take source.")
            attached = true
            if previous then reaper.PCM_Source_Destroy(previous) end
        end)
    end)
    if not attached then reaper.PCM_Source_Destroy(source) end
    if not ok then error(value, 0) end
    return value
end

local function add_audio_take(object, attach, path, name)
    local take = reaper.AddTakeToMediaItem(object)
    check(take, "REAPER could not create the take.")
    attach(take)
    set_string(take, "P_NAME", name or path:match("([^/\\]+)$") or "Audio", reaper.GetSetMediaItemTakeInfo_String)
    return take
end

function tools.import_audio_item(project, args)
    common.check_revision(project, args.expected_revision, true)
    local track = item.track(project, args.track_guid)
    local position = item.number(args.position_seconds, 0, max_seconds, "position_seconds")
    if args.name ~= nil then item.text(args.name, 1024, "name", true) end
    if args.length_seconds then item.number(args.length_seconds, 0.000000001, max_seconds, "length_seconds") end
    return with_audio_source(args.path, function(length, attach)
        return create(project, track, "MCP: Import audio item", function(object)
            set_range(object, position, args.length_seconds or length)
            local take = add_audio_take(object, attach, args.path, args.name)
            check(not reaper.TakeIsMIDI(take), "A MIDI source cannot be imported as audio.")
            return {item = item_row(object), take = take_row(take, object)}
        end)
    end)
end

function tools.set_item(project, args)
    common.check_revision(project, args.expected_revision, true)
    local object = item.resolve(project, args.item_guid)
    local track = args.track_guid and item.track(project, args.track_guid)
    check(args.properties or track or args.locked ~= nil, "Expected a destination track, lock state or properties.")
    local properties = args.properties or {}
    if args.properties then validate_properties(properties, item_properties, {notes = 16384}) end
    local get = reaper.GetMediaItemInfo_Value
    local position = properties.position_seconds or get(object, "D_POSITION")
    local length = properties.length_seconds or get(object, "D_LENGTH")
    check(position + length > position and position + length <= max_seconds, "Invalid item time range.")
    local row = item.edit(project, "MCP: Edit item", object, function()
        if track and track ~= reaper.GetMediaItemTrack(object) then
            check(reaper.MoveMediaItemToTrack(object, track) and reaper.GetMediaItemTrack(object) == track,
                "REAPER did not move the item.")
        end
        set_properties(object, properties, item_properties, reaper.SetMediaItemInfo_Value, get)
        if properties.notes ~= nil then set_string(object, "P_NOTES", properties.notes, reaper.GetSetMediaItemInfo_String) end
        if args.locked ~= nil then
            check(type(args.locked) == "boolean", "locked must be a boolean.")
            local value = math.tointeger(get(object, "C_LOCK")) & ~1
            if args.locked then value = value | 1 end
            check(reaper.SetMediaItemInfo_Value(object, "C_LOCK", value) and get(object, "C_LOCK") == value,
                "REAPER did not retain the item lock state.")
        end
        return item_row(object)
    end)
    return result(project, {item = row})
end

function tools.split_item(project, args)
    common.check_revision(project, args.expected_revision, true)
    local object = item.resolve(project, args.item_guid)
    local time = item.number(args.position_seconds, 0, max_seconds, "position_seconds")
    local start = reaper.GetMediaItemInfo_Value(object, "D_POSITION")
    local finish = start + reaper.GetMediaItemInfo_Value(object, "D_LENGTH")
    check(time > start and time < finish, "Split position must be strictly inside the item.")
    local original, right = item.snapshot(object)
    local track = reaper.GetMediaItemTrack(object)
    local rows = common.edit(project, "MCP: Split item", function()
        right = reaper.SplitMediaItem(object, time)
        check(right, "REAPER could not split the item.")
        local left_row, right_row = item_row(object), item_row(right)
        check(left_row.item_guid ~= right_row.item_guid, "REAPER did not create a distinct split item.")
        return {left = left_row, right = right_row}
    end, function()
        if right then check(reaper.DeleteTrackMediaItem(track, right), "Could not remove the split item.") end
        check(reaper.SetItemStateChunk(object, original, false), "Could not restore the original item state.")
    end)
    return result(project, rows)
end

function tools.delete_item(project, args)
    common.check_revision(project, args.expected_revision, true)
    local object = item.resolve(project, args.item_guid)
    local guid = item.guid(object)
    local track = reaper.GetMediaItemTrack(object)
    common.edit(project, "MCP: Delete item", function()
        check(reaper.DeleteTrackMediaItem(track, object), "REAPER could not delete the item.")
        check(not reaper.ValidatePtr2(project, object, "MediaItem*"), "REAPER retained the item.")
    end)
    return result(project, {item_guid = guid})
end

function tools.list_takes(project, args)
    common.check_revision(project, args.expected_revision)
    local object = item.resolve(project, args.item_guid)
    local offset, limit = common.pagination(args)
    local rows, total = json.array(), 0
    for index = 0, reaper.CountTakes(object) - 1 do
        local take = reaper.GetTake(object, index)
        if take then
            if total >= offset and #rows < limit then rows[#rows + 1] = take_row(take, object) end
            total = total + 1
        end
    end
    return page(project, rows, "takes", offset, limit, total)
end

function tools.get_take(project, args)
    common.check_revision(project, args.expected_revision)
    local take, object = item.resolve_take(project, args.take_guid)
    return result(project, {take = take_row(take, object)})
end

function tools.set_take(project, args)
    common.check_revision(project, args.expected_revision, true)
    local take, object = item.resolve_take(project, args.take_guid)
    check(args.properties or args.make_active == true, "Expected take properties or make_active=true.")
    local properties = args.properties or {}
    if args.properties then validate_properties(properties, take_properties, {name = 1024}) end
    local row = item.edit(project, "MCP: Edit take", object, function()
        set_properties(take, properties, take_properties, reaper.SetMediaItemTakeInfo_Value, reaper.GetMediaItemTakeInfo_Value)
        if properties.name ~= nil then set_string(take, "P_NAME", properties.name, reaper.GetSetMediaItemTakeInfo_String) end
        if args.make_active then
            reaper.SetActiveTake(take)
            check(reaper.GetActiveTake(object) == take, "REAPER did not activate the take.")
        end
        return take_row(take, object)
    end)
    return result(project, {take = row})
end

function tools.add_audio_take(project, args)
    common.check_revision(project, args.expected_revision, true)
    local object = item.resolve(project, args.item_guid)
    if args.name ~= nil then item.text(args.name, 1024, "name", true) end
    return with_audio_source(args.path, function(_, attach)
        local row = item.edit(project, "MCP: Add audio take", object, function()
            local previous = reaper.GetActiveTake(object)
            local take = add_audio_take(object, attach, args.path, args.name)
            local active = (args.make_active or not previous) and take or previous
            reaper.SetActiveTake(active)
            check(reaper.GetActiveTake(object) == active, "REAPER did not retain the intended active take.")
            return take_row(take, object)
        end)
        return result(project, {take = row})
    end)
end

function tools.set_take_source(project, args)
    common.check_revision(project, args.expected_revision, true)
    local take, object = item.resolve_take(project, args.take_guid)
    check(not reaper.TakeIsMIDI(take), "Replacing a MIDI source with audio is unsupported.")
    return with_audio_source(args.path, function(_, attach)
        local row = item.edit(project, "MCP: Replace audio source", object, function()
            attach(take)
            return take_row(take, object)
        end)
        return result(project, {take = row})
    end)
end

local function stretch_row(take, index)
    local actual, position, source = reaper.GetTakeStretchMarker(take, index)
    check(actual == index, "REAPER could not read the stretch marker.")
    return {index = index, take_seconds = position, source_seconds = source, slope = reaper.GetTakeStretchMarkerSlope(take, index)}
end

function tools.list_stretch_markers(project, args)
    common.check_revision(project, args.expected_revision)
    local take = item.resolve_take(project, args.take_guid)
    local offset, limit = common.pagination(args)
    local rows, total = json.array(), reaper.GetTakeNumStretchMarkers(take)
    for index = offset, math.min(total, offset + limit) - 1 do rows[#rows + 1] = stretch_row(take, index) end
    return page(project, rows, "markers", offset, limit, total)
end

function tools.set_stretch_marker(project, args)
    common.check_revision(project, args.expected_revision, true)
    local take, object = item.resolve_take(project, args.take_guid)
    check(not reaper.TakeIsMIDI(take) and reaper.GetMediaItemTake_Source(take), "Stretch markers require an audio take.")
    local count = reaper.GetTakeNumStretchMarkers(take)
    local index = args.index or -1
    check(common.integer(index, -1, count - 1), "Stretch marker index was not found.")
    local length = reaper.GetMediaItemInfo_Value(object, "D_LENGTH") * reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
    item.number(args.take_seconds, 0, length, "take_seconds")
    if args.source_seconds ~= nil then item.number(args.source_seconds, -max_seconds, max_seconds, "source_seconds") end
    if args.slope ~= nil then item.number(args.slope, -1, 1, "slope") end
    local marker = item.edit(project, "MCP: Set stretch marker", object, function()
        local changed = reaper.SetTakeStretchMarker(take, index, args.take_seconds, args.source_seconds)
        check(changed >= 0 and reaper.GetTakeNumStretchMarkers(take) == count + (index == -1 and 1 or 0),
            "REAPER did not retain the expected stretch marker count.")
        if args.slope ~= nil then
            check(reaper.SetTakeStretchMarkerSlope(take, changed, args.slope), "REAPER rejected the stretch marker slope.")
        end
        local row = stretch_row(take, changed)
        check(math.abs(row.take_seconds - args.take_seconds) <= 1e-8, "REAPER moved the stretch marker to a different position.")
        return row
    end)
    return result(project, {marker = marker})
end

function tools.delete_stretch_markers(project, args)
    common.check_revision(project, args.expected_revision, true)
    local take, object = item.resolve_take(project, args.take_guid)
    local total = reaper.GetTakeNumStretchMarkers(take)
    local count = args.count or 1
    check(common.integer(count, 1, 256) and common.integer(args.index, 0, total - count), "Invalid stretch marker range.")
    item.edit(project, "MCP: Delete stretch markers", object, function()
        check(reaper.DeleteTakeStretchMarkers(take, args.index, count)
            and reaper.GetTakeNumStretchMarkers(take) == total - count, "REAPER did not delete the selected stretch markers.")
    end)
    return result(project, {deleted = count})
end

item.result, item.page = result, page
return tools, item
