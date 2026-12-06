-- Lightweight in-host monotonic heartbeat for the disposable isolation harness.
-- Every defer turn records reaper.time_precise(); external analysis owns the budget.
local project = ...
assert(project and reaper.EnumProjects(-1) == project, "No verified active isolation project")
local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local path = scratch .. "/heartbeat.jsonl"
local interval = 0.05

local file = assert(io.open(path, "wb"))
file:close()

local sequence = 0
local next_sample = reaper.time_precise()

local function beat()
    local now = reaper.time_precise()
    if now >= next_sample then
        sequence = sequence + 1
        local output = io.open(path, "ab")
        if output then
            output:write(string.format("%d\t%.9f\n", sequence, now))
            output:close()
        end
        next_sample = next_sample + interval
        if next_sample < now then
            -- Keep the schedule honest: report the catch-up cadence instead of bursting.
            next_sample = now + interval
        end
    end
    reaper.defer(beat)
end

beat()
