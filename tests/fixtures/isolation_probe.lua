-- Lightweight in-host monotonic heartbeat for the disposable isolation harness.
-- Every defer turn records reaper.time_precise(); external analysis owns the budget.
local project = ...
assert(project and reaper.EnumProjects(-1) == project, "No verified active isolation project")
local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local path = scratch .. "/heartbeat.jsonl"
local file = assert(io.open(path, "wb"))

local sequence = 0

local function beat()
    local now = reaper.time_precise()
    sequence = sequence + 1
    file:write(string.format("%d\t%.9f\n", sequence, now))
    file:flush()
    reaper.defer(beat)
end

beat()
