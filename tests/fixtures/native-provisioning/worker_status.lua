-- Real Lua entry point for the provisioned analysis.worker_status check.
--
-- Arguments:
--   1. bridge module directory (source, read-only)
--   2. installed private module directory (Scripts/mcp-reaper)
--   3. private resource directory
--   4. optional "preloaded", "fallback", or "supervisor" probe
--   5. independent launch owner JSON for "supervisor"
-- Windows callers supply a private NATIVE_PROVISIONING_STATUS_DIR.
--
-- The REAPER API surface is fake only at the boundary.  Manifest, receipt,
-- executable, ownership, size, architecture and digest checks all read the
-- actual filesystem once; there is no polling loop and no native REAPER process.
local bridge_dir, module_dir, resource_dir, probe = arg[1], arg[2], arg[3], arg[4]
if not bridge_dir or not module_dir or not resource_dir then
    error("worker_status fixture requires bridge, module and resource directories", 0)
end

package.path = bridge_dir .. "/?.lua;" .. package.path
local json = dofile(bridge_dir .. "/mcp_reaper_json.lua")

local function fail(message) error(message, 0) end
local function check(value, message) if not value then fail(message or "check failed") end end

local function read_once(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local data = file:read("*a")
    file:close()
    return data
end

local function exists(path)
    local file = io.open(path, "rb")
    if not file then return false end
    file:close()
    return true
end

local function read_record(path, limit)
    local data = read_once(path)
    if not data or #data > (limit or 16 * 1024) then return nil end
    local ok, decoded = pcall(json.decode, data)
    if ok and json.is_object(decoded) then return decoded end
end

local store_source = read_once((probe and bridge_dir or module_dir) .. "/mcp_reaper_runtime_store.lua")
check(store_source, "installed runtime store module is unavailable")
local bridge_version = store_source:match('bridge_version%s*=%s*"([^"]+)"')
check(bridge_version, "installed bridge version is unavailable")

-- The native Python caller supplies the canonical resource and module paths.
local windows = package.config:sub(1, 1) == "\\"

-- Only the REAPER I/O boundary is fake.  file_exists is backed by the real file
-- read; GetOS/GetResourcePath return the fixture boundary values.
reaper = {
    file_exists = exists,
    GetOS = function() return os.getenv("NATIVE_PROVISIONING_FAKE_OS") or "macOS-arm64" end,
    GetResourcePath = function() return resource_dir end,
}

if windows then
    reaper.ExecProcess = function(command)
        local pipe = assert(io.popen('"' .. command .. '"', "r"))
        local result = pipe:read("*a")
        local ok = pipe:close()
        return (ok and "0\n" or "1\n") .. result
    end
end

local common = {
    integer = function(value, minimum, maximum)
        return type(value) == "number" and value == math.floor(value)
            and value >= minimum and value <= maximum
    end,
    finite = function(value)
        return type(value) == "number" and value == value and math.abs(value) < math.huge
    end,
    guid = function(value) return value end,
    project_revision = function() return "fixture-revision" end,
}

local store = {
    bridge_version = bridge_version,
    artifact_worker_protocol = 1,
    read_record = read_record,
    artifact_workers_directory = module_dir .. "/artifact-workers-v1",
}

if windows then
    store.windows = dofile(bridge_dir .. "/mcp_reaper_windows.lua")
    store.directory = assert(os.getenv("NATIVE_PROVISIONING_STATUS_DIR"))
    store.root = os.getenv("NATIVE_PROVISIONING_SPOOL_ROOT") or store.directory
    store.worker_directory = function() return assert(os.getenv("NATIVE_PROVISIONING_JOB_DIR")) end
    store.publish_bytes = function(path, bytes, limit)
        if #bytes > limit then return false end
        local stream = assert(io.open(path, "wb"))
        local wrote = stream:write(bytes)
        return stream:close() and wrote ~= nil
    end
end

local context = {
    store = store,
    runtime = {},
    source_directory = module_dir,
    target_project = function() return {pointer = "private-project"} end,
    workflow_handler = function(name)
        check(name == "start_audio_analysis", "unexpected legacy workflow")
        return function(project, args)
            check(project == "private-project" and args.expected_revision == "fixture-revision",
                "legacy fallback did not preserve the target/revision route")
            return {legacy_fallback = true}
        end
    end,
}

local analysis = assert(loadfile(bridge_dir .. "/mcp_reaper_analysis_worker.lua"))(
    json, check, common, context)
if probe == "supervisor" then
    local owner = json.decode(assert(arg[5]))
    local command, path = analysis._windows_supervisor_command(owner)
    print(json.encode({command = command, script = path}))
    return
end
local status = analysis._worker_status()
local fallback = false
if probe == "fallback" then
    local legacy = analysis.start_legacy_job({
        take_guid = "{a0000000-0000-0000-0000-000000000000}",
        sample_rate = 48000, channels = 1, start_seconds = 0, end_seconds = 2,
        bins = 8, expected_revision = "stale",
    }, {project_id = "private-project"})
    fallback = legacy.legacy_fallback == true
end
print(json.encode({
    available = status.available == true,
    code = status.code or "",
    message = status.message or "",
    path = status.path or "",
    manifest = status.manifest or "",
    build = status.build or "",
    target = status.target or "",
    protocol = status.protocol or 0,
    legacy_fallback = fallback,
}))
