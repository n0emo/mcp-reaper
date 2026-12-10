-- Lightweight in-host monotonic heartbeat for the disposable isolation harness.
-- Every defer turn records reaper.time_precise(); external analysis owns the budget.
local project = ...
assert(project and reaper.EnumProjects(-1) == project, "No verified active isolation project")
local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
if os.getenv("MCP_REAPER_DIAGNOSTIC_GC") == "stopped" then collectgarbage("stop") end
local trace = assert(io.open(assert(os.getenv("MCP_REAPER_LATENCY_LOG")), "ab"))
_G.mcp_latency = function(label, started)
    local elapsed = reaper.time_precise() - started
    if elapsed > 0.005 then
        trace:write(string.format("%.9f\t%.3f\t%s\t%.0f KB\n", started, elapsed * 1000,
            label, collectgarbage("count")))
        trace:flush()
    end
end
local defer = reaper.defer
reaper.defer = function(callback)
    local info = debug.getinfo(callback, "S")
    return defer(function()
        local started = reaper.time_precise()
        local returned = table.pack(callback())
        _G.mcp_latency("defer:" .. info.short_src .. ":" .. info.linedefined, started)
        return table.unpack(returned, 1, returned.n)
    end)
end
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
