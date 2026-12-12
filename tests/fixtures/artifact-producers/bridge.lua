-- File-transport fixture which runs the real runtime, jobs, render certificate
-- writer and artifact producers. Only the REAPER API boundary is simulated.
local repository = assert(arg[0]:match("^(.*)/tests/fixtures/artifact%-producers/bridge%.lua$"))
local bridge, spool, fixture = repository .. "/bridge/", arg[1], arg[2]
local json = dofile(bridge .. "mcp_reaper_json.lua")
local function check(ok, message) if not ok then error(message or "fixture check failed", 0) end end
local function quote(path) return "'" .. path:gsub("'", "'\\''") .. "'" end
local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local bytes = file:read("*a")
    file:close()
    return bytes
end
local function publish(path, bytes)
    local temp = path .. ".tmp"
    local file = assert(io.open(temp, "wb"))
    assert(file:write(bytes))
    assert(file:close())
    assert(os.rename(temp, path))
end

local function list(path)
    local pipe = assert(io.popen("ls -1Ap " .. quote(path) .. " 2>/dev/null"))
    local entries = {}
    for row in pipe:lines() do entries[#entries + 1] = row end
    pipe:close()
    return entries
end

local enumerations = {}
local function enumerate(path, index, directories)
    if index == -1 then
        enumerations[path] = list(path)
        return
    end
    local seen = 0
    for _, name in ipairs(enumerations[path] or {}) do
        local is_directory = name:sub(-1) == "/"
        if is_directory == directories then
            if seen == index then return is_directory and name:sub(1, -2) or name end
            seen = seen + 1
        end
    end
end

local configuration = json.decode(assert(read(fixture .. "/configuration.json")))
local take_guid = "{C0000000-0000-0000-0000-000000000000}"
local item_guid = "{D0000000-0000-0000-0000-000000000000}"
local track_guid = "{E0000000-0000-0000-0000-000000000000}"
local master_guid = "{F0000000-0000-0000-0000-000000000000}"
local project, track, item, take, master = {}, {}, {}, {}, {}
local source = {}
local ext_state, next_guid, now = {}, 0, 0
local starts, reads, changes, observed = 0, 0, 0, 0
local paused, capture_change, capture_source_swap
local midi = assert(read(fixture .. "/packed-midi"))

reaper = {
    genGuid = function()
        next_guid = next_guid + 1
        return string.format("{00000000-0000-0000-0000-%012x}", next_guid)
    end,
    GetExtState = function(section, key) return ext_state[section .. "/" .. key] or "" end,
    SetExtState = function(section, key, value) ext_state[section .. "/" .. key] = value end,
    DeleteExtState = function(section, key) ext_state[section .. "/" .. key] = nil end,
    time_precise = function() return now end,
    GetAppVersion = function() return "7.0/producer-fixture" end,
    GetOS = function() return configuration.host end,
    GetResourcePath = function() return fixture end,
    RecursiveCreateDirectory = function(path)
        check(os.execute("umask 077; mkdir -p -- " .. quote(path)))
        return 1
    end,
    file_exists = function(path) return os.execute("test -f " .. quote(path)) == true end,
    EnumerateFiles = function(path, index) return enumerate(path, index, false) end,
    EnumerateSubdirectories = function(path, index) return enumerate(path, index, true) end,
    EnumProjects = function(index)
        if index == -1 or index == 0 then return project, fixture .. "/project.rpp" end
    end,
    GetMasterTrack = function(value) check(value == project); return master end,
    GetTrackGUID = function(value) return value == master and master_guid or track_guid end,
    GetProjectName = function() return "Producer fixture" end,
    GetProjectStateChangeCount = function(value) check(value == project); return changes end,
    CountTracks = function(value) check(value == project); return 1 end,
    GetTrack = function() return track end,
    CountTrackMediaItems = function() return 1 end,
    GetTrackMediaItem = function() return item end,
    GetSetMediaItemInfo_String = function(value) check(value == item); return true, item_guid end,
    GetSetMediaItemTakeInfo_String = function(value) check(value == take); return true, take_guid end,
    CountTakes = function() return 1 end,
    GetTake = function() return take end,
    TakeIsMIDI = function(value) return value == take end,
    GetTakeName = function() return "Packed MIDI fixture" end,
    GetActiveTake = function() return take end,
    GetMediaItemInfo_Value = function(_, key) return key == "D_LENGTH" and 1 or 0 end,
    GetMediaItemTakeInfo_Value = function(_, key) return key == "D_PLAYRATE" and 1 or 0 end,
    GetMediaItemTake_Item = function() return item end,
    GetMediaItemTrack = function() return track end,
    GetMediaItemTake_Source = function() return source end,
    ValidatePtr2 = function(pointer, value, kind)
        return pointer == project and value == take and kind == "MediaItem_Take*"
    end,
    MIDI_GetAllEvts = function(value)
        check(value == take)
        reads = reads + 1
        if capture_change then
            changes, capture_change = changes + 1, false
        end
        if capture_source_swap then
            source, capture_source_swap = {}, false
        end
        return true, midi
    end,
    ShowConsoleMsg = function(message) io.stderr:write(message) end,
}

local runtime, render_ids
local function load_runtime()
    local guid_pattern = "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
        .. "%-" .. ("%x"):rep(12) .. "}$"
    local common = assert(loadfile(bridge .. "mcp_reaper_track_common.lua"))(json, check, guid_pattern)
    runtime = assert(loadfile(bridge .. "mcp_reaper_runtime.lua"))(json, check, common, spool, bridge)
    local start = runtime.start_native_job
    runtime.start_native_job = function(...)
        local result = start(...)
        starts = starts + 1
        return result
    end
    assert(loadfile(bridge .. "mcp_reaper_render.lua"))(json, check, common, {}, runtime)
    render_ids = {}
    for name, certificate in pairs(configuration.renders) do
        local record = common.render_add_artifact(project, certificate.path, {
            bytes = certificate.bytes, sha256 = certificate.sha256, format = "WAVE",
            length_seconds = 3 / 48000, sample_rate = 48000, channels = 1, frame_count = 3,
        })
        render_ids[name] = record.artifact_id
    end
    runtime.tick()
end

local function observe()
    publish(fixture .. "/observed.json", json.encode({starts = starts, reads = reads,
        render_ids = render_ids, take_guid = take_guid, control_id = observed}))
end

load_runtime()
observe()
while not read(fixture .. "/stop") do
    local control_bytes = read(fixture .. "/control.json")
    if control_bytes then
        local control = json.decode(control_bytes)
        if control.id ~= observed then
            paused, capture_change, capture_source_swap = control.paused, control.capture_change, control.capture_source_swap
            if control.midi_path then midi = assert(read(control.midi_path)) end
            if control.reload then runtime.shutdown("bridge_replaced"); load_runtime() end
            observed = control.id
            observe()
        end
    end
    now = now + 0.02
    if not paused then runtime.tick() end
    for _, name in ipairs(list(runtime.directory)) do
        if name:match("^v2%-%d+%-%d+%-%d+%.req$") then
            local path = runtime.directory .. "/" .. name
            local body = assert(read(path)):match("^v013_json\n(.*)\n$")
            local ok, result = pcall(function()
                local request = json.decode(assert(body))
                return json.encode(runtime.dispatch(request.tool, request.arguments, request.target))
            end)
            observe()
            -- Retire the input before publishing. The client can immediately
            -- clean every request file once it observes the reply.
            assert(os.remove(path))
            publish(path:gsub("%.req$", ".res"), (ok and "ok\n" or "error\n") .. tostring(result))
        end
    end
    os.execute("sleep 0.01")
end
runtime.shutdown()
