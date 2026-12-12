-- Drive the shipped bridge and heartbeat together on a synthetic host clock.
-- Only the runtime and REAPER are simulated. Claims and replies use scratch.
local root, spool = arg[1], assert(os.getenv("MCP_REAPER_BRIDGE_DIR"))
local project, now, callbacks, listing = {}, 0, {}, {}
local scans, ticks, reads = 0, 0, 0
local common, mutate, owner
local probe_exit, writes, flushes = nil, 0, 0
local warmup, finish = spool .. "/heartbeat.warmup", spool .. "/heartbeat.finish"
local function request(path)
    assert(assert(io.open(path, "wb")):close())
end
local async = arg[2] == "async"
package.config = "/" .. package.config:sub(2) -- exercise every-turn polling on Windows too
reaper = {
    EnumProjects = function() return project end,
    time_precise = function() return now end,
    defer = function(callback) callbacks[#callbacks + 1] = callback end,
    atexit = function(callback) probe_exit = callback end,
    file_exists = function(path)
        local file = io.open(path, "rb")
        if not file then return false end
        file:close()
        return true
    end,
    genGuid = function() return "owner" end,
    SetExtState = function(_, _, value) owner = value end,
    GetExtState = function() return owner end,
    EnumerateFiles = function(path, index)
        assert(path == spool)
        if index == -1 then return end
        scans = scans + 1
        return listing[index + 1]
    end,
    GetProjectName = function()
        reads, now = reads + 1, now + 0.003
        if mutate then common.invalidate_revision() end
        return "fixture"
    end,
}
local load = loadfile
loadfile = function(path)
    if not path:match("mcp_reaper_runtime%.lua$") then return load(path) end
    return function(_, check, track_common)
        common = track_common
        return {
            directory = spool,
            tick = function() ticks, now = ticks + 1, now + 0.002 end,
            async_available = function() return async end,
            async = assert(load(root .. "/bridge/mcp_reaper_async.lua"))(check),
            step_client = function() end,
            observe_project_changes = function() end,
        }
    end
end
dofile(root .. "/bridge/mcp_reaper_bridge.lua")
assert(ticks == 1)
request(warmup)
local open = io.open
io.open = function(path, mode)
    local file = open(path, mode)
    if path ~= spool .. "/heartbeat.jsonl" then return file end
    return {
        write = function(_, data)
            writes = writes + 1
            return file:write(data)
        end,
        flush = function()
            flushes = flushes + 1
            now = now + 0.6
            return file:flush()
        end,
        close = function() return file:close() end,
    }
end
assert(load(root .. "/tests/fixtures/isolation_probe.lua"))(project)
io.open = open

local function turn(start)
    local pending, previous = callbacks, ticks
    callbacks, scans, now = {}, 0, start
    for _, callback in ipairs(pending) do callback() end
    assert(scans <= 64 and ticks == previous + 1)
end
local function submit(name)
    local file = assert(io.open(spool .. "/" .. name .. ".req", "wb"))
    assert(file:write("get_project_name\n"))
    assert(file:close())
    listing[#listing + 1] = name .. ".req"
end
local function replied(name)
    local file = io.open(spool .. "/" .. name .. ".res", "rb")
    if not file then return false end
    assert(file:read("*a") == "ok\nfixture")
    file:close()
    return true
end

for i = 1, 65 do listing[i] = "unrelated" end
listing[66] = "1-1-0.req" -- withdrawn before claim
submit("1-1-1")
submit("v2-1-1-2")
turn(0.04)
assert(scans == 64 and reads == 0)
turn(0.08)
assert(reads == 0)
turn(0.12)
assert(reads == 1 and replied("1-1-1") and not replied("v2-1-1-2"))
turn(0.16)
assert(reads == 2 and replied("v2-1-1-2"))
listing, mutate = {}, not async
submit("1-1-3")
turn(0.20)
assert(reads == 3 and replied("1-1-3") == async)
listing = {}
turn(0.24)
assert(replied("1-1-3") and reads == 3)
for i = 7, 19 do turn(i * 0.04) end
assert(writes == 1 and flushes == 1 and reaper.file_exists(warmup))
turn(1.40) -- opening timestamp after the simulated 600 ms flush
assert(reaper.file_exists(warmup .. ".21"))
for i = 1, 200 do turn(1.40 + i * 0.04) end
assert(writes == 1 and flushes == 1)
request(finish)
turn(9.60) -- a genuine gap outside the bridge, after the minimum window
assert(writes == 2 and flushes == 2 and reaper.file_exists(finish .. ".222"))
-- A second window can finish RPCs early. Hold the request for all 200 gaps.
request(warmup)
for i = 1, 20 do turn(10.20 + i * 0.04) end
turn(11.64)
assert(reaper.file_exists(warmup .. ".243"))
request(finish)
for i = 1, 199 do turn(11.64 + i * 0.04) end
assert(reaper.file_exists(finish) and writes == 3 and flushes == 3)
turn(19.64)
assert(reaper.file_exists(finish .. ".443") and writes == 4 and flushes == 4)
turn(20.28)
probe_exit()
assert(writes == 5 and flushes == 5)
