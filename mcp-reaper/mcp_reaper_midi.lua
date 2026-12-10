local json, check, guid_pattern, item_guid, common = ...
local tools = {}
local max_operations = 1024
local max_raw_bytes = 256 * 1024
local max_export_bytes = 16 * 1024 * 1024
local max_export_block = 65536
local export_records_per_turn = 4096
local max_text_bytes = 16 * 1024
local max_text_page_hex = 4 * 1024 * 1024 - 64 * 1024
local safe_integer = 9007199254740991
local statuses = { [160] = true, [176] = true, [192] = true, [208] = true, [224] = true }

local function finite(value)
    return type(value) == "number" and value == value and math.abs(value) < math.huge
end

local function integer(value, minimum, maximum)
    return finite(value) and value % 1 == 0 and value >= minimum and value <= maximum
end

local function guid_filter(value)
    check(type(value) == "string" and value:match(guid_pattern), "Expected a REAPER GUID enclosed in braces.")
    return value:upper()
end

local function pagination(args)
    local offset = args.offset
    local limit = args.limit
    if offset == nil then offset = 0 end
    if limit == nil then limit = 128 end
    check(integer(offset, 0, math.huge), "offset must be a nonnegative integer.")
    check(integer(limit, 1, 256), "limit must be an integer from 1 to 256.")
    return offset, limit
end

local function utf8_name(name)
    local _, invalid = utf8.len(name)
    if not invalid then return name end
    local parts = {}
    while invalid do
        parts[#parts + 1] = name:sub(1, invalid - 1) .. utf8.char(0xfffd)
        name = name:sub(invalid + 1)
        _, invalid = utf8.len(name)
    end
    parts[#parts + 1] = name
    return table.concat(parts)
end

local function take_summary(track_guid, media_guid, item, take, take_guid)
    return {
        track_guid = track_guid,
        item_guid = media_guid,
        take_guid = take_guid,
        name = utf8_name(reaper.GetTakeName(take) or ""),
        active = reaper.GetActiveTake(item) == take,
        start_seconds = reaper.GetMediaItemInfo_Value(item, "D_POSITION"),
        length_seconds = reaper.GetMediaItemInfo_Value(item, "D_LENGTH"),
        loop_source = reaper.GetMediaItemInfo_Value(item, "B_LOOPSRC") ~= 0,
    }
end

local function visit_takes(project, track_filter, item_filter, include_non_midi, visit)
    for track_index = 0, reaper.CountTracks(project) - 1 do
        local track = reaper.GetTrack(project, track_index)
        local track_guid = reaper.GetTrackGUID(track)
        if not track_filter or track_guid:upper() == track_filter then
            for item_index = 0, reaper.CountTrackMediaItems(track) - 1 do
                local item = reaper.GetTrackMediaItem(track, item_index)
                local media_guid = item_guid(item)
                if (media_guid or include_non_midi) and (not item_filter or (media_guid and media_guid:upper() == item_filter)) then
                    for take_index = 0, reaper.CountTakes(item) - 1 do
                        local take = reaper.GetTake(item, take_index)
                        if take and (include_non_midi or reaper.TakeIsMIDI(take)) then
                            local ok, take_guid = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
                            if ok then
                                visit(track_guid, media_guid, item, take, take_guid)
                            end
                        end
                    end
                end
            end
        end
    end
end

local function resolve_take(project, requested_guid)
    local expected = guid_filter(requested_guid)
    local found, summary
    visit_takes(project, nil, nil, true, function(track_guid, media_guid, item, take, take_guid)
        if take_guid:upper() == expected then
            check(not found, "Take GUID is ambiguous in the active project.")
            found = take
            if media_guid and reaper.TakeIsMIDI(take) then
                summary = take_summary(track_guid, media_guid, item, take, take_guid)
            end
        end
    end)
    check(summary, "MIDI take GUID was not found in the active project.")
    return found, summary
end

function tools.list_midi_takes(project, args)
    local track_filter = args.track_guid
    local item_filter = args.item_guid
    if track_filter ~= nil then track_filter = guid_filter(track_filter) end
    if item_filter ~= nil then item_filter = guid_filter(item_filter) end
    local offset, limit = pagination(args)
    local takes = json.array()
    local total = 0
    visit_takes(project, track_filter, item_filter, false, function(track_guid, media_guid, item, take, take_guid)
        if total >= offset and #takes < limit then
            takes[#takes + 1] = take_summary(track_guid, media_guid, item, take, take_guid)
        end
        total = total + 1
    end)
    return { takes = takes, total = total }
end

local hex_bytes = {}
for value = 0, 255 do
    hex_bytes[string.char(value)] = string.format("%02x", value)
end

local function to_hex(bytes)
    return (bytes:gsub(".", hex_bytes))
end

local function from_hex(hex, limit, field)
    check(type(hex) == "string" and #hex <= limit * 2 and #hex % 2 == 0 and not hex:find("[^%x]"),
        field .. " must be an even-length hex string of at most " .. limit .. " decoded bytes.")
    return (hex:gsub("..", function(pair) return string.char(tonumber(pair, 16)) end))
end

local function raw_events(take)
    local ok, raw = reaper.MIDI_GetAllEvts(take)
    check(ok and type(raw) == "string", "REAPER could not read the packed MIDI events.")
    return raw
end

-- Read one packed header without relying on the operating system's native integer layout.
local function unpack_record(raw, cursor)
    check(#raw - cursor + 1 >= 9, "Packed MIDI has an incomplete record header.")
    local delta, flags, length, message_at = string.unpack("<i4BI4", raw, cursor)
    local next_record = message_at + length
    check(next_record <= #raw + 1, "Packed MIDI has an incomplete record message.")
    return delta, flags, message_at, next_record
end

local function scan_packed(raw, upper_bound, checkpoint)
    local position, cursor, flags, message_at, count = 0, 1, nil, nil, 0
    check(#raw > 0, "Packed MIDI requires a terminal record.")
    while cursor <= #raw do
        local delta
        delta, flags, message_at, cursor = unpack_record(raw, cursor)
        position = position + delta
        count = count + 1
        if upper_bound then
            check(position >= 0 and position <= upper_bound, "Packed MIDI event is outside the original source.")
        end
        if checkpoint and count % export_records_per_turn == 0 then checkpoint() end
    end
    check(integer(position, 0, safe_integer), "Packed MIDI has an invalid source end.")
    return position, flags, message_at, cursor, count
end

local function scan_raw(raw, upper_bound)
    local position, flags, message_at, cursor, count = scan_packed(raw, upper_bound)
    return { ppq = position, flags = flags, message = raw:sub(message_at, cursor - 1), record_count = count }
end

local function same_terminal(left, right)
    return left.ppq == right.ppq and left.flags == right.flags and left.message == right.message
end

local function nonempty_records(raw)
    local position, cursor = 0, 1
    return function()
        while cursor <= #raw do
            local delta, flags, message_at
            delta, flags, message_at, cursor = unpack_record(raw, cursor)
            position = position + delta
            if message_at < cursor or flags ~= 0 then
                return position, flags, raw:sub(message_at, cursor - 1)
            end
        end
    end
end

local function same_raw_messages(left, right)
    if left == right then return true end
    -- REAPER may remove redundant empty spacers when reconstructing the packed stream.
    local next_left, next_right = nonempty_records(left), nonempty_records(right)
    while true do
        local left_ppq, left_flags, left_message = next_left()
        local right_ppq, right_flags, right_message = next_right()
        if left_ppq ~= right_ppq or left_flags ~= right_flags or left_message ~= right_message then
            return false
        end
        if left_ppq == nil then return true end
    end
end

local function attachment_key(ppq, channel, pitch)
    return string.pack("<i8BB", ppq, channel, pitch)
end

local function edited_record(kind, attachments, ppq, message)
    local status = message:byte() or 0
    local ccbz = message:sub(1, 7) == "\xff\x0fCCBZ "
    if kind == "channel" then
        return (status >= 0xa0 and status < 0xf0) or ccbz
    elseif kind == "text_sysex" then
        local meta_type = message:byte(2) or 0
        return status == 0xf0 or (status == 0xff and meta_type >= 1 and meta_type <= 15 and not ccbz)
    end
    if status >= 0x80 and status < 0xa0 then return true end
    if message:sub(1, 7) == "\xff\x0fNOTE " then
        local channel_text, pitch_text = message:match("^NOTE (%d+) (%d+)", 3)
        local channel, pitch = tonumber(channel_text), tonumber(pitch_text)
        if integer(channel, 0, 15) and integer(pitch, 0, 127) then
            return attachments[attachment_key(ppq, channel + 1, pitch)]
        end
    end
    return false
end

local function verify_other_records(before, after, kind, before_attachments, after_attachments)
    local records = {}
    for ppq, flags, message in nonempty_records(before) do
        if not edited_record(kind, before_attachments, ppq, message) then
            local key = string.pack("<i8B", ppq, flags) .. message
            records[key] = (records[key] or 0) + 1
        end
    end
    local message_text = "REAPER changed unrelated MIDI records during the typed edit."
    for ppq, flags, message in nonempty_records(after) do
        if not edited_record(kind, after_attachments, ppq, message) then
            local key = string.pack("<i8B", ppq, flags) .. message
            local count = records[key]
            check(count, message_text)
            records[key] = count > 1 and count - 1 or nil
        end
    end
    check(next(records) == nil, message_text)
end

local function fnv1a(bytes, hash, first, last)
    for index = first or 1, last or #bytes do
        hash = (hash ~ bytes:byte(index)) * 0x100000001b3
    end
    return hash
end

local function revision_parts(project, take, summary)
    local identity = table.concat({
        tostring(project), summary.track_guid, summary.item_guid, summary.take_guid,
        tostring(reaper.GetProjectStateChangeCount(project)),
    }, "|")
    local geometry = string.pack("<ddddBB",
        summary.start_seconds, summary.length_seconds,
        reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS"),
        reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE"),
        summary.loop_source and 1 or 0, summary.active and 1 or 0)
    return identity, geometry
end

local function revision_seed(identity, geometry)
    return fnv1a(geometry, fnv1a(identity, 0xcbf29ce484222325))
end

local function revision(project, take, summary, raw)
    return string.format("%016x", fnv1a(raw, revision_seed(revision_parts(project, take, summary))))
end

local function export_state(project, take)
    check(reaper.ValidatePtr2(project, take, "MediaItem_Take*") and reaper.TakeIsMIDI(take),
        "The MIDI source take is no longer valid for this project.")
    local item = reaper.GetMediaItemTake_Item(take)
    local track = item and reaper.GetMediaItemTrack(item)
    local source = reaper.GetMediaItemTake_Source(take)
    local media_guid = item and item_guid(item)
    local ok, take_guid = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
    local track_guid = track and reaper.GetTrackGUID(track)
    check(ok and take_guid and media_guid and track_guid and source,
        "The MIDI source no longer has a complete take and owner identity.")
    local summary = take_summary(track_guid, media_guid, item, take, take_guid)
    local identity, geometry = revision_parts(project, take, summary)
    return {take = take, take_guid = take_guid, item = item, track = track, source = source,
        identity = identity, geometry = geometry}
end

local function verify_export(project, snapshot)
    local state = export_state(project, snapshot.take)
    check(state.item == snapshot.item and state.track == snapshot.track and state.source == snapshot.source
        and state.identity == snapshot.identity and state.geometry == snapshot.geometry,
        "The MIDI source or its take revision changed around the packed snapshot.")
end

local function capture_export(project, take, take_guid, check_project)
    check_project()
    local snapshot = export_state(project, take)
    check(snapshot.take_guid == take_guid, "The MIDI source take identity changed before capture.")
    -- This is the only full native read. No yield or raw-buffer processing
    -- separates it from the surrounding owner and metadata revision checks.
    local raw = raw_events(take)
    check_project()
    verify_export(project, snapshot)
    snapshot.raw = raw
    return snapshot
end

local function export_format(snapshot, checkpoint)
    local raw = snapshot.raw
    local _, _, _, _, count = scan_packed(raw, nil, checkpoint)
    local hash = revision_seed(snapshot.identity, snapshot.geometry)
    for first = 1, #raw, max_export_block do
        if first > 1 then checkpoint() end
        hash = fnv1a(raw, hash, first, math.min(first + max_export_block - 1, #raw))
    end
    return {kind = "reaper_packed_midi", take_guid = snapshot.take_guid,
        revision = string.format("%016x", hash), record_count = count}
end

local function check_revision(expected, current, required)
    if expected == nil and not required then return end
    check(type(expected) == "string" and #expected > 0, "expected_revision is required for a MIDI edit.")
    check(expected == current, "Stale MIDI revision. Read the take again before retrying.")
end

local function counts(take)
    local _, notes, channel, text = reaper.MIDI_CountEvts(take)
    check(notes and channel and text, "REAPER could not count MIDI events.")
    return { note = notes, channel = channel, text_sysex = text }
end

function tools.get_midi_take(project, args)
    local take, summary = resolve_take(project, args.take_guid)
    local raw = raw_events(take)
    local terminal = scan_raw(raw)
    local count = counts(take)
    summary.source_start_offset_seconds = reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS")
    summary.playrate = reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
    summary.note_count = count.note
    summary.channel_count = count.channel
    summary.text_sysex_count = count.text_sysex
    summary.source_end_ppq = terminal.ppq
    summary.revision = revision(project, take, summary, raw)
    return summary
end

function tools.convert_midi_positions(project, args)
    local take, summary = resolve_take(project, args.take_guid)
    local unit = args.unit
    check(unit == "ppq" or unit == "project_qn" or unit == "project_seconds" or unit == "item_qn",
        "Unknown MIDI position unit.")
    check(json.is_array(args.positions) and #args.positions >= 1 and #args.positions <= max_operations,
        "Expected an array of 1–1024 MIDI positions.")
    local item_start = reaper.TimeMap2_timeToQN(project, summary.start_seconds)
    local converted = json.array()
    for index, value in ipairs(args.positions) do
        check(finite(value), "MIDI positions must be finite numbers.")
        local ppq = value
        if unit == "project_seconds" then
            ppq = reaper.MIDI_GetPPQPosFromProjTime(take, value)
        elseif unit == "project_qn" then
            ppq = reaper.MIDI_GetPPQPosFromProjQN(take, value)
        elseif unit == "item_qn" then
            check(finite(item_start + value), "MIDI item quarter-note position is too large.")
            ppq = reaper.MIDI_GetPPQPosFromProjQN(take, item_start + value)
        end
        check(finite(ppq), "REAPER could not represent a MIDI tick position.")
        local project_qn = reaper.MIDI_GetProjQNFromPPQPos(take, ppq)
        local project_seconds = reaper.MIDI_GetProjTimeFromPPQPos(take, ppq)
        local item_qn = project_qn - item_start
        check(finite(project_qn) and finite(project_seconds) and finite(item_qn),
            "REAPER could not represent a converted MIDI position.")
        converted[index] = {
            ppq = ppq, project_qn = project_qn, project_seconds = project_seconds, item_qn = item_qn,
        }
    end
    return { take_guid = summary.take_guid, positions = converted }
end

local function read_note(take, index)
    local ok, selected, muted, start_ppq, end_ppq, channel, pitch, velocity = reaper.MIDI_GetNote(take, index)
    check(ok, "REAPER could not read MIDI note index " .. index .. ".")
    return {
        index = index, selected = selected, muted = muted, start_ppq = start_ppq, end_ppq = end_ppq,
        channel = channel + 1, pitch = pitch, velocity = velocity,
    }
end

local function read_channel(take, index)
    local ok, selected, muted, ppq, status, channel, data1, data2 = reaper.MIDI_GetCC(take, index)
    check(ok and statuses[status], "REAPER could not read a supported channel message at index " .. index .. ".")
    local shaped, shape, tension = reaper.MIDI_GetCCShape(take, index)
    check(shaped, "REAPER could not read the channel shape at index " .. index .. ".")
    return {
        index = index, selected = selected, muted = muted, ppq = ppq, status = status, channel = channel + 1,
        data1 = data1, data2 = (status == 192 or status == 208) and 0 or data2,
        shape = shape, tension = shape == 5 and tension or 0,
    }
end

local function text_type(value)
    return value == -1 or integer(value, 1, 15)
end

local function read_text(take, index)
    local ok, selected, muted, ppq, event_type, message = reaper.MIDI_GetTextSysexEvt(take, index)
    check(ok, "REAPER could not read MIDI text/SysEx index " .. index .. ".")
    if not text_type(event_type) then
        event_type, message = -2, ""
    end
    return {
        index = index, selected = selected, muted = muted, ppq = ppq,
        type = event_type, data_hex = to_hex(message),
    }
end

local readers = { note = read_note, channel = read_channel, text_sysex = read_text }

local function checked_kind(kind)
    check(readers[kind], "Unknown MIDI event family.")
    return kind
end

function tools.list_midi_events(project, args)
    local kind = checked_kind(args.kind)
    local offset, limit = pagination(args)
    local take, summary = resolve_take(project, args.take_guid)
    local token = revision(project, take, summary, raw_events(take))
    check_revision(args.expected_revision, token, false)
    local total = counts(take)[kind]
    local events = json.array()
    local text_hex_size = 0
    for index = offset, math.min(offset + limit, total) - 1 do
        local event = readers[kind](take, index)
        if kind == "text_sysex" then
            text_hex_size = text_hex_size + #event.data_hex
            check(text_hex_size <= max_text_page_hex, "This MIDI text/SysEx page is too large. Request fewer events.")
        end
        events[#events + 1] = event
    end
    return { take_guid = summary.take_guid, revision = token, kind = kind, total = total, events = events }
end

local function validate_event(kind, row, last_ppq)
    check(json.is_object(row), "Each MIDI event must be an object.")
    check(type(row.selected) == "boolean" and type(row.muted) == "boolean",
        "MIDI events require boolean selected and muted fields.")
    if kind == "note" then
        check(integer(row.start_ppq, 0, last_ppq) and integer(row.end_ppq, 0, last_ppq)
            and row.end_ppq > row.start_ppq, "MIDI notes require increasing integer ticks within the source.")
        check(integer(row.channel, 1, 16) and integer(row.pitch, 0, 127) and integer(row.velocity, 1, 127),
            "MIDI note channel, pitch or velocity is out of range.")
        return
    end

    check(integer(row.ppq, 0, last_ppq), "MIDI events require an integer tick within the source.")
    if kind == "channel" then
        check(statuses[row.status] and integer(row.channel, 1, 16)
            and integer(row.data1, 0, 127) and integer(row.data2, 0, 127),
            "MIDI channel status, channel or message data is invalid.")
        check((row.status ~= 192 and row.status ~= 208) or row.data2 == 0,
            "Program changes and channel pressure require data2 to be zero.")
        check(integer(row.shape, 0, 5) and finite(row.tension) and math.abs(row.tension) <= 1
            and (row.shape == 5 or row.tension == 0), "MIDI channel shape or tension is invalid.")
        check(row.status ~= 192 or row.shape == 0, "Program changes require shape and tension to be zero.")
    else
        check(text_type(row.type), "MIDI text/SysEx event type must be -1 or 1–15.")
        row.message = from_hex(row.data_hex, max_text_bytes, "data_hex")
        if row.type == -1 then
            check(row.message:byte(1) ~= 0xf0 and row.message:byte(-1) ~= 0xf7,
                "SysEx data_hex must contain the body without the F0 and F7 boundaries.")
        end
    end
end

local function edit_rows(value)
    if value == nil then return {} end
    check(json.is_array(value) and #value <= max_operations, "MIDI edit groups must be arrays of at most 1024 entries.")
    return value
end

local function validate_targets(take, kind, total, update, delete)
    local seen = {}
    local function claim(index)
        check(integer(index, 0, total - 1), "MIDI edit index is outside the requested event family.")
        check(not seen[index], "A MIDI event index can appear only once across update and delete.")
        seen[index] = true
        if kind == "text_sysex" then
            check(read_text(take, index).type ~= -2, "Use packed MIDI to edit opaque meta-events.")
        end
    end
    for _, row in ipairs(update) do claim(row.index) end
    for _, index in ipairs(delete) do claim(index) end
    return seen
end

local function note_key(row)
    local start_ppq = row.start_ppq == 0 and 0 or row.start_ppq
    local end_ppq = row.end_ppq == 0 and 0 or row.end_ppq
    return string.pack("<ddBBBBB", start_ppq, end_ppq, row.channel, row.pitch, row.velocity,
        row.selected and 1 or 0, row.muted and 1 or 0)
end

local function expected_notes(take, total, touched, update, insert)
    local expected = {}
    local before_attachments, after_attachments = {}, {}
    local function add(row)
        local key = note_key(row)
        expected[key] = (expected[key] or 0) + 1
    end
    for index = 0, total - 1 do
        local row = read_note(take, index)
        if touched[index] then
            before_attachments[attachment_key(row.start_ppq, row.channel, row.pitch)] = true
        else
            add(row)
        end
    end
    -- REAPER carries NOTE notation to the new tick and pitch when it moves its note.
    for _, row in ipairs(update) do
        add(row)
        after_attachments[attachment_key(row.start_ppq, row.channel, row.pitch)] = true
    end
    for _, row in ipairs(insert) do add(row) end
    return expected, before_attachments, after_attachments
end

local function verify_notes(take, total, expected)
    -- Same-pitch overlaps can change note-off pairing when REAPER sorts native messages.
    for index = 0, total - 1 do
        local key = note_key(read_note(take, index))
        local count = expected[key]
        check(count and count > 0, "REAPER could not retain the requested note positions and pairing.")
        expected[key] = count - 1
    end
end

local delete_event = {
    note = reaper.MIDI_DeleteNote,
    channel = reaper.MIDI_DeleteCC,
    text_sysex = reaper.MIDI_DeleteTextSysexEvt,
}

local function update_event(take, kind, row)
    local ok
    if kind == "note" then
        ok = reaper.MIDI_SetNote(take, row.index, row.selected, row.muted, row.start_ppq, row.end_ppq,
            row.channel - 1, row.pitch, row.velocity, true)
    elseif kind == "channel" then
        ok = reaper.MIDI_SetCC(take, row.index, row.selected, row.muted, row.ppq, row.status,
            row.channel - 1, row.data1, row.data2, true)
        ok = ok and reaper.MIDI_SetCCShape(take, row.index, row.shape, row.tension, true)
    else
        ok = reaper.MIDI_SetTextSysexEvt(take, row.index, row.selected, row.muted, row.ppq,
            row.type, row.message, true)
    end
    check(ok, "REAPER could not update MIDI event index " .. row.index .. ".")
end

local function insert_event(take, kind, row, index)
    local ok
    if kind == "note" then
        ok = reaper.MIDI_InsertNote(take, row.selected, row.muted, row.start_ppq, row.end_ppq,
            row.channel - 1, row.pitch, row.velocity, true)
    elseif kind == "channel" then
        ok = reaper.MIDI_InsertCC(take, row.selected, row.muted, row.ppq, row.status, row.channel - 1,
            row.data1, row.data2)
        -- With sorting disabled, the new channel event is appended at the next native index.
        ok = ok and reaper.MIDI_SetCCShape(take, index, row.shape, row.tension, true)
    else
        ok = reaper.MIDI_InsertTextSysexEvt(take, row.selected, row.muted, row.ppq, row.type, row.message)
    end
    check(ok, "REAPER could not insert a MIDI " .. kind .. " event.")
end

local function edit_source(project, take, description, original, typed, operation)
    if common.in_edit_group() then
        local ok, result = pcall(common.edit, project, description, operation)
        if not ok then
            if typed then reaper.MIDI_Sort(take) end
            error(result, 0)
        end
        return result
    end
    reaper.Undo_OnStateChangeEx2(project, "Prior project changes", -1, -1)
    reaper.Undo_BeginBlock2(project)
    local ok, result = pcall(operation)
    local restored = true
    if not ok then
        restored = pcall(function()
            -- End the temporary sort suppression before restoring the original byte order.
            if typed then reaper.MIDI_Sort(take) end
            check(reaper.MIDI_SetAllEvts(take, original) and raw_events(take) == original,
                "Could not restore the original packed MIDI events.")
        end)
    end
    reaper.Undo_EndBlock2(project, description, (ok or not restored) and -1 or 0)
    if not restored then
        error(tostring(result) .. " REAPER could not restore the original MIDI source. Use Undo.", 0)
    end
    if not ok then error(result, 0) end
    reaper.UpdateArrange()
    return result
end

function tools.edit_midi_events(project, args)
    local kind = checked_kind(args.kind)
    local insert, update, delete = edit_rows(args.insert), edit_rows(args.update), edit_rows(args.delete)
    local operations = #insert + #update + #delete
    check(operations >= 1 and operations <= max_operations, "Expected 1–1024 MIDI operations in total.")
    local take, summary = resolve_take(project, args.take_guid)
    local original = raw_events(take)
    check_revision(args.expected_revision, revision(project, take, summary, original), true)
    local terminal = scan_raw(original)
    local total = counts(take)[kind]
    for _, row in ipairs(insert) do validate_event(kind, row, terminal.ppq) end
    for _, row in ipairs(update) do validate_event(kind, row, terminal.ppq) end
    local touched = validate_targets(take, kind, total, update, delete)
    local expected, before_attachments, after_attachments
    if kind == "note" then
        expected, before_attachments, after_attachments = expected_notes(take, total, touched, update, insert)
    end
    table.sort(delete, function(a, b) return a > b end)

    local after = edit_source(project, take, "MCP: Edit MIDI events", original, true, function()
        reaper.MIDI_DisableSort(take)
        for _, row in ipairs(update) do update_event(take, kind, row) end
        for _, index in ipairs(delete) do
            check(delete_event[kind](take, index), "REAPER could not delete MIDI event index " .. index .. ".")
        end
        for index, row in ipairs(insert) do
            insert_event(take, kind, row, total - #delete + index - 1)
        end
        reaper.MIDI_Sort(take)
        local edited = raw_events(take)
        check(same_terminal(terminal, scan_raw(edited)), "REAPER changed the MIDI source terminal record.")
        local after_total = counts(take)[kind]
        check(after_total == total + #insert - #delete, "REAPER did not retain the requested MIDI events.")
        if expected then verify_notes(take, after_total, expected) end
        verify_other_records(original, edited, kind, before_attachments, after_attachments)
        return edited
    end)
    return {
        take_guid = summary.take_guid, revision = revision(project, take, summary, after),
        inserted_count = #insert, updated_count = #update, deleted_count = #delete,
    }
end

function tools.get_midi_raw(project, args)
    local take, summary = resolve_take(project, args.take_guid)
    local raw = raw_events(take)
    check(#raw <= max_raw_bytes, "The MIDI source exceeds the 262144-byte packed MIDI limit.")
    return {
        take_guid = summary.take_guid, revision = revision(project, take, summary, raw),
        byte_count = #raw, data_hex = to_hex(raw),
    }
end

function tools.replace_midi_raw(project, args)
    local take, summary = resolve_take(project, args.take_guid)
    local original = raw_events(take)
    check(#original <= max_raw_bytes, "The MIDI source exceeds the 262144-byte packed MIDI limit.")
    check_revision(args.expected_revision, revision(project, take, summary, original), true)
    local replacement = from_hex(args.data_hex, max_raw_bytes, "data_hex")
    local original_terminal = scan_raw(original)
    local terminal = scan_raw(replacement, original_terminal.ppq)
    check(same_terminal(original_terminal, terminal), "Packed MIDI must preserve the original terminal record.")
    local after = edit_source(project, take, "MCP: Replace packed MIDI", original, false, function()
        check(reaper.MIDI_SetAllEvts(take, replacement), "REAPER could not write the packed MIDI source.")
        local written = raw_events(take)
        check(#written <= max_raw_bytes, "The written MIDI source exceeds the packed MIDI limit.")
        check(same_terminal(terminal, scan_raw(written)) and same_raw_messages(replacement, written),
            "REAPER could not retain the requested packed MIDI records.")
        return written
    end)
    return {
        take_guid = summary.take_guid, revision = revision(project, take, summary, after), byte_count = #after,
    }
end

-- Shared private helpers for the artifact producer. The public tool function and
-- its legacy wire shape are unchanged.
tools.exports = {
    resolve_take = resolve_take,
    capture_export = capture_export,
    verify_export = verify_export,
    export_format = export_format,
    max_export_bytes = max_export_bytes,
    max_export_block = max_export_block,
}
common.midi_exports = tools.exports

return function(body)
    local request = json.decode(body)
    check(json.is_object(request) and type(request.tool) == "string" and json.is_object(request.arguments),
        "Expected a MIDI tool name and an arguments object.")
    local tool = tools[request.tool]
    check(tool, "Unknown MIDI bridge tool.")
    local project = reaper.EnumProjects(-1)
    check(project, "There is no active REAPER project.")
    return json.encode(tool(project, request.arguments))
end
