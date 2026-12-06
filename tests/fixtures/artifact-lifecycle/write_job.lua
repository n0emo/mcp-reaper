-- Production job-journal writer for tests/artifact_lifecycle.rs.
--
-- The Rust test starts this script as its own child with umask 022, supplies a
-- JSON record template as an input file, and this script calls the shipped
-- mcp_reaper_runtime_store.lua::store.write_job to create the authoritative
-- journal. The fixture never chmods the journal or writes it directly.
local here = arg and arg[0] or ""
local project = here:match("^(.*)/tests/fixtures/artifact%-lifecycle/write_job%.lua$")
if not project then
    io.stderr:write("write_job.lua must be run from the repository tree\n")
    os.exit(2)
end
local BRIDGE = project .. "/bridge"
package.path = BRIDGE .. "/?.lua;" .. package.path

local root = assert(arg[1], "missing private bridge root")
local instance_id = assert(arg[2], "missing instance ID")
local session_id = assert(arg[3], "missing session ID")
local record_path = assert(arg[4], "missing record template path")
local result_path = assert(arg[5], "missing result path")

local function fail(message) error(message, 0) end
local function check(value, message) if not value then fail(message or "check failed") end end
local function read(path)
    local file = assert(io.open(path, "rb"), "could not open record template")
    local value = file:read("*a")
    file:close()
    return value
end
local function emit(value)
    local json = dofile(BRIDGE .. "/mcp_reaper_json.lua")
    local encoded = json.encode(value)
    local temporary = result_path .. ".tmp"
    local file = assert(io.open(temporary, "wb"))
    assert(file:write(encoded), "could not write write_job result")
    assert(file:flush(), "could not flush write_job result")
    assert(file:close(), "could not close write_job result")
    assert(os.rename(temporary, result_path), "could not publish write_job result")
end

local ok, outcome = pcall(function()
    local json = dofile(BRIDGE .. "/mcp_reaper_json.lua")
    local record = json.decode(read(record_path))
    check(json.is_object(record), "record template must be a JSON object")
    local store = assert(loadfile(BRIDGE .. "/mcp_reaper_runtime_store.lua"))(
        json, check, root, instance_id, session_id, true)
    local written = store.write_job(record)
    emit({ok = true, written = written == true, job_id = record.job_id})
end)
if not ok then emit({ok = false, error = tostring(outcome)}) end
