local json, check, common, runtime = ...
local tools = {}
local max_text = 65536

local function valid_text(value, label, maximum, minimum)
    check(type(value) == "string" and #value >= (minimum or 0) and #value <= (maximum or max_text)
        and not value:find("\0", 1, true) and utf8.len(value), label .. " is outside the supported UTF-8 byte range.")
    return value
end

local function seconds(value)
    check(common.finite(value) and value >= 0, "Expected a finite nonnegative time in project seconds.")
    return value
end

local function page(args, total, field, read)
    local offset, limit = common.pagination(args)
    local entries, bytes = json.array(), 0
    for index = offset, math.min(total, offset + limit) - 1 do
        local entry = read(index)
        bytes = bytes + #json.encode(entry)
        if bytes > 3 * 1024 * 1024 then break end
        entries[#entries + 1] = entry
    end
    return {total = total, offset = offset, [field] = entries}
end

function tools.get_project_details(project, args)
    local time = seconds(args.time_seconds or 0)
    local numerator, denominator, bpm = reaper.TimeMap_GetTimeSigAtTime(project, time)
    return {
        name = common.utf8_string(reaper.GetProjectName(project)),
        notes = valid_text(reaper.GetSetProjectNotes(project, false, ""), "Project notes"),
        length_seconds = reaper.GetProjectLength(project), time_seconds = time,
        quarter_notes = reaper.TimeMap2_timeToQN(project, time), bpm = bpm, numerator = numerator, denominator = denominator,
        track_count = reaper.CountTracks(project), item_count = reaper.CountMediaItems(project),
    }
end

function tools.set_project_notes(project, args)
    local notes = valid_text(args.notes, "Project notes")
    return common.edit(project, "MCP: Set project notes", function()
        reaper.GetSetProjectNotes(project, true, notes)
        local retained = reaper.GetSetProjectNotes(project, false, "")
        check(retained == notes, "REAPER did not retain the requested project notes.")
        return {notes = retained}
    end)
end

local function read_range(project, is_loop)
    local first, last = reaper.GetSet_LoopTimeRange2(project, false, is_loop, 0, 0, false)
    return {start_seconds = first, end_seconds = last}
end

function tools.get_timeline_ranges(project)
    return {selection = read_range(project, false), loop = read_range(project, true)}
end

function tools.set_timeline_range(project, args)
    check(args.range == "selection" or args.range == "loop", "Expected a selection or loop range.")
    local first, last = seconds(args.start_seconds), seconds(args.end_seconds)
    check(last > first or first == 0 and last == 0, "Supply an increasing range, or two zeros to clear the range.")
    reaper.GetSet_LoopTimeRange2(project, true, args.range == "loop", first, last, false)
    common.invalidate_revision()
    return tools.get_timeline_ranges(project)
end

local function marker_info(project, entry)
    check(entry, "Marker or region GUID was not found in the target project.")
    local function number(key) return reaper.GetRegionOrMarkerInfo_Value(project, entry, key) end
    local has_guid, guid = reaper.GetSetRegionOrMarkerInfo_String(project, entry, "GUID", "", false)
    local has_name, name = reaper.GetSetRegionOrMarkerInfo_String(project, entry, "P_NAME", "", false)
    check(has_guid and has_name, "REAPER could not read the marker.")
    return {
        marker_guid = common.guid(guid), kind = number("B_ISREGION") == 0 and "marker" or "region",
        number = number("I_NUMBER"), name = valid_text(name, "Marker name"), start_seconds = number("D_STARTPOS"),
        end_seconds = number("D_ENDPOS"), color_native = number("I_CUSTOMCOLOR"),
    }
end

function tools.list_project_markers(project, args)
    return page(args, reaper.GetNumRegionsOrMarkers(project), "markers", function(index)
        return marker_info(project, reaper.GetRegionOrMarker(project, index, ""))
    end)
end

local function marker_values(kind, first, last, name, color)
    check(kind == "marker" or kind == "region", "Expected a marker or region.")
    seconds(first)
    if kind == "region" then
        check(seconds(last) > first, "A region must end after it starts.")
    else
        check(last == nil or last == first, "A marker has only one position.")
        last = first
    end
    valid_text(name, "Marker name")
    check(color == 0 or common.integer(color, 0x1000000, 0x1ffffff), "Expected zero or a native custom color with bit 24 set.")
    return first, last, name, color
end

local function checked_marker(project, entry, kind, first, last, name, color)
    local row = marker_info(project, entry)
    check(row.kind == kind and math.abs(row.start_seconds - first) < 1e-8 and math.abs(row.end_seconds - last) < 1e-8
        and row.name == name and row.color_native == color, "REAPER did not retain the requested marker properties.")
    return {marker = row}
end

function tools.create_project_marker(project, args)
    local kind = args.kind
    local first, last, name, color = marker_values(kind, args.start_seconds, args.end_seconds, args.name or "", args.color_native or 0)
    return common.edit(project, "MCP: Add project marker or region", function()
        local entry = reaper.AddRegionOrMarker(project, kind == "region", first, last, name, -1, color)
        return checked_marker(project, entry, kind, first, last, name, color)
    end)
end

local function resolve_marker(project, args)
    local guid = common.guid(args.marker_guid)
    local entry = reaper.GetRegionOrMarker(project, -1, guid)
    check(entry, "Marker or region GUID was not found in the target project.")
    return entry, guid
end

function tools.set_project_marker(project, args)
    local entry, guid = resolve_marker(project, args)
    local original = marker_info(project, entry)
    check(args.start_seconds or args.end_seconds or args.name or args.color_native, "Supply at least one marker property.")
    local last = args.end_seconds
    if not last and original.kind == "region" then last = original.end_seconds end
    local first, finish, name, color = marker_values(original.kind, args.start_seconds or original.start_seconds,
        last, args.name or original.name, args.color_native or original.color_native)
    return common.edit(project, "MCP: Set project marker or region", function()
        local index = reaper.GetRegionOrMarkerInfo_Value(project, entry, "I_INDEX")
        check(reaper.SetProjectMarkerByIndex2(project, index, original.kind == "region", first, finish,
            original.number, name, color, name == "" and 1 or 0), "REAPER could not update the marker.")
        entry = reaper.GetRegionOrMarker(project, -1, guid)
        check(entry, "REAPER could not resolve the updated marker.")
        if args.color_native == 0 then reaper.SetRegionOrMarkerInfo_Value(project, entry, "I_CUSTOMCOLOR", 0) end
        return checked_marker(project, entry, original.kind, first, finish, name, color)
    end)
end

function tools.delete_project_marker(project, args)
    local entry, guid = resolve_marker(project, args)
    local index = reaper.GetRegionOrMarkerInfo_Value(project, entry, "I_INDEX")
    return common.edit(project, "MCP: Delete project marker or region", function()
        check(reaper.DeleteProjectMarkerByIndex(project, index), "REAPER could not delete the marker.")
        check(not reaper.GetRegionOrMarker(project, -1, guid), "REAPER retained the deleted marker.")
        return {marker_guid = guid}
    end)
end

function tools.list_tempo_markers(project, args)
    return page(args, reaper.CountTempoTimeSigMarkers(project), "markers", function(index)
        local ok, time, measure, beat, bpm, numerator, denominator, linear = reaper.GetTempoTimeSigMarker(project, index)
        check(ok, "REAPER could not read the tempo marker.")
        return {index = index, time_seconds = time, measure = measure, beat = beat, bpm = bpm,
            numerator = numerator, denominator = denominator, linear = linear}
    end)
end

local function tempo_index(project, index)
    check(common.integer(index, 0, reaper.CountTempoTimeSigMarkers(project) - 1), "Tempo marker index is out of range.")
    return index
end

function tools.set_tempo_marker(project, args)
    local index = args.index and tempo_index(project, args.index) or -1
    local time, bpm = seconds(args.time_seconds), args.bpm
    check(common.finite(bpm) and bpm >= 1 and bpm <= 960, "BPM must be between 1 and 960.")
    local numerator, denominator = args.numerator, args.denominator
    if numerator or denominator then
        check(common.integer(numerator, 1, 255) and common.integer(denominator, 1, 128)
            and denominator & (denominator - 1) == 0, "Supply a numerator and power-of-two denominator.")
    end
    check(args.linear == nil or type(args.linear) == "boolean", "linear must be a boolean.")
    return common.edit(project, "MCP: Set tempo or time signature", function()
        check(reaper.SetTempoTimeSigMarker(project, index, time, -1, -1, bpm, numerator or 0, denominator or 0,
            args.linear or false), "REAPER could not set the tempo marker.")
        return {total = reaper.CountTempoTimeSigMarkers(project)}
    end)
end

function tools.delete_tempo_marker(project, args)
    local index = tempo_index(project, args.index)
    return common.edit(project, "MCP: Delete tempo marker", function()
        check(reaper.DeleteTempoTimeSigMarker(project, index), "REAPER could not delete the tempo marker.")
        return {total = reaper.CountTempoTimeSigMarkers(project)}
    end)
end

function tools.get_project_ext_state(project, args)
    local section = valid_text(args.section, "Section", 256, 1)
    local key = valid_text(args.key, "Key", 256, 1)
    local found, value = reaper.GetProjExtState(project, section, key)
    return {exists = found ~= 0, value = valid_text(value, "Extension-state value")}
end

function tools.set_project_ext_state(project, args)
    local original = tools.get_project_ext_state(project, args)
    local value = valid_text(args.value, "Extension-state value")
    if original.value == value then return original end
    reaper.SetProjExtState(project, args.section, args.key, value)
    common.invalidate_revision()
    local current = tools.get_project_ext_state(project, args)
    check(current.value == value and current.exists == (value ~= ""), "REAPER did not retain the requested extension state.")
    return current
end

local function metadata(project, key)
    local ok, value = reaper.GetSetProjectInfo_String(project, key, "", false)
    check(ok, "Unable to read project metadata " .. key .. ".")
    return valid_text(value, key)
end

function tools.get_project_properties(project)
    return {
        bpm = reaper.Master_GetTempo(), playrate = reaper.Master_GetPlayRate(project),
        sample_rate_hz = reaper.GetSetProjectInfo(project, "PROJECT_SRATE", 0, false),
        use_sample_rate = reaper.GetSetProjectInfo(project, "PROJECT_SRATE_USE", 0, false) ~= 0,
        time_offset_seconds = reaper.GetProjectTimeOffset(project, false),
        title = metadata(project, "PROJECT_TITLE"), author = metadata(project, "PROJECT_AUTHOR"),
    }
end

function tools.set_project_properties(project, args)
    check(args.bpm or args.playrate or args.sample_rate_hz or args.use_sample_rate ~= nil or args.title or args.author,
        "Supply at least one project property.")
    if args.bpm then check(common.finite(args.bpm) and args.bpm >= 1 and args.bpm <= 960, "BPM is out of range.") end
    if args.playrate then
        check(common.finite(args.playrate) and args.playrate >= 0.1 and args.playrate <= 4, "Play rate is out of range.")
    end
    if args.sample_rate_hz then
        check(common.integer(args.sample_rate_hz, 1000, 768000), "Sample rate is out of range.")
    end
    if args.use_sample_rate ~= nil then check(type(args.use_sample_rate) == "boolean", "Expected a boolean.") end
    if args.title then valid_text(args.title, "Title") end
    if args.author then valid_text(args.author, "Author") end
    return common.edit(project, "MCP: Set project properties", function()
        if args.bpm then reaper.SetCurrentBPM(project, args.bpm, false) end
        if args.playrate then reaper.CSurf_OnPlayRateChange(args.playrate) end
        if args.sample_rate_hz then reaper.GetSetProjectInfo(project, "PROJECT_SRATE", args.sample_rate_hz, true) end
        if args.use_sample_rate ~= nil then
            reaper.GetSetProjectInfo(project, "PROJECT_SRATE_USE", args.use_sample_rate and 1 or 0, true)
        end
        for field, key in pairs({title = "PROJECT_TITLE", author = "PROJECT_AUTHOR"}) do
            if args[field] then
                check(reaper.GetSetProjectInfo_String(project, key, args[field], true), "Unable to set " .. field .. ".")
            end
        end
        local actual = tools.get_project_properties(project)
        for key, value in pairs(actual) do
            if args[key] ~= nil then
                local matches = args[key] == value or type(value) == "number" and math.abs(value - args[key]) <= 1e-6
                check(matches, "REAPER did not retain the requested " .. key .. ".")
            end
        end
        return actual
    end)
end

local function project_sample_rate(project)
    local rate
    if reaper.GetSetProjectInfo(project, "PROJECT_SRATE_USE", 0, false) ~= 0 then
        rate = reaper.GetSetProjectInfo(project, "PROJECT_SRATE", 0, false)
    elseif reaper.format_timestr_len and reaper.EnumProjects(-1) == project then
        -- Sample formatting uses the active tab and returns its effective rate for a one-second span.
        rate = tonumber(reaper.format_timestr_len(1, "", 0, 4))
    end
    if common.finite(rate) and rate > 0 then return rate end
end

function tools.convert_project_time(project, args)
    local position, unit = args.position, args.unit
    check(common.finite(position), "Expected a finite position.")
    local rate = project_sample_rate(project)
    local time, quarter_notes
    if unit == "quarter_notes" then
        quarter_notes = position
        time = reaper.TimeMap2_QNToTime(project, position)
    elseif unit == "samples" then
        check(rate, "The effective sample rate is unavailable for the requested REAPER project.")
        time = position / rate
    else
        check(unit == "seconds", "Expected seconds, quarter_notes or samples.")
        time = position
    end
    local result = {seconds = time, quarter_notes = quarter_notes or reaper.TimeMap2_timeToQN(project, time)}
    local samples = unit == "samples" and position or rate and time * rate
    if common.finite(samples) then result.samples, result.sample_rate_hz = samples, rate end
    return result
end

local function project_path(path)
    valid_text(path, "Project path", 4096, 1)
    local windows = package.config:sub(1, 1) == "\\"
    local absolute = windows and (path:match("^%a:[/\\]") or path:match("^[/\\][/\\]"))
        or not windows and path:sub(1, 1) == "/"
    check(absolute and path:lower():sub(-4) == ".rpp", "Expected an absolute .rpp file path.")
    return path
end

local function validate_file(path)
    local file = io.open(path, "rb")
    check(file, "Cannot read project file.")
    local head = file:read(64)
    file:close()
    check(head and head:match("^%s*<REAPER_PROJECT[%s>]"), "Expected a REAPER project file.")
end

local lifecycle = {}

function lifecycle.create_project(project)
    reaper.Main_OnCommand(41929, 0)
    local fresh = common.active_project()
    check(fresh ~= project, "REAPER did not open a new project tab.")
    common.invalidate_revision()
    return {project = runtime.project_info(fresh)}
end

function lifecycle.open_project(project, args)
    local path = project_path(args.path)
    validate_file(path)
    reaper.Main_OnCommand(41929, 0)
    check(common.active_project() ~= project, "REAPER did not open a new project tab.")
    reaper.Main_openProject("noprompt:" .. path)
    local opened = runtime.project_info(common.active_project())
    check(opened.path == path, "REAPER could not verify the opened project path. Inspect the new tab.")
    common.invalidate_revision()
    return {project = runtime.project_info(common.active_project())}
end

function lifecycle.save_project(project, args)
    local before = runtime.project_info(project)
    local path = args.path and project_path(args.path) or before.path
    check(path ~= "", "An unsaved project requires an explicit absolute .rpp path.")
    if args.path and path ~= before.path then
        check(args.overwrite == true or not reaper.file_exists(path), "The destination exists. Supply overwrite=true to replace it.")
        reaper.Main_SaveProjectEx(project, path, 8)
    else
        check(reaper.GetSetProjectInfo(project, "READONLY", 0, false) == 0, "Save this read-only project to a new path.")
        reaper.Main_SaveProject(project, false)
    end
    validate_file(path)
    common.invalidate_revision()
    local after = runtime.project_info(project)
    check(after.path == path and reaper.IsProjectDirty(project) == 0, "REAPER could not verify the saved project.")
    return {project = after}
end

function lifecycle.close_project(project)
    check(reaper.IsProjectDirty(project) == 0, "Save project changes before closing the tab.")
    local closing = runtime.project_info(project)
    check(closing.path ~= "", "Save an untitled project to an explicit path before closing the tab.")
    local id = closing.project_id
    reaper.Main_OnCommand(40860, 0)
    common.invalidate_revision()
    local selected = runtime.project_info(common.active_project())
    check(selected.project_id ~= id, "REAPER did not close the target project tab.")
    return {closed_project_id = id, project = selected}
end

local handlers = {}
for name, tool in pairs(tools) do
    local mutates = not (name:match("^get_") or name:match("^list_") or name == "convert_project_time")
    handlers[name] = function(project, args)
        common.check_revision(project, args.expected_revision, mutates)
        local result = tool(project, args)
        if mutates and name ~= "set_timeline_range" then reaper.MarkProjectDirty(project) end
        result.revision = common.project_revision(project)
        return result
    end
end
for name, tool in pairs(lifecycle) do
    handlers[name] = function(project, args)
        common.check_revision(project, args.expected_revision, true)
        return tool(project, args)
    end
end
return handlers
