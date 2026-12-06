-- Real Lua entry point for the provisioned analysis.worker_status check.
--
-- Arguments:
--   1. bridge module directory (source, read-only)
--   2. installed private module directory (Scripts/mcp-reaper)
--   3. private resource directory
--   4. optional "preloaded" or "fallback" probe of a running bridge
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

local function quote(path)
    return "'" .. path:gsub("'", "'\\''") .. "'"
end

local function canonical_directory(path)
    local pipe = io.popen("cd " .. quote(path) .. " && pwd -P 2>/dev/null", "r")
    if not pipe then return nil end
    local value = pipe:read("*l")
    pipe:close()
    if not value or value == "" then return nil end
    return value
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

-- Mirror the real REAPER boundary: GetResourcePath returns the canonical private
-- resource directory, and source_directory is the canonical installed module path.
local fake_resource = canonical_directory(resource_dir)
check(fake_resource, "canonical private resource directory is unavailable")
local fake_module = canonical_directory(module_dir)
check(fake_module, "canonical private module directory is unavailable")

-- Only the REAPER I/O boundary is fake.  file_exists is backed by the real file
-- read; GetOS/GetResourcePath return the fixture boundary values.
reaper = {
    file_exists = exists,
    GetOS = function() return os.getenv("NATIVE_PROVISIONING_FAKE_OS") or "macOS-arm64" end,
    GetResourcePath = function() return fake_resource end,
}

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
    artifact_workers_directory = module_dir .. "artifact-workers-v1",
}

local context = {
    store = store,
    runtime = {},
    source_directory = fake_module,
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
