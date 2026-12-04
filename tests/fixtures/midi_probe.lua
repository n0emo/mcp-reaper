local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local separator = package.config:sub(1, 1)

local function path(name)
    return scratch .. separator .. name
end

local function publish(name, content)
    local temporary = path(name .. ".tmp")
    local file = assert(io.open(temporary, "wb"))
    assert(file:write(content))
    assert(file:close())
    assert(os.rename(temporary, path(name)))
end

local function hex(bytes)
    return (bytes:gsub(".", function(byte)
        return string.format("%02x", byte:byte())
    end))
end

local function get_item_guid(item)
    local ok, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
    assert(ok)
    return guid
end

local function get_take_guid(take)
    local ok, guid = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
    assert(ok)
    return guid
end

local function name_take(take, name)
    assert(reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", name, true))
end

local function report_error(message)
    io.stderr:write(debug.traceback(message, 2), "\n")
    io.stderr:flush()
end

assert(reaper.GetProjectName(0) == "MCP MIDI test.rpp", "The private test project must be active")
assert(reaper.CountTracks(0) == 0, "The test project must start empty")
reaper.Undo_BeginBlock2(0)
assert(reaper.SetTempoTimeSigMarker(0, -1, 0, -1, -1, 120, 4, 4, false))
assert(reaper.SetTempoTimeSigMarker(0, -1, 3, -1, -1, 73, 0, 0, false))

reaper.InsertTrackAtIndex(0, false)
local track = assert(reaper.GetTrack(0, 0))
assert(reaper.GetSetMediaTrackInfo_String(track, "P_NAME", "Synth Δ 漢字", true))
local item = assert(reaper.CreateNewMIDIItemInProj(track, 2, 8, false))
local take = assert(reaper.GetActiveTake(item))
name_take(take, "Melodía Δ 漢字")
assert(reaper.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS", 0.375))
assert(reaper.SetMediaItemTakeInfo_Value(take, "D_PLAYRATE", 1.25))
assert(reaper.SetMediaItemInfo_Value(item, "B_LOOPSRC", 1))

for index = 0, 3 do
    local start_ppq = 240 * (index + 1)
    assert(reaper.MIDI_InsertNote(take, false, false, start_ppq, start_ppq + 60,
        index, 60 + index, 90 + index, true))
end
reaper.MIDI_Sort(take)

local alternate = assert(reaper.AddTakeToMediaItem(item))
assert(reaper.SetMediaItemTake_Source(alternate, reaper.GetMediaItemTake_Source(take)))
assert(reaper.TakeIsMIDI(alternate))
name_take(alternate, "Alternativa 日本語")

local audio = assert(reaper.AddTakeToMediaItem(item))
local audio_source = assert(reaper.PCM_Source_CreateFromFile(path("silence.wav")))
assert(reaper.SetMediaItemTake_Source(audio, audio_source))
assert(not reaper.TakeIsMIDI(audio))
name_take(audio, "Audio")
reaper.SetActiveTake(take)

reaper.InsertTrackAtIndex(1, false)
local other_track = assert(reaper.GetTrack(0, 1))
local other_item = assert(reaper.CreateNewMIDIItemInProj(other_track, 0, 1, false))
local other_take = assert(reaper.GetActiveTake(other_item))
name_take(other_take, "Empty")
reaper.SetOnlyTrackSelected(other_track)
reaper.SetMediaItemSelected(item, false)
reaper.SetMediaItemSelected(other_item, true)
reaper.Undo_EndBlock2(0, "Seed MIDI integration fixture", -1)

local main_take_guid = get_take_guid(take)
publish("ready", table.concat({
    reaper.GetTrackGUID(track), get_item_guid(item), main_take_guid,
    get_take_guid(alternate), get_take_guid(audio),
    reaper.GetTrackGUID(other_track), get_item_guid(other_item), get_take_guid(other_take),
}, "\t"))

local function find_fixture_take()
    -- Undo can recreate the take, so look it up afresh by GUID.
    local item = assert(reaper.GetTrackMediaItem(reaper.GetTrack(0, 0), 0))
    for index = 0, reaper.GetMediaItemNumTakes(item) - 1 do
        local candidate = reaper.GetTake(item, index)
        if get_take_guid(candidate) == main_take_guid then
            return item, candidate
        end
    end
    error("Cannot find the main fixture take")
end

local function append_row(rows, ...)
    local values = table.pack(...)
    for index = 1, values.n do
        local value = values[index]
        if type(value) == "number" then
            values[index] = string.format("%.17g", value)
        else
            values[index] = tostring(value)
        end
    end
    rows[#rows + 1] = table.concat(values, "\t")
end

local function snapshot()
    local item, take = find_fixture_take()
    local ok, raw = reaper.MIDI_GetAllEvts(take, "")
    assert(ok)
    local _, notes, channels, messages = reaper.MIDI_CountEvts(take)
    local rows = {}
    append_row(rows, "raw", hex(raw))
    append_row(rows, "counts", notes, channels, messages)
    append_row(rows, "ui", get_take_guid(assert(reaper.GetActiveTake(item))),
        reaper.CountSelectedMediaItems(0), reaper.IsMediaItemSelected(item),
        reaper.MIDIEditor_GetActive() ~= nil)
    for index = 0, notes - 1 do
        local found, selected, muted, start_ppq, end_ppq, channel, pitch, velocity = reaper.MIDI_GetNote(take, index)
        assert(found)
        append_row(rows, "note", index, start_ppq, end_ppq, channel + 1, pitch, velocity, selected, muted)
    end
    for index = 0, channels - 1 do
        local found, selected, muted, ppq, status, channel, data1, data2 = reaper.MIDI_GetCC(take, index)
        assert(found)
        local has_shape, shape, tension = reaper.MIDI_GetCCShape(take, index)
        assert(has_shape)
        append_row(rows, "channel", index, ppq, status, channel + 1, data1, data2, shape, tension, selected, muted)
    end
    for index = 0, messages - 1 do
        local found, selected, muted, ppq, kind, message = reaper.MIDI_GetTextSysexEvt(take, index)
        assert(found)
        append_row(rows, "text_sysex", index, ppq, kind, hex(message), selected, muted)
    end

    local item_qn = reaper.TimeMap2_timeToQN(0, reaper.GetMediaItemInfo_Value(item, "D_POSITION"))
    for _, ppq in ipairs({ 3456.75, -24.5, 1920.125 }) do
        local qn = reaper.MIDI_GetProjQNFromPPQPos(take, ppq)
        append_row(rows, "timing", ppq, qn, reaper.MIDI_GetProjTimeFromPPQPos(take, ppq), qn - item_qn)
    end
    publish("snapshot", table.concat(rows, "\n"))
end

local function service_requests()
    if os.remove(path("rename.request")) then
        assert(reaper.GetSetMediaTrackInfo_String(reaper.GetTrack(0, 0), "P_NAME", "Renamed Δ", true))
        reaper.Undo_OnStateChangeEx2(0, "Rename fixture track", 1, -1)
        publish("renamed", "ok")
    end
    if os.remove(path("undo.request")) then
        publish("undone", tostring(reaper.Undo_DoUndo2(0)))
    end
    if os.remove(path("redo.request")) then
        publish("redone", tostring(reaper.Undo_DoRedo2(0)))
    end
    if os.remove(path("snapshot.request")) then
        snapshot()
    end
end

local function poll()
    if xpcall(service_requests, report_error) then
        reaper.defer(poll)
    end
end

poll()
