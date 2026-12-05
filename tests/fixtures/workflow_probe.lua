local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local root = assert(os.getenv("MCP_REAPER_SOURCE_DIR"))
local json = dofile(root .. "/bridge/mcp_reaper_json.lua")

local function publish(name, rows)
    local file = assert(io.open(scratch .. "/" .. name .. ".tmp", "wb"))
    assert(file:write(json.encode(rows)))
    assert(file:close())
    assert(os.rename(scratch .. "/" .. name .. ".tmp", scratch .. "/" .. name))
end

local function requested(name)
    local path = scratch .. "/" .. name .. ".request"
    local file = io.open(path, "rb")
    if not file then return false end
    file:close()
    os.remove(path)
    return true
end

assert(reaper.GetProjectName(0) == "MCP workflow test.rpp")
assert(reaper.CountTracks(0) == 0)
reaper.InsertTrackAtIndex(0, false)
reaper.InsertTrackAtIndex(1, false)
local source_track, other_track = reaper.GetTrack(0, 0), reaper.GetTrack(0, 1)
assert(reaper.GetSetMediaTrackInfo_String(source_track, "P_NAME", "Signal Δ", true))
assert(reaper.GetSetMediaTrackInfo_String(other_track, "P_NAME", "Edits", true))
local project = reaper.EnumProjects(-1)
publish("ready", {track_guid = reaper.GetTrackGUID(source_track), other_track_guid = reaper.GetTrackGUID(other_track)})

local function snapshot()
    local rows = json.array()
    for index = 0, reaper.CountMediaItems(project) - 1 do
        local item = reaper.GetMediaItem(project, index)
        local _, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
        local _, notes = reaper.GetSetMediaItemInfo_String(item, "P_NOTES", "", false)
        local takes = json.array()
        for take_index = 0, reaper.CountTakes(item) - 1 do
            local take = reaper.GetTake(item, take_index)
            local _, take_guid = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
            local source = reaper.GetMediaItemTake_Source(take)
            takes[#takes + 1] = {
                take_guid = take_guid, name = reaper.GetTakeName(take),
                path = source and reaper.GetMediaSourceFileName(source), midi = reaper.TakeIsMIDI(take),
                active = take == reaper.GetActiveTake(item),
                source_offset_seconds = reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS"),
                play_rate = reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE"),
                markers = reaper.GetTakeNumStretchMarkers(take), fx = reaper.TakeFX_GetCount(take),
            }
        end
        rows[#rows + 1] = {
            item_guid = guid, track_guid = reaper.GetTrackGUID(reaper.GetMediaItemTrack(item)), notes = notes,
            start_seconds = reaper.GetMediaItemInfo_Value(item, "D_POSITION"),
            length_seconds = reaper.GetMediaItemInfo_Value(item, "D_LENGTH"), takes = takes,
            selected = reaper.IsMediaItemSelected(item),
        }
    end
    local editor = reaper.MIDIEditor_GetActive()
    local editor_take = editor and reaper.MIDIEditor_GetTake(editor)
    local editor_guid
    if editor_take then
        local _, guid = reaper.GetSetMediaItemTakeInfo_String(editor_take, "GUID", "", false)
        editor_guid = guid
    end
    return {items = rows, editor_take_guid = editor_guid, transport_state = reaper.GetPlayStateEx(project),
        cursor = reaper.GetCursorPositionEx(project), repeat_enabled = reaper.GetSetRepeatEx(project, -1) == 1}
end

local function poll()
    if requested("snapshot") then publish("snapshot", snapshot()) end
    if requested("undo") then publish("undo", {ok = reaper.Undo_DoUndo2(project) > 0}) end
    if requested("redo") then publish("redo", {ok = reaper.Undo_DoRedo2(project) > 0}) end
    reaper.defer(poll)
end
poll()
