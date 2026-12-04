local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local root = assert(os.getenv("MCP_REAPER_SOURCE_DIR"))
local json = dofile(root .. "/bridge/mcp_reaper_json.lua")
local function publish(name, value)
    local f = assert(io.open(scratch .. "/" .. name .. ".tmp", "wb"))
    assert(f:write(value)); assert(f:close())
    assert(os.rename(scratch .. "/" .. name .. ".tmp", scratch .. "/" .. name))
end
assert(reaper.GetProjectName(0) == "MCP tracks test.rpp")
assert(reaper.CountTracks(0) == 0)
reaper.InsertTrackAtIndex(0, false)
local track = reaper.GetTrack(0, 0)
assert(reaper.GetSetMediaTrackInfo_String(track, "P_NAME", "Seed Δ 漢字", true))
local item = assert(reaper.CreateNewMIDIItemInProj(track, 0, 2, false))
local take = assert(reaper.GetActiveTake(item))
assert(reaper.MIDI_InsertNote(take, false, false, 0, 960, 0, 60, 90, false))
publish("ready", reaper.GetTrackGUID(track))
local function exists(name)
    local f = io.open(scratch .. "/" .. name .. ".request", "rb")
    if f then f:close(); os.remove(scratch .. "/" .. name .. ".request"); return true end
end
local function snapshot()
    local tracks = json.array()
    for i = 0, reaper.CountTracks(0) - 1 do
        local t = reaper.GetTrack(0, i)
        local _, name = reaper.GetTrackName(t)
        local fx = json.array()
        for j = 0, reaper.TrackFX_GetCount(t) - 1 do
            local _, fxname = reaper.TrackFX_GetFXName(t, j, "")
            fx[#fx + 1] = {guid=reaper.TrackFX_GetFXGUID(t,j), name=fxname,
                enabled=reaper.TrackFX_GetEnabled(t,j), offline=reaper.TrackFX_GetOffline(t,j)}
        end
        tracks[#tracks + 1] = {guid=reaper.GetTrackGUID(t),name=name,fx=fx,
            volume=reaper.GetMediaTrackInfo_Value(t,"D_VOL"), pan=reaper.GetMediaTrackInfo_Value(t,"D_PAN"),
            mute=reaper.GetMediaTrackInfo_Value(t,"B_MUTE"), sends=reaper.GetTrackNumSends(t,0),
            receives=reaper.GetTrackNumSends(t,-1), items=reaper.CountTrackMediaItems(t)}
    end
    return json.encode({tracks=tracks, debug_hook=debug.gethook() ~= nil})
end
local function poll()
    if exists("snapshot") then publish("snapshot", snapshot()) end
    if exists("undo") then reaper.Undo_DoUndo2(0); publish("undo", "ok") end
    if exists("redo") then reaper.Undo_DoRedo2(0); publish("redo", "ok") end
    reaper.defer(poll)
end
poll()
