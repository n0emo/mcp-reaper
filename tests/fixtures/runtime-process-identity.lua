-- Offline contract for the bridge's own process-start capture and probe.
--
-- This exercises the real runtime_store Lua module through the synthetic REAPER
-- harness. It is not native REAPER qualification.
local root = assert(os.getenv("MCP_REAPER_ROOT"), "MCP_REAPER_ROOT is required")
local spool = arg[1] or assert(os.getenv("MCP_REAPER_TEST_SPOOL"), "MCP_REAPER_TEST_SPOOL is required")
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local reaper = fake.new()
_G.reaper = reaper
local json = H.json
local windows = package.config:sub(1, 1) == "\\"

local function read_json(filename)
    local file = assert(io.open(filename, "rb"))
    local value = json.decode(file:read("*a"))
    file:close()
    return value
end

local instance = ("1"):rep(32)
local session = ("2"):rep(32)
local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
    json, H.check, spool .. "/identity-store", instance, session)
local kind = store.process_start_kind
H.check(kind == store.process_identity_kind, "identity kind aliases disagree")
H.check(type(store.process_id) == "string" and store.process_id:match("^%d+$"),
    "the bridge did not capture its process ID")
H.check(type(store.process_start) == "string" and #store.process_start > 0
    and #store.process_start <= 256, "the bridge did not capture its process start")
if windows then
    H.check(kind == "windows-creation-handle", "unexpected Windows identity kind: " .. tostring(kind))
    H.check(store.process_start:match("^%d+$"), "Windows process start is not a decimal FILETIME")
elseif io.open("/proc/self/stat", "rb") then
    H.check(kind == "linux-proc-start", "unexpected Linux identity kind: " .. tostring(kind))
else
    H.check(kind == "posix-ps-start", "unexpected POSIX identity kind: " .. tostring(kind))
end

local measured = store.process_identity(store.process_id, kind)
H.check(measured.state == "alive" and measured.process_start == store.process_start,
    "the bridge cannot re-measure its own live start identity")

local manifest = {
    process_id = store.process_id, process_start = store.process_start, process_start_kind = kind,
}
H.check(store.process_alive(manifest) == true, "a live current process identity was not accepted")

local mismatched = store.process_start
if mismatched:match("^%d+$") then
    mismatched = tostring(tonumber(mismatched) + 1)
else
    mismatched = mismatched .. "-reused"
end
H.check(store.process_alive({
    process_id = store.process_id, process_start = mismatched, process_start_kind = kind,
}) == false, "a mismatched start identity was not rejected")

local exited_pid = assert(os.getenv("MCP_REAPER_TEST_EXITED_PID"), "a reaped child PID is required")
local exited = store.process_identity(exited_pid, kind)
H.check(exited.state == "absent", "the reaped child PID was not absent: " .. tostring(exited.state))
H.check(store.process_alive({
    process_id = exited_pid, process_start = store.process_start, process_start_kind = kind,
}) == false, "an absent PID was not reported as dead")

H.check(store.process_alive({
    process_id = store.process_id, process_start = store.process_start,
}) == nil, "a missing identity kind was treated as a probe result")
H.check(store.process_identity(store.process_id, "unknown-kind").state == "error",
    "an unknown identity kind was not rejected")
if windows then
    H.check(store.process_identity(store.process_id, "linux-proc-start").state == "error",
        "a foreign process identity kind was treated as a Windows probe")
    for _, stamp in ipairs({"0", "01234", "abcd", "9999999999999999999"}) do
        H.check(store.process_alive({
            process_id = exited_pid, process_start = stamp, process_start_kind = kind,
        }) == nil, "malformed FILETIME provided false death evidence: " .. stamp)
    end
end

H.check(store.heartbeat(false), "could not publish the identity heartbeat")
local published = read_json(spool .. "/identity-store/instances/" .. instance .. ".json")
H.check(published.process_id == store.process_id and published.process_start == store.process_start
    and published.process_start_kind == kind and published.process_identity_kind == nil,
    "the heartbeat did not publish the authoritative process identity")

H.check(store.retire_generation("bridge_replaced"), "could not publish the retirement proof")
local proof = read_json(store.retired_generation_path(session))
H.check(proof.process_id == store.process_id and proof.process_start == store.process_start
    and proof.process_start_kind == kind and proof.writes_stopped == true,
    "the retirement proof did not bind the process identity")

print("runtime process identity contract passed (" .. kind .. ")")
