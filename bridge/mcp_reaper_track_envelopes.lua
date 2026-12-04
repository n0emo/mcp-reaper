local json, check, common = ...
local tools = {}
local max_index = 2147483647
local max_operations = 1024
local full_source = 0x10000000
local app_major, app_minor = reaper.GetAppVersion():match("^(%d+)%.(%d+)")
local old_point_flag = tonumber(app_major) == 7 and tonumber(app_minor) < 46
    or tonumber(app_major) < 7

local flags = {
    {"active", "ACTIVE"}, {"armed", "ARM"}, {"visible", "VISIBLE"}, {"show_lane", "SHOWLANE"},
}

local function get_envelope_string(envelope, field)
    local ok, value = reaper.GetSetEnvelopeInfo_String(envelope, field, "", false)
    check(ok, "REAPER could not read envelope " .. field .. ".")
    return value
end

local function envelope_guid(envelope)
    return common.guid(get_envelope_string(envelope, "GUID"))
end

local function resolve_envelope(track, guid)
    local found, found_index
    for index = 0, reaper.CountTrackEnvelopes(track) - 1 do
        local envelope = reaper.GetTrackEnvelope(track, index)
        if envelope_guid(envelope) == guid then
            check(not found, "The envelope GUID is ambiguous on the requested track.")
            found, found_index = envelope, index
        end
    end
    check(found, "Envelope GUID was not found on the requested track.")
    return found, found_index
end

local function envelope_row(envelope, index)
    local ok, name = reaper.GetEnvelopeName(envelope, "")
    check(ok, "REAPER could not read the envelope name.")
    local row = {
        index = index, name = common.utf8_string(name), envelope_guid = envelope_guid(envelope),
        scaling_mode = reaper.GetEnvelopeScalingMode(envelope),
        point_count = reaper.CountEnvelopePointsEx(envelope, -1),
        automation_item_count = reaper.CountAutomationItems(envelope),
    }
    for _, flag in ipairs(flags) do
        local value = get_envelope_string(envelope, flag[2])
        check(value == "0" or value == "1", "REAPER returned an invalid envelope flag.")
        row[flag[1]] = value == "1"
    end
    return row
end

local function envelope_chunk(envelope)
    local ok, chunk = reaper.GetEnvelopeStateChunk(envelope, "", false)
    check(ok, "REAPER could not snapshot the envelope.")
    return chunk
end

local function resolved(project, args)
    local track = common.resolve(project, args.track_guid)
    return resolve_envelope(track, common.guid(args.envelope_guid))
end

local function finish(project, result)
    result.revision = common.project_revision(project)
    return result
end

function tools.list_track_envelopes(project, args)
    common.check_revision(project, args.expected_revision, false)
    local track = common.resolve(project, args.track_guid)
    local offset, limit = common.pagination(args)
    local count = reaper.CountTrackEnvelopes(track)
    local rows = json.array()
    for index = offset, math.min(count, offset + limit) - 1 do
        rows[#rows + 1] = envelope_row(reaper.GetTrackEnvelope(track, index), index)
    end
    return finish(project, {envelopes = rows, total = count})
end

function tools.set_track_envelope(project, args)
    common.check_revision(project, args.expected_revision, true)
    local envelope, index = resolved(project, args)
    local changes = {}
    local original = envelope_row(envelope, index)
    local expected = {}
    for _, flag in ipairs(flags) do
        local name, field = table.unpack(flag)
        local value = args[name]
        expected[name] = original[name]
        if value ~= nil then
            check(type(value) == "boolean", name .. " must be a boolean.")
            expected[name] = value
            changes[#changes + 1] = {field, value}
        end
    end
    check(#changes > 0, "Supply at least one envelope flag.")
    local before = envelope_chunk(envelope)
    local result = common.edit(project, "MCP: Set track envelope", function()
        for _, change in ipairs(changes) do
            check(reaper.GetSetEnvelopeInfo_String(envelope, change[1], change[2] and "1" or "0", true),
                "REAPER rejected an envelope flag.")
        end
        local row = envelope_row(envelope, index)
        for name, value in pairs(expected) do
            check(row[name] == value, "REAPER did not retain the requested " .. name .. " flag.")
        end
        return {envelope = row}
    end, function()
        for _, flag in ipairs(flags) do
            check(reaper.GetSetEnvelopeInfo_String(envelope, flag[2], original[flag[1]] and "1" or "0", true),
                "REAPER rejected the original envelope flag.")
        end
        check(envelope_chunk(envelope) == before, "The original envelope was not restored.")
    end)
    return finish(project, result)
end

function tools.ensure_track_fx_envelope(project, args)
    common.check_revision(project, args.expected_revision, true)
    local track, fx, is_monitor = common.resolve_fx(project, args.track_guid, args.fx_guid)
    check(not is_monitor, "REAPER's application-wide monitoring FX chain is read-only through this bridge.")
    local parameter = args.parameter_index
    check(common.integer(parameter, 0, reaper.TrackFX_GetNumParams(track, fx) - 1),
        "The FX parameter index is out of range.")
    local function row(envelope)
        local match, index = resolve_envelope(track, envelope_guid(envelope))
        check(envelope == match, "REAPER did not expose the FX envelope on its owning track.")
        return {envelope = envelope_row(match, index)}
    end
    local current = reaper.GetFXEnvelope(track, fx, parameter, false)
    if current then return finish(project, row(current)) end
    local count = reaper.CountTrackEnvelopes(track)
    local result = common.edit(project, "MCP: Create track FX envelope", function()
        local envelope = reaper.GetFXEnvelope(track, fx, parameter, true)
        check(envelope and reaper.GetFXEnvelope(track, fx, parameter, false) == envelope,
            "REAPER could not create the FX parameter envelope.")
        return row(envelope)
    end, nil, function()
        local restored_track, restored_fx = common.resolve_fx(project, args.track_guid, args.fx_guid)
        check(reaper.CountTrackEnvelopes(restored_track) == count
            and not reaper.GetFXEnvelope(restored_track, restored_fx, parameter, false),
            "An FX envelope remained after Undo.")
    end)
    return finish(project, result)
end

local item_properties = {
    {"loop_source", "D_LOOPSRC", "boolean"},
    {"selected", "D_UISEL", "boolean"},
    {"muted", "D_MUTE", "boolean"},
    {"position_seconds", "D_POSITION", "number"},
    {"length_seconds", "D_LENGTH", "positive"},
    {"start_offset_seconds", "D_STARTOFFS", "number"},
    {"playrate", "D_PLAYRATE", "positive"},
    {"baseline", "D_BASELINE", "baseline"},
    {"amplitude", "D_AMPLITUDE", "amplitude"},
    {"pool_length_qn", "D_POOL_QNLEN", "positive"},
    {"pool_name", "P_POOL_NAME", "string"},
}

local function item_number(envelope, index, field, value)
    return reaper.GetSetAutomationItemInfo(envelope, index, field, value or 0, value ~= nil)
end

local function item_row(envelope, index)
    local row = {index = index, pool_id = item_number(envelope, index, "D_POOL_ID")}
    check(common.integer(row.pool_id, 0, max_index), "REAPER returned an invalid automation pool ID.")
    for _, property in ipairs(item_properties) do
        local name, field, kind = table.unpack(property)
        if kind == "string" then
            local ok, value = reaper.GetSetAutomationItemInfo_String(envelope, index, field, "", false)
            check(ok, "REAPER could not read the automation pool name.")
            row[name] = common.utf8_string(value)
        else
            local value = item_number(envelope, index, field)
            check(common.finite(value), "REAPER returned an invalid automation item " .. name .. ".")
            if kind == "boolean" then value = value ~= 0 end
            row[name] = value
        end
    end
    return row
end

local function checked_item_index(envelope, index)
    check(common.integer(index, 0, reaper.CountAutomationItems(envelope) - 1),
        "The automation item index is out of range.")
    return index
end

local function point_item(envelope, args)
    local index = args.automation_item_index
    if index == nil then index = -1 end
    if index == -1 then return index end
    return checked_item_index(envelope, index)
end

local function point_address(item, source)
    if item == -1 then return item end
    if source ~= old_point_flag then return item | full_source end
    return item
end

local function point_row(envelope, address, index)
    local ok, time, value, shape, tension, selected = reaper.GetEnvelopePointEx(envelope, address, index)
    check(ok and common.finite(time) and common.finite(value) and common.finite(tension)
        and common.integer(shape, 0, 5), "REAPER could not read an envelope point.")
    return {index = index, time_seconds = time, value = value, shape = shape, tension = tension, selected = selected}
end

local function source_points(envelope, item)
    local points = {}
    local count = reaper.CountEnvelopePointsEx(envelope, item == -1 and item or item | full_source)
    for index = 0, count - 1 do
        points[index + 1] = point_row(envelope, point_address(item, true), index)
    end
    return points
end

local function close(a, b)
    if type(a) ~= "number" or type(b) ~= "number" then return a == b end
    return math.abs(a - b) <= 1e-8 + math.max(math.abs(a), math.abs(b)) * 1e-12
end

local function same_point(a, b, ignore_selected)
    return close(a.time_seconds, b.time_seconds) and close(a.value, b.value)
        and a.shape == b.shape and close(a.tension, b.tension)
        and (ignore_selected or a.selected == b.selected)
end

local function snapshot_pool_instance(envelope, index)
    local snapshot = {row = item_row(envelope, index), points = source_points(envelope, index)}
    if snapshot.row.baseline == 0.5 and snapshot.row.amplitude == 1 then
        snapshot.selected = {}
        local address = point_address(index, false)
        local count = reaper.CountEnvelopePointsEx(envelope, index)
        for point_index = 0, count - 1 do
            if point_row(envelope, address, point_index).selected then
                snapshot.selected[#snapshot.selected + 1] = point_index
            end
        end
    end
    return snapshot
end

local function restore_point_selection(envelope, item)
    if not item.selected or #item.selected == 0 then return end
    local index = item.row.index
    local address = point_address(index, false)
    for _, point_index in ipairs(item.selected) do
        if not point_row(envelope, address, point_index).selected then
            check(reaper.SetEnvelopePointEx(envelope, address, point_index, nil, nil, nil, nil, true, true),
                "REAPER rejected an original automation pool point selection.")
        end
    end
    check(reaper.Envelope_SortPointsEx(envelope, index), "REAPER could not restore automation pool point selection.")
    for _, point_index in ipairs(item.selected) do
        check(point_row(envelope, address, point_index).selected, "REAPER did not restore a selected automation pool point.")
    end
end

local function each_envelope(project, visit)
    for track_index = -1, reaper.CountTracks(project) - 1 do
        local track = track_index == -1 and reaper.GetMasterTrack(project) or reaper.GetTrack(project, track_index)
        for index = 0, reaper.CountTrackEnvelopes(track) - 1 do
            visit(track, reaper.GetTrackEnvelope(track, index))
        end
    end
end

-- An envelope chunk holds instance metadata. Native Undo also restores the shared pool data.
local function rollback_snapshot(project, args, pool_id)
    local snapshots = {}
    local target = resolved(project, args)
    each_envelope(project, function(track, envelope)
        local items = {}
        if pool_id ~= nil then
            for index = 0, reaper.CountAutomationItems(envelope) - 1 do
                if item_number(envelope, index, "D_POOL_ID") == pool_id then
                    items[#items + 1] = snapshot_pool_instance(envelope, index)
                end
            end
        end
        if envelope == target or #items > 0 then
            snapshots[#snapshots + 1] = {
                track_guid = reaper.GetTrackGUID(track), envelope_guid = envelope_guid(envelope),
                chunk = envelope_chunk(envelope), items = items,
            }
        end
    end)
    return function()
        for _, snapshot in ipairs(snapshots) do
            local envelope = resolved(project, snapshot)
            check(envelope_chunk(envelope) == snapshot.chunk, "Undo did not restore the original envelope state.")
            for _, item in ipairs(snapshot.items) do
                local current = item_row(envelope, item.row.index)
                for key, value in pairs(item.row) do
                    check(close(current[key], value), "Undo did not restore the automation pool's " .. key .. ".")
                end
                restore_point_selection(envelope, item)
                local points = source_points(envelope, current.index)
                check(#points == #item.points, "Undo did not restore the automation pool's point count.")
                for index, point in ipairs(points) do
                    check(same_point(item.points[index], point, true), "Undo did not restore an automation pool point.")
                end
            end
        end
    end
end

function tools.list_track_envelope_points(project, args)
    common.check_revision(project, args.expected_revision, false)
    local envelope = resolved(project, args)
    local item = point_item(envelope, args)
    local offset, limit = common.pagination(args)
    local count = reaper.CountEnvelopePointsEx(envelope, item)
    local rows = json.array()
    for index = offset, math.min(count, offset + limit) - 1 do
        rows[#rows + 1] = point_row(envelope, point_address(item, false), index)
    end
    return finish(project, {points = rows, total = count})
end

function tools.list_track_automation_items(project, args)
    common.check_revision(project, args.expected_revision, false)
    local envelope = resolved(project, args)
    local offset, limit = common.pagination(args)
    local count = reaper.CountAutomationItems(envelope)
    local rows = json.array()
    for index = offset, math.min(count, offset + limit) - 1 do
        rows[#rows + 1] = item_row(envelope, index)
    end
    return finish(project, {items = rows, total = count})
end

local function find_pool_item(project, pool_id)
    local found
    each_envelope(project, function(_, envelope)
        if found then return end
        for index = 0, reaper.CountAutomationItems(envelope) - 1 do
            if item_number(envelope, index, "D_POOL_ID") == pool_id then
                found = item_row(envelope, index)
                return
            end
        end
    end)
    return found
end

local function validate_span(position, length)
    check(common.finite(position) and common.finite(length) and length > 0
        and common.finite(position + length) and position + length > position,
        "An automation item must have a finite project position and positive length.")
end

local function loop_qn(project, item)
    local cycle = item.pool_length_qn / item.playrate
    local qn = reaper.TimeMap2_timeToQN(project, item.position_seconds)
    check(common.finite(cycle) and cycle > 0 and common.finite(qn + cycle),
        "The automation pool source length is outside REAPER's range.")
    local next_loop = reaper.TimeMap2_QNToTime(project, qn + cycle)
    check(common.finite(next_loop) and next_loop > item.position_seconds,
        "The automation pool source length is outside REAPER's range.")
    return cycle, qn
end

local function validate_loop(project, item)
    if not item.loop_source then return end
    local cycle, start_qn = loop_qn(project, item)
    local end_qn = reaper.TimeMap2_timeToQN(project, item.position_seconds + item.length_seconds)
    local source_start = item.position_seconds - item.start_offset_seconds / item.playrate
    check(common.finite(source_start), "The automation item source offset is outside REAPER's range.")
    local source_start_qn = reaper.TimeMap2_timeToQN(project, source_start)
    check(common.finite(end_qn) and common.finite(source_start_qn)
        and (end_qn - start_qn) / cycle <= max_index and math.abs(source_start_qn - start_qn) / cycle <= max_index,
        "The automation item would have more loop iterations than REAPER can address.")
end

function tools.create_track_automation_item(project, args)
    common.check_revision(project, args.expected_revision, true)
    local envelope = resolved(project, args)
    local position, length = args.position_seconds, args.length_seconds
    validate_span(position, length)
    local pool_id = args.pool_id
    if pool_id == nil then pool_id = -1 end
    check(common.integer(pool_id, -1, max_index), "Invalid automation item pool ID.")
    if pool_id == -1 then
        local start_qn = reaper.TimeMap2_timeToQN(project, position)
        local end_qn = reaper.TimeMap2_timeToQN(project, position + length)
        check(common.finite(start_qn) and common.finite(end_qn) and end_qn > start_qn,
            "The automation item source length is outside REAPER's range.")
    else
        local existing = find_pool_item(project, pool_id)
        check(existing, "The automation pool ID does not exist in this project.")
        validate_loop(project, {
            loop_source = true, pool_length_qn = existing.pool_length_qn, playrate = 1,
            position_seconds = position, length_seconds = length, start_offset_seconds = 0,
        })
    end
    local count = reaper.CountAutomationItems(envelope)
    local verify_undo = rollback_snapshot(project, args, pool_id >= 0 and pool_id or nil)
    local result = common.edit(project, "MCP: Create track automation item", function()
        local index = reaper.InsertAutomationItem(envelope, pool_id, position, length)
        check(common.integer(index, 0, count) and reaper.CountAutomationItems(envelope) == count + 1,
            "REAPER could not create the automation item.")
        local item = item_row(envelope, index)
        check((pool_id == -1 or item.pool_id == pool_id) and common.finite(item.position_seconds)
            and item.length_seconds > 0, "REAPER returned an invalid automation item after creation.")
        return {item = item}
    end, nil, verify_undo)
    return finish(project, result)
end

local function validate_item_property(name, kind, value)
    if kind == "boolean" then
        check(type(value) == "boolean", name .. " must be a boolean.")
    elseif kind == "string" then
        local length = type(value) == "string" and utf8.len(value)
        check(length and length <= 1024 and not value:find("\0", 1, true), "Invalid " .. name .. ".")
    else
        check(common.finite(value), name .. " must be finite.")
        check(kind ~= "positive" or value > 0, name .. " must be positive.")
        check(kind ~= "baseline" or value >= 0 and value <= 1, name .. " must be in [0, 1].")
        check(kind ~= "amplitude" or value >= -1 and value <= 1, name .. " must be in [-1, 1].")
    end
end

function tools.set_track_automation_item(project, args)
    common.check_revision(project, args.expected_revision, true)
    local envelope = resolved(project, args)
    local index = checked_item_index(envelope, args.index)
    local expected = item_row(envelope, index)
    local properties = args.properties
    check(type(properties) == "table" and not json.is_array(properties), "properties must be an object.")
    local changes = {}
    for _, property in ipairs(item_properties) do
        local name, _, kind = table.unpack(property)
        local value = properties[name]
        if value ~= nil then
            validate_item_property(name, kind, value)
            expected[name] = value
            changes[#changes + 1] = property
        end
    end
    check(#changes > 0, "Supply at least one automation item property.")
    for name in pairs(properties) do
        check(expected[name] ~= nil and name ~= "pool_id" and name ~= "index", "Unknown automation item property.")
    end
    validate_span(expected.position_seconds, expected.length_seconds)
    validate_loop(project, expected)
    if properties.pool_length_qn then
        loop_qn(project, expected)
        each_envelope(project, function(_, other)
            for other_index = 0, reaper.CountAutomationItems(other) - 1 do
                if (other ~= envelope or other_index ~= index)
                    and item_number(other, other_index, "D_POOL_ID") == expected.pool_id then
                    local item = item_row(other, other_index)
                    item.pool_length_qn = expected.pool_length_qn
                    loop_qn(project, item)
                    validate_loop(project, item)
                end
            end
        end)
    end
    local verify_undo = rollback_snapshot(project, args, expected.pool_id)
    local result = common.edit(project, "MCP: Set track automation item", function()
        local accepted = {}
        for _, property in ipairs(changes) do
            local name, field, kind = table.unpack(property)
            local value = properties[name]
            if kind == "string" then
                check(reaper.GetSetAutomationItemInfo_String(envelope, index, field, value, true),
                    "REAPER rejected the automation pool name.")
                accepted[name] = value
            elseif kind == "boolean" then
                accepted[name] = item_number(envelope, index, field, value and 1 or 0) ~= 0
                check(accepted[name] == value, "REAPER rejected automation item " .. name .. ".")
            else
                accepted[name] = item_number(envelope, index, field, value)
                validate_item_property(name, kind, accepted[name])
            end
        end
        local row = item_row(envelope, index)
        check(row.pool_id == expected.pool_id, "The automation item changed pools during the edit.")
        for name, value in pairs(accepted) do
            check(close(row[name], value), "REAPER did not retain automation item " .. name .. ".")
        end
        if accepted.pool_length_qn ~= nil or accepted.pool_name ~= nil then
            each_envelope(project, function(_, other)
                for other_index = 0, reaper.CountAutomationItems(other) - 1 do
                    if item_number(other, other_index, "D_POOL_ID") == expected.pool_id then
                        local pooled = item_row(other, other_index)
                        check((accepted.pool_length_qn == nil or close(pooled.pool_length_qn, accepted.pool_length_qn))
                            and (accepted.pool_name == nil or pooled.pool_name == accepted.pool_name),
                            "REAPER did not propagate the automation pool changes.")
                    end
                end
            end)
        end
        validate_span(row.position_seconds, row.length_seconds)
        return {item = row}
    end, nil, verify_undo)
    return finish(project, result)
end

local function edit_array(value, name)
    if value == nil then return {} end
    check(json.is_array(value) and #value <= max_operations, name .. " must be an array of at most 1024 entries.")
    return value
end

local function validate_point(point, instance, with_index)
    check(type(point) == "table" and not json.is_array(point), "An envelope point must be an object.")
    check(common.finite(point.time_seconds) and common.finite(point.value)
        and common.integer(point.shape, 0, 5) and common.finite(point.tension)
        and point.tension >= -1 and point.tension <= 1 and type(point.selected) == "boolean",
        "Supply a complete valid envelope point.")
    for key in pairs(point) do
        check(key == "time_seconds" or key == "value" or key == "shape" or key == "tension"
            or key == "selected" or with_index and key == "index", "Unknown envelope point field.")
    end
    if instance then
        check(point.time_seconds >= instance.position_seconds
            and point.time_seconds < instance.position_seconds + instance.length_seconds,
            "The point time must be inside the automation item.")
    end
end

local function time_matches(a, b)
    return math.abs(a - b) <= 1e-8 + math.max(math.abs(a), math.abs(b)) * 4e-16
end

local function source_index(project, envelope, instance, visible_index, original)
    local address = point_address(instance.index, false)
    local visible = point_row(envelope, address, visible_index)
    local cycle, visible_qn
    if instance.loop_source then
        cycle = loop_qn(project, instance)
        visible_qn = reaper.TimeMap2_timeToQN(project, visible.time_seconds)
    end
    local candidates = {}
    local function matching(point, projected_time)
        return time_matches(projected_time, visible.time_seconds) and point.value == visible.value
            and point.shape == visible.shape and point.tension == visible.tension
    end
    for _, point in ipairs(original) do
        local time = point.time_seconds
        local iteration = 0
        if cycle then
            local source_qn = reaper.TimeMap2_timeToQN(project, time)
            iteration = math.floor((visible_qn - source_qn) / cycle + 0.5)
            time = reaper.TimeMap2_QNToTime(project, source_qn + iteration * cycle)
        end
        if matching(point, time) then
            candidates[#candidates + 1] = {index = point.index, iteration = iteration}
        end
    end
    check(#candidates > 0, "REAPER did not identify this visible point in the automation pool source.")
    if #candidates == 1 then return candidates[1].index end
    table.sort(candidates, function(a, b)
        if a.iteration == b.iteration then return a.index < b.index end
        return a.iteration < b.iteration
    end)

    local preceding = 0
    for index = visible_index - 1, 0, -1 do
        local point = point_row(envelope, address, index)
        if not time_matches(point.time_seconds, visible.time_seconds) then break end
        if matching(point, point.time_seconds) then preceding = preceding + 1 end
    end
    check(candidates[preceding + 1], "The visible point is ambiguous in its automation pool source.")
    return candidates[preceding + 1].index
end

local function find_point(envelope, address, count, time, matches)
    local first, last = 0, count
    while first < last do
        local middle = (first + last) // 2
        local middle_time = point_row(envelope, address, middle).time_seconds
        if middle_time < time and not time_matches(middle_time, time) then
            first = middle + 1
        else
            last = middle
        end
    end
    for index = first, count - 1 do
        local row = point_row(envelope, address, index)
        if not time_matches(row.time_seconds, time) then break end
        if matches(row) then return index end
    end
end

local function require_points(envelope, item, count, changes, source, ignore_selected)
    local address = point_address(item, source)
    local matched = {}
    for _, requested in ipairs(changes) do
        local index = find_point(envelope, address, count, requested.time_seconds, function(row)
            return not matched[row.index] and same_point(row, requested, ignore_selected)
        end)
        check(index, "REAPER did not retain a required envelope point at its expected time and value.")
        matched[index] = true
    end
end

function tools.edit_track_envelope_points(project, args)
    common.check_revision(project, args.expected_revision, true)
    local envelope = resolved(project, args)
    local item = point_item(envelope, args)
    local instance = item >= 0 and item_row(envelope, item) or nil
    local insert = edit_array(args.insert, "insert")
    local update = edit_array(args.update, "update")
    local delete = edit_array(args.delete, "delete")
    local total = #insert + #update + #delete
    check(total > 0 and total <= max_operations, "Supply 1 to 1024 envelope point edits.")
    local changes = {}
    local referenced, removed = {}, {}
    local visible_count = reaper.CountEnvelopePointsEx(envelope, item)
    local original = source_points(envelope, item)
    local function remove(index)
        check(common.integer(index, 0, visible_count - 1), "The envelope point index is out of range.")
        if instance then index = source_index(project, envelope, instance, index, original) end
        check(not referenced[index], "Multiple edits address the same envelope source point.")
        referenced[index] = true
        removed[#removed + 1] = index
    end
    for _, point in ipairs(insert) do
        validate_point(point, instance, false)
        changes[#changes + 1] = point
    end
    for _, point in ipairs(update) do
        validate_point(point, instance, true)
        remove(point.index)
        changes[#changes + 1] = point
    end
    for _, index in ipairs(delete) do remove(index) end
    table.sort(removed, function(a, b) return a > b end)
    local untouched = {}
    for _, point in ipairs(original) do
        if not referenced[point.index] then untouched[#untouched + 1] = point end
    end

    local address = point_address(item, false)
    local source_address = point_address(item, true)
    local verify_undo = rollback_snapshot(project, args, instance and instance.pool_id)
    local result = common.edit(project, "MCP: Edit track envelope points", function()
        if not instance then
            -- Underlying indexes are stable until sorting. Descending deletes preserve all remaining indexes.
            for _, point in ipairs(update) do
                check(reaper.SetEnvelopePointEx(envelope, address, point.index, point.time_seconds, point.value,
                    point.shape, point.tension, point.selected, true), "REAPER rejected an envelope point update.")
            end
            local original_deletes = {}
            for _, index in ipairs(delete) do original_deletes[#original_deletes + 1] = index end
            table.sort(original_deletes, function(a, b) return a > b end)
            for _, index in ipairs(original_deletes) do
                check(reaper.DeleteEnvelopePointEx(envelope, address, index), "REAPER rejected an envelope point delete.")
            end
        else
            -- The same source point may occur more than once in the visible view.
            for _, index in ipairs(removed) do
                check(reaper.DeleteEnvelopePointEx(envelope, source_address, index),
                    "REAPER rejected an automation pool point delete.")
            end
        end
        for _, point in ipairs(instance and changes or insert) do
            check(reaper.InsertEnvelopePointEx(envelope, address, point.time_seconds, point.value,
                point.shape, point.tension, point.selected, true), "REAPER rejected an envelope point insertion.")
        end
        check(reaper.Envelope_SortPointsEx(envelope, item), "REAPER could not sort the envelope points.")
        local count = reaper.CountEnvelopePointsEx(envelope, item == -1 and item or item | full_source)
        check(count == #original + #insert - #delete, "REAPER returned an unexpected envelope source point count.")
        if instance then
            require_points(envelope, item, count, untouched, true, true)
            require_points(envelope, item, reaper.CountEnvelopePointsEx(envelope, item), changes, false, false)
        else
            for _, point in ipairs(changes) do untouched[#untouched + 1] = point end
            require_points(envelope, item, count, untouched, false, false)
        end
        return {inserted = #insert, updated = #update, deleted = #delete}
    end, nil, verify_undo)
    return finish(project, result)
end

return tools
