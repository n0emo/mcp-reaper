-- Stub only the REAPER API boundary; execute the generated startup script,
-- the real bridge, and the isolation/reaper_probe.lua fixtures in this process.
local here = debug.getinfo(1, "S").source:sub(2)
local root = assert(here:match("^(.*)/tests/fixtures/startup%-evidence/reaper_api%.lua$"))
local fake = dofile(root .. "/tests/fixtures/provider-contracts/fake_reaper.lua")
local state
reaper, state = fake.new()
state.guid_sequence = tonumber(os.getenv("STARTUP_EVIDENCE_FAKE_PID")) * 100

local ini, project_file, startup = arg[1], arg[2], arg[3]
local resource = assert(ini:match("^(.*)/reaper%.ini$"))
local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local mode = os.getenv("STARTUP_EVIDENCE_MODE")
local function write(path, content, append)
    local file = assert(io.open(path, append and "ab" or "wb"))
    assert(file:write(content))
    assert(file:close())
end
local function read(path)
    local file = assert(io.open(path, "rb"))
    local data = file:read("*a")
    file:close()
    return data
end
local function quote(path) return "'" .. path:gsub("'", "'\\''") .. "'" end

if mode == "lua_wrong_ini" then
    ini = resource .. "/outside.ini"
    write(ini, "[reaper]\nforeign=unchanged\n")
elseif mode == "lua_wrong_resource" then
    resource = resource .. "/different-resource"
    assert(os.execute("mkdir " .. quote(resource)))
elseif mode == "lua_wrong_project" or mode == "lua_wrong_bridge_project" then
    write(project_file .. ".other", "unrelated project\n")
    if mode == "lua_wrong_project" then project_file = project_file .. ".other" end
end
local project = state.add_project("fixture", project_file)
if mode == "lua_wrong_bridge_project" then
    local enumerate = reaper.EnumProjects
    reaper.EnumProjects = function(index, path)
        if index == 0 then return project.pointer, project_file .. ".other" end
        return enumerate(index, path)
    end
elseif mode == "lua_wrong_session" or mode == "lua_wrong_approval" then
    local json = dofile(root .. "/bridge/mcp_reaper_json.lua")
    if mode == "lua_wrong_session" then
        local rename = os.rename
        function os.rename(from, to)
            if to == scratch .. "/host-bridge.json" then
                local record = json.decode(read(from))
                record.session_id = ("f"):rep(32)
                write(from, json.encode(record))
            end
            return rename(from, to)
        end
    else
        local open = io.open
        function io.open(path, flags)
            if path == scratch .. "/fixture-approval.json" and flags == "rb" then
                local source = open(path, flags)
                if not source then return nil end
                local record = json.decode(source:read("*a"))
                source:close()
                record.nonce = ("f"):rep(32)
                local changed = assert(io.tmpfile())
                changed:write(json.encode(record))
                changed:seek("set")
                return changed
            end
            return open(path, flags)
        end
    end
end

function reaper.get_ini_file() return ini end
function reaper.GetResourcePath() return resource end
function reaper.GetProjectName() return project_file:match("([^/]+)$") end
function reaper.kbd_enumerateActions() return 0 end
reaper.JS_Window_OnCommand = nil
function reaper.TimeMap_GetTimeSigAtTime() return 7, 8, 120 end
function reaper.GetSetProjectNotes(_, write_notes) assert(not write_notes); return "" end
function reaper.GetProjectLength() return 20 end
function reaper.TimeMap2_timeToQN(_, time) return time * 2 end
function reaper.GetOS() return os.getenv("STARTUP_EVIDENCE_PLATFORM") or "Linux x86_64" end
function reaper.RecursiveCreateDirectory(path) return os.execute("mkdir -p -- " .. quote(path)) and 1 or 0 end
function reaper.file_exists(path)
    local file = io.open(path, "rb")
    if not file then return false end
    file:close()
    return true
end

local cached, startup_request_seen = {}, false
local function enumerate(path, index, directories)
    if index == -1 or not cached[path] then
        local pipe = assert(io.popen("ls -1Ap " .. quote(path) .. " 2>/dev/null"))
        local observed = {}
        for name in pipe:lines() do
            if (name:sub(-1) == "/") == directories then
                observed[#observed + 1] = directories and name:sub(1, -2) or name
            end
        end
        pipe:close()
        cached[path] = observed
    end
    return cached[path][index + 1]
end
function reaper.EnumerateFiles(path, index)
    if mode ~= "lua_artifacts" and index == -1 and startup_request_seen then
        cached[path] = {}
        return
    end
    if mode == "lua_wrong_session" then return nil end
    local name = enumerate(path, index, false)
    if mode ~= "lua_artifacts" and name and name:match("%.req$") then
        startup_request_seen = true
    end
    return name
end
function reaper.EnumerateSubdirectories(path, index) return enumerate(path, index, true) end

local edit_log = scratch .. "/fixture-edits"
local function edit(name)
    state.project_change_count = state.project_change_count + 1
    write(edit_log, name .. "\n", true)
end
function reaper.SetTempoTimeSigMarker(pointer)
    assert(pointer == project.pointer)
    edit("tempo")
    return true
end
function reaper.InsertTrackAtIndex(index)
    assert(index == 0 and state.active_project == project)
    state.add_track(project)
    edit("track")
end
function reaper.GetSetMediaTrackInfo_String(track, key, value, set)
    assert(state.object(track) and key == "P_NAME" and value ~= "" and set)
    edit("track_name")
    return true, value
end

if mode == "lua_artifacts" then
    local other_project = scratch .. "/other.rpp"
    write(other_project, '<REAPER_PROJECT 0.1 "7.0" 0\n>\n')
    state.add_project("other", other_project)
    local item = state.add_item(project)
    local take = state.add_take(item, "{18C2502A-642F-43C7-8578-97A86344ABCD}", state.add_source())
    local audio = state.add_take(item, "{28C2502A-642F-43C7-8578-97A86344ABCD}", state.add_source())
    state.object(take).midi = true
    function reaper.CountTrackMediaItems(track) return state.object(track) and 1 or 0 end
    function reaper.GetTrackMediaItem(_, index) if index == 0 then return item end end
    function reaper.GetTakeName(pointer) return pointer == take and "fixture MIDI" or "fixture audio" end
    function reaper.GetActiveTake() return take end
    function reaper.GetMediaItemTrack() return reaper.GetTrack(project.pointer, 0) end
    function reaper.GetMediaItemInfo_Value(_, key) return key == "D_LENGTH" and 20 or 0 end
    function reaper.GetMediaItemTakeInfo_Value(_, key) return key == "D_PLAYRATE" and 1 or 0 end
    -- Enough packed data for a multi-range lease read, including a terminal event.
    local event = string.pack("<i4Bs4", 1, 0, "\x90\x30\x7F")
    local packed = event:rep(8000) .. string.pack("<i4Bs4", 0, 0, "")
    write(scratch .. "/midi-source.bin", packed)
    function reaper.MIDI_GetAllEvts(pointer) assert(pointer == take); return true, packed end
    function reaper.CreateTakeAudioAccessor(pointer) assert(pointer == audio); return state.add_accessor() end
    function reaper.GetAudioAccessorStartTime() return 0 end
    function reaper.GetAudioAccessorEndTime() return 20 end
end

dofile(startup)
local deadline = os.clock() + 15
while os.clock() < deadline and not reaper.file_exists(scratch .. "/fixture-stop") do
    local pending = state.deferred
    state.deferred = {}
    state.time = state.time + 0.02
    for _, callback in ipairs(pending) do callback() end
    -- Keep this stub independent of external sleep children and bounded even
    -- if a regression prevents the launcher's normal cancellation.
    local next_turn = os.clock() + 0.01
    repeat until os.clock() >= next_turn
end
