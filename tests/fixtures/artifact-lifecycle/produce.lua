-- Production-Lua artifact producer driver for tests/artifact_lifecycle.rs.
--
-- This is not a reimplementation of the producer. It loads the shipped
-- bridge/mcp_reaper_artifacts.lua and bridge/mcp_reaper_runtime_store.lua with a
-- fake REAPER API boundary, drives one lifecycle mode, and writes a JSON result
-- file for the Rust harness. No native REAPER is started.
local here = arg and arg[0] or ""
local project = here:match("^(.*)/tests/fixtures/artifact%-lifecycle/produce%.lua$")
if not project then
    io.stderr:write("produce.lua must be run from the repository tree\n")
    os.exit(2)
end
local BRIDGE = project .. "/bridge"
package.path = BRIDGE .. "/?.lua;" .. package.path

local json = dofile(BRIDGE .. "/mcp_reaper_json.lua")

local function fail(message) error(message, 0) end
local function check(value, message) if not value then fail(message or "check failed") end end
local function quote(path) return "'" .. path:gsub("'", "'\\''") .. "'" end
local function shell(command)
    local ok, kind, code = os.execute(command)
    return ok == true or ok == 0 or code == 0
end
local function exists(path) return shell("test -e " .. quote(path)) end
local function directory_exists(path) return shell("test -d " .. quote(path)) end
local function mkdir(path) check(shell("mkdir -p -- " .. quote(path)), "mkdir failed: " .. path) end
local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local value = file:read("*a")
    file:close()
    return value
end
local function read_json(path)
    local value = read(path)
    if not value or value == "" then return nil end
    local ok, decoded = pcall(json.decode, value)
    return ok and decoded or nil
end
local function list(path)
    local rows = {}
    local pipe = io.popen("ls -1Ap " .. quote(path) .. " 2>/dev/null", "r")
    if pipe then
        for name in pipe:lines() do rows[#rows + 1] = name end
        pipe:close()
    end
    return rows
end

local enumerations = {}
local function enumerate(path)
    if enumerations[path] then return enumerations[path] end
    local rows = {}
    for _, name in ipairs(list(path)) do
        rows[#rows + 1] = {name = name:sub(-1) == "/" and name:sub(1, -2) or name,
                           directory = name:sub(-1) == "/"}
    end
    enumerations[path] = rows
    return rows
end
local function enumerate_kind(path, index, directories)
    if index == -1 then enumerations[path] = nil; return end
    local seen = 0
    for _, row in ipairs(enumerate(path)) do
        if row.directory == directories then
            if seen == index then return row.name end
            seen = seen + 1
        end
    end
end

local guids = 0
local function new_guid()
    guids = guids + 1
    local value = string.format("%032x", guids)
    return "{" .. value:sub(1, 8) .. "-" .. value:sub(9, 12) .. "-" .. value:sub(13, 16)
        .. "-" .. value:sub(17, 20) .. "-" .. value:sub(21, 32) .. "}"
end

local project_guid = "{a0000000-0000-0000-0000-000000000000}"
local track_guid = "{b0000000-0000-0000-0000-000000000000}"
local take_guid = "{c0000000-0000-0000-0000-000000000000}"
local master_guid = "{d0000000-0000-0000-0000-000000000000}"

reaper = {
    genGuid = new_guid,
    time_precise = function() return os.clock() end,
    GetExtState = function() return "" end,
    SetExtState = function() return true end,
    GetAppVersion = function() return "7.0-test" end,
    GetOS = function() return "Linux x86_64" end,
    RecursiveCreateDirectory = function(path) mkdir(path); return 1 end,
    file_exists = exists,
    EnumerateSubdirectories = function(path, index) return enumerate_kind(path, index, true) end,
    EnumerateFiles = function(path, index) return enumerate_kind(path, index, false) end,
    EnumProjects = function(index) if index == -1 or index == 0 then return "project", "/tmp/test.rpp" end end,
    GetMasterTrack = function() return "master" end,
    GetTrackGUID = function(track) return track == "master" and master_guid or track_guid end,
    GetProjectName = function() return "Artifact lifecycle test" end,
    GetProjectStateChangeCount = function() return 0 end,
    CountTracks = function() return 1 end,
    GetTrack = function() return "track" end,
    CountMediaItems = function() return 0 end,
    CountTakes = function() return 1 end,
    GetTake = function() return "take" end,
    TakeIsMIDI = function() return false end,
    GetMediaItemTake_Source = function() return "source" end,
    GetSetMediaItemInfo_String = function() return true, project_guid end,
    GetSetMediaItemTakeInfo_String = function(take, key, value, set)
        if set then return true end
        return true, take_guid
    end,
    MIDI_GetAllEvts = function() return true, "" end,
    GetAudioAccessorStartTime = function() return 0 end,
    GetAudioAccessorEndTime = function() return 0 end,
    CreateTakeAudioAccessor = function() return "accessor" end,
    CreateTrackAudioAccessor = function() return "accessor" end,
    DestroyAudioAccessor = function() end,
    AudioAccessorStateChanged = function() return false end,
}

local guid_pattern = "^{" .. ("%x"):rep(8) .. ("%-" .. ("%x"):rep(4)):rep(3)
    .. "%-" .. ("%x"):rep(12) .. "}$"
local common = assert(loadfile(BRIDGE .. "/mcp_reaper_track_common.lua"))(json, check, guid_pattern)

local options = {}
local index = 1
while index <= #arg do
    local name = arg[index]
    if name:sub(1, 2) == "--" and arg[index + 1] then
        options[name:sub(3)] = arg[index + 1]
        index = index + 2
    else
        index = index + 1
    end
end
local root = assert(options.root, "missing --root")
local mode = assert(options.mode, "missing --mode")
local result_path = assert(options.result, "missing --result")
local instance_id = options.instance or ("1"):rep(32)
local session_id = options.session or ("2"):rep(32)
local project_id = options.project or ("3"):rep(32)
local job_id = options.job or (instance_id .. "-" .. ("4"):rep(32))

local function safe(value)
    local kind = type(value)
    if kind == "string" or kind == "number" or kind == "boolean" then return value end
    if value == json.null then return json.null end
    if kind ~= "table" then return tostring(value) end
    if json.is_array(value) then
        local rows = json.array()
        for _, row in ipairs(value) do rows[#rows + 1] = safe(row) end
        return rows
    end
    local object = {}
    for key, row in pairs(value) do
        if type(key) == "string" then object[key] = safe(row) end
    end
    return object
end

local did_emit = false
local function emit(value)
    did_emit = true
    local encoded = json.encode(safe(value))
    -- Publish the result atomically only after the bytes are flushed. The Rust
    -- harness may observe the path as soon as it exists; it must never see an
    -- empty/truncated JSON file before the keepalive child blocks on stdin.
    local temporary = result_path .. ".tmp"
    local file = assert(io.open(temporary, "wb"))
    assert(file:write(encoded), "could not write artifact lifecycle result")
    assert(file:flush(), "could not flush artifact lifecycle result")
    assert(file:close(), "could not close artifact lifecycle result")
    assert(os.rename(temporary, result_path), "could not publish artifact lifecycle result")
end

local function outcome(ok, value)
    if ok then emit(value) else emit({ok = false, error = tostring(value)}) end
end

local ok, failure = pcall(function()
    local store = assert(loadfile(BRIDGE .. "/mcp_reaper_runtime_store.lua"))(
        json, check, root, instance_id, session_id, false)
    local runtime = {
        session_id = session_id,
        project_id = function() return project_id end,
        directory = store.directory,
    }
    local context = {
        store = store, runtime = runtime, instance_id = instance_id, session_id = session_id,
        source_directory = BRIDGE .. "/",
        new_id = function() return new_guid():gsub("[{}%-]", ""):lower() end,
        target_project = function() return {pointer = "project", id = project_id} end,
        workflow_handler = function() return function() error("legacy handler unexpectedly called") end end,
    }
    check(store.heartbeat(false), "instance heartbeat publish failed")
    local artifacts = assert(loadfile(BRIDGE .. "/mcp_reaper_artifacts.lua"))(json, check, common, context)
    local owner = {instance_id = instance_id, session_id = session_id,
        project_id = project_id, job_id = job_id}
    local reserved = tonumber(options.bytes) or 8
    local artifact_id = options.artifact
    local payload = string.rep("A", reserved)
    local function binary_format() return {kind = "binary", media_type = "application/octet-stream"} end
    local function directory(id) return store.artifact_directory(id) end
    local function snapshot(id)
        local path = directory(id)
        return {
            artifact_id = id,
            directory = path,
            directory_exists = directory_exists(path),
            files = json.array(list(path)),
            reservation = read_json(path .. "/reservation.json"),
            staged = read_json(path .. "/staged.json"),
            record = read_json(path .. "/record.json"),
            payload = read(path .. "/payload"),
            part = read(path .. "/payload.part"),
        }
    end

    if mode == "begin" then
        local sink = artifacts.begin_sink("project", {
            artifact_id = artifact_id, owner = owner,
            reserved_bytes = reserved, expected_bytes = reserved, format = binary_format(),
        })
        local value = snapshot(sink.artifact_id)
        value.ok = true
        value.writer_id = sink.artifact_id
        emit(value)
        return
    elseif mode == "abort" then
        local sink = artifacts.begin_sink("project", {
            artifact_id = artifact_id, owner = owner,
            reserved_bytes = reserved, expected_bytes = reserved, format = binary_format(),
        })
        sink:append("z")
        local id = sink.artifact_id
        sink:abort()
        emit({ok = true, artifact_id = id, directory = directory(id),
              directory_exists = directory_exists(directory(id)),
              files = json.array(list(directory(id))), reservation_exists =
                  exists(directory(id) .. "/reservation.json")})
        return
    elseif mode == "finish" then
        local sink = artifacts.begin_sink("project", {
            artifact_id = artifact_id, owner = owner,
            reserved_bytes = #payload, expected_bytes = #payload, format = binary_format(),
        })
        sink:append(payload)
        local descriptor = sink:finish(options.sha or nil, false)
        local value = snapshot(descriptor.artifact_id)
        value.ok = true
        value.descriptor = descriptor
        emit(value)
        return
    elseif mode == "digest_mismatch" then
        local sink = artifacts.begin_sink("project", {
            artifact_id = artifact_id, owner = owner,
            reserved_bytes = #payload, expected_bytes = #payload, format = binary_format(),
        })
        sink:append(payload)
        local descriptor = sink:finish(string.rep("a", 64), false)
        local value = snapshot(descriptor.artifact_id)
        value.ok = true
        value.descriptor = descriptor
        value.actual_sha256 = nil
        emit(value)
        return
    elseif mode == "binary_job_complete" or mode == "binary_job_failed" then
        local record = {job_id = job_id}
        local job = {record = record}
        local api = {}
        artifacts.attach_job_api(api, "project", job, record)
        local id = api.artifact_begin(#payload)
        api.artifact_append(id, payload)
        local descriptor = api.artifact_finish(id)
        artifacts.finalize_job(job, mode == "binary_job_complete" and "completed" or "failed")
        local value = snapshot(descriptor.artifact_id)
        value.ok = true
        value.descriptor = descriptor
        value.finalized = mode == "binary_job_complete" and "completed" or "failed"
        emit(value)
        return
    elseif mode == "abort64" then
        local count = tonumber(options.count) or 64
        local ids = {}
        for _ = 1, count do
            local sink = artifacts.begin_sink("project", {
                owner = owner, reserved_bytes = 1, expected_bytes = 1, format = binary_format(),
            })
            sink:append("x")
            ids[#ids + 1] = sink.artifact_id
            sink:abort()
        end
        local before = #list(store.artifacts_directory)
        local ok_begin, sink = pcall(artifacts.begin_sink, "project", {
            owner = owner, reserved_bytes = 1, expected_bytes = 1, format = binary_format(),
        })
        local final_id
        if ok_begin then
            sink:append("x")
            final_id = sink.artifact_id
            sink:abort()
        end
        emit({ok = true, count = count, dirs_before_final = before,
              final_ok = ok_begin, final_error = (not ok_begin) and tostring(sink) or nil,
              final_artifact_id = final_id, remaining = #list(store.artifacts_directory)})
        return
    elseif mode == "deferred64" then
        local count = tonumber(options.count) or 64
        local writers, ids = {}, {}
        for _ = 1, count do
            local sink = artifacts.begin_sink("project", {
                owner = owner, reserved_bytes = 1, expected_bytes = 1, format = binary_format(),
            })
            sink:append("x")
            sink:finish(nil, true)
            writers[#writers + 1] = sink
            ids[#ids + 1] = sink.artifact_id
        end
        local before = #list(store.artifacts_directory)
        local ok_begin, sink = pcall(artifacts.begin_sink, "project", {
            owner = owner, reserved_bytes = 1, expected_bytes = 1, format = binary_format(),
        })
        local final_id
        if ok_begin then
            sink:append("x")
            final_id = sink.artifact_id
            sink:abort()
        end
        for _, writer in ipairs(writers) do pcall(function() writer:discard() end) end
        emit({ok = true, count = count, dirs_before_final = before,
              final_ok = ok_begin, final_error = (not ok_begin) and tostring(sink) or nil,
              final_artifact_id = final_id, remaining = #list(store.artifacts_directory)})
        return
    elseif mode == "heartbeat" then
        emit({ok = true})
        return
    end
    fail("unknown mode " .. mode)
end)
if not did_emit then outcome(ok, failure) end
-- Projection tests keep this owner process alive while the compiled MCP reads
-- the live heartbeat, journal and sidecar. Closing stdin releases it.
if options.keepalive == "1" then io.read("*l") end
