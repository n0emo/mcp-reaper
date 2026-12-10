-- Lightweight in-host monotonic heartbeat for the disposable isolation harness.
-- Every defer turn records reaper.time_precise(); external analysis owns the budget.
local project = ...
assert(project and reaper.EnumProjects(-1) == project, "No verified active isolation project")
local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local trace = assert(io.open(assert(os.getenv("MCP_REAPER_LATENCY_LOG")), "ab"))
local function timed(label, threshold, callback, ...)
    local started = reaper.time_precise()
    local returned = table.pack(callback(...))
    local elapsed = reaper.time_precise() - started
    if elapsed > threshold then
        trace:write(string.format("%.9f\t%.3f\t%s\t%.0f KB\n", started, elapsed * 1000,
            label, collectgarbage("count")))
        trace:flush()
    end
    return table.unpack(returned, 1, returned.n)
end
_G.mcp_latency = function(label, started)
    local elapsed = reaper.time_precise() - started
    if elapsed > 0.005 then
        trace:write(string.format("%.9f\t%.3f\t%s\t%.0f KB\n", started, elapsed * 1000,
            label, collectgarbage("count")))
        trace:flush()
    end
end
local execute, popen, defer = os.execute, io.popen, reaper.defer
os.execute = function(command) return timed("execute:" .. command:match("^%S+"), 0.001, execute, command) end
io.popen = function(command, mode) return timed("popen:" .. command:match("^%S+"), 0.001, popen, command, mode) end
reaper.defer = function(callback)
    local info = debug.getinfo(callback, "S")
    return defer(function() return timed("defer:" .. info.short_src .. ":" .. info.linedefined,
        0.010, callback) end)
end
local path = scratch .. "/heartbeat.jsonl"
local file = assert(io.open(path, "wb"))

local sequence = 0

local function beat()
    if os.remove(scratch .. "/collect-setup-garbage.request") then
        local before = collectgarbage("count")
        local started = reaper.time_precise()
        collectgarbage("collect")
        local after = collectgarbage("count")
        local done = assert(io.open(scratch .. "/collect-setup-garbage.done", "wb"))
        done:write(string.format("%.3f %.3f %.3f", before, after, (reaper.time_precise() - started) * 1000))
        done:close()
    end
    local now = reaper.time_precise()
    sequence = sequence + 1
    file:write(string.format("%d\t%.9f\n", sequence, now))
    file:flush()
    reaper.defer(beat)
end

beat()
