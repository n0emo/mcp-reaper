-- Lightweight in-host monotonic heartbeat for the disposable isolation harness.
local project = ...
assert(project and reaper.EnumProjects(-1) == project, "No verified active isolation project")
local scratch = assert(os.getenv("MCP_REAPER_PROBE_DIR"))
local file = assert(io.open(scratch .. "/heartbeat.jsonl", "wb"))
local warmup = scratch .. "/heartbeat.warmup"
local finish = scratch .. "/heartbeat.finish"
local sequence, pending = 0, {}
local warm_until, measuring_from

-- The verified launcher loads the bridge and fixture in the same Lua state.
local timing = {polls = 0, poll = 0, tick = 0, attempts = 0, dispatch = 0}
_G.__mcp_reaper_isolation_timing = timing
local previous_probe = 0

local function publish()
    if #pending == 0 then return end
    assert(file:write(table.concat(pending)))
    assert(file:flush())
    pending = {}
end

reaper.atexit(function()
    publish()
    assert(file:close())
end)

local function beat()
    -- Check the private marker before timestamping so the closing beat is
    -- necessarily after the final RPC. Only acknowledge a flushed batch.
    local entered = reaper.time_precise()
    local closing = measuring_from and sequence + 1 >= measuring_from + 200
        and reaper.file_exists(finish)
    if not measuring_from and not warm_until and reaper.file_exists(warmup) then
        warm_until = sequence + 20
    end
    local now = reaper.time_precise()
    sequence = sequence + 1
    pending[#pending + 1] = string.format("%d\t%.17g\t%d\t%.9f\t%.9f\t%d\t%.9f\t%.9f\n",
        sequence, now, timing.polls, timing.poll, timing.tick, timing.attempts,
        timing.dispatch, previous_probe + (now - entered))
    timing.polls, timing.poll, timing.tick, timing.attempts, timing.dispatch = 0, 0, 0, 0, 0
    if sequence == warm_until then
        publish()
    elseif warm_until and sequence == warm_until + 1 then
        -- Anchor on a fresh callback after the warmup write has returned.
        -- The controller cannot start RPCs until this timestamp is buffered.
        warm_until, measuring_from = nil, sequence
        assert(os.rename(warmup, warmup .. "." .. sequence))
    elseif closing then
        publish()
        measuring_from = nil
        assert(os.rename(finish, finish .. "." .. sequence))
    elseif #pending >= 4096 then
        -- Bound memory even outside scenarios or if the controller dies.
        publish()
    end
    reaper.defer(beat)
    previous_probe = reaper.time_precise() - now
end

beat()
