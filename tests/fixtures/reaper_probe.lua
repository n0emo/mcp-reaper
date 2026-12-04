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

assert(reaper.CountTracks(0) == 0, "The test project must start empty")
assert(reaper.SetTempoTimeSigMarker(0, -1, 0, -1, -1, 120, 7, 8, false))
reaper.InsertTrackAtIndex(0, false)
local track = assert(reaper.GetTrack(0, 0))
assert(reaper.GetSetMediaTrackInfo_String(track, "P_NAME", "Synth Δ 漢字", true))
publish("ready", reaper.GetTrackGUID(track))

local function snapshot()
    local item_count = reaper.CountTrackMediaItems(track)
    local rows = { tostring(item_count) }
    for index = 0, item_count - 1 do
        local item = reaper.GetTrackMediaItem(track, index)
        local take = assert(reaper.GetActiveTake(item))
        assert(reaper.TakeIsMIDI(take))
        local position = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
        local length = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
        local _, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
        local _, note_count = reaper.MIDI_CountEvts(take)
        rows[#rows + 1] = table.concat({
            guid, position, length, reaper.TimeMap2_timeToQN(0, position), note_count,
        }, "\t")
        for note_index = 0, note_count - 1 do
            local ok, _, _, start_ppq, end_ppq, channel, pitch, velocity = reaper.MIDI_GetNote(take, note_index)
            assert(ok)
            rows[#rows + 1] = table.concat({
                pitch, velocity, channel + 1,
                reaper.MIDI_GetProjQNFromPPQPos(take, start_ppq),
                reaper.MIDI_GetProjQNFromPPQPos(take, end_ppq),
            }, "\t")
        end
    end
    publish("snapshot", table.concat(rows, "\n"))
end

local function poll()
    if os.remove(path("snapshot.request")) then
        snapshot()
    end
    reaper.defer(poll)
end

poll()
