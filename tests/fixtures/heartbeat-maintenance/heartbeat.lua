-- Production runtime-store heartbeat writer for tests/heartbeat_maintenance.rs.
--
-- The Rust test starts this script as its own child with umask 022. This script
-- calls the shipped store.heartbeat(false) and exits, so the captured process
-- identity becomes confirmed-dead without any manual chmod of the result.
local here = arg and arg[0] or ""
local project = here:match("^(.*)/tests/fixtures/heartbeat%-maintenance/heartbeat%.lua$")
if not project then
    io.stderr:write("heartbeat.lua must be run from the repository tree\n")
    os.exit(2)
end
local BRIDGE = project .. "/bridge"
package.path = BRIDGE .. "/?.lua;" .. package.path

local root = assert(arg[1], "missing private bridge root")
local instance_id = assert(arg[2], "missing instance ID")
local session_id = assert(arg[3], "missing session ID")

local function fail(message) error(message, 0) end
local function check(value, message) if not value then fail(message or "check failed") end end

local function list(path)
    local rows = {}
    local pipe = io.popen("ls -1Ap '" .. path:gsub("'", "'\\''") .. "' 2>/dev/null", "r")
    if pipe then
        for name in pipe:lines() do rows[#rows + 1] = name end
        pipe:close()
    end
    return rows
end
local enumerations = {}
local function enumerate(path, index, directories)
    if index == -1 then enumerations[path] = nil; return end
    if not enumerations[path] then
        local rows = {}
        for _, name in ipairs(list(path)) do
            rows[#rows + 1] = {name = name:sub(-1) == "/" and name:sub(1, -2) or name,
                               directory = name:sub(-1) == "/"}
        end
        enumerations[path] = rows
    end
    local seen = 0
    for _, row in ipairs(enumerations[path]) do
        if row.directory == directories then
            if seen == index then return row.name end
            seen = seen + 1
        end
    end
end

reaper = {
    genGuid = function() return "{a0000000-0000-0000-0000-000000000000}" end,
    GetAppVersion = function() return "7.86/heartbeat-fixture" end,
    GetOS = function() return "Linux x86_64" end,
    time_precise = function() return os.clock() end,
    RecursiveCreateDirectory = function(path)
        os.execute("mkdir -p -- '" .. path:gsub("'", "'\\''") .. "'")
        return 1
    end,
    EnumerateSubdirectories = function(path, index) return enumerate(path, index, true) end,
    EnumerateFiles = function(path, index) return enumerate(path, index, false) end,
}

local json = dofile(BRIDGE .. "/mcp_reaper_json.lua")
local store = assert(loadfile(BRIDGE .. "/mcp_reaper_runtime_store.lua"))(
    json, check, root, instance_id, session_id, false)
check(store.heartbeat(false), "store.heartbeat did not publish the instance manifest")
os.exit(0)
