-- Offline bridge pump. Pass the repository root and two empty scratch directories.
local root, disk, ram = assert(arg[1]), assert(arg[2]), assert(arg[3])
local public, instance = arg[4], arg[5]
local session = arg[6] or ("b"):rep(32)
local scratch, store = ram
local pending, names = {}, {[disk] = {}, [ram] = {}}
local now, visits, reads, disk_refreshes = 0, 0, 0, 0
local common, mutate, owner, shutdown, closed
local displaced, swaps
package.config = "/" .. package.config:sub(2)
reaper = {
    genGuid = function() return "fixture" end,
    SetExtState = function(_, _, value) owner = value end,
    GetExtState = function() return owner end,
    time_precise = function() return now end,
    defer = function(callback) pending[#pending + 1] = callback end,
    atexit = function(callback) shutdown = callback end,
    EnumerateFiles = function(path, index)
        if path == ram and swaps and index >= 0 then displaced = true end
        if index < 0 then
            if path == disk then disk_refreshes = disk_refreshes + 1 end
            return
        end
        visits = visits + 1
        return names[path][index + 1]
    end,
    GetProjectName = function()
        reads = reads + 1
        if mutate then common.invalidate_revision() end
        return "fixture"
    end,
}
local load = loadfile
if public then
    -- Linux: use the actual bootstrap, descriptor pin and retirement helper.
    store = assert(load(root .. "/bridge/mcp_reaper_runtime_store.lua"))(
        dofile(root .. "/bridge/mcp_reaper_json.lua"), assert, disk, instance, session)
    local open_queue = store.open_request_queue
    store.open_request_queue = function()
        ram = assert(open_queue(), "Linux queue bootstrap failed")
        assert(ram:match("^/proc/self/fd/%d+$"))
        names[ram] = {}
        return ram
    end
end
loadfile = function(path)
    if not path:match("mcp_reaper_runtime%.lua$") then return load(path) end
    return function(_, _, track_common)
        common = track_common
        return {
            directory = disk,
            session_id = session,
            store = store or {
                open_request_queue = function() return ram end,
                request_queue_current = function() return not displaced end,
                close_request_queue = function() closed = true end,
            },
            tick = function() end,
            async_available = function() return false end,
            observe_project_changes = function() end,
            shutdown = function() end,
        }
    end
end
dofile(root .. "/bridge/mcp_reaper_bridge.lua")

local function turn()
    local callbacks, before = pending, reads
    pending, visits, now = {}, 0, now + 0.04
    for _, callback in ipairs(callbacks) do callback() end
    assert(visits <= 64 and reads - before <= 1)
end
local function submit(path, id, generation)
    local name = (generation and "v3-" .. generation or "v2") .. "-1-2-" .. id
    local file = assert(io.open(path .. "/" .. name .. ".req", "wb"))
    assert(file:write("get_project_name\n"))
    assert(file:close())
    table.insert(names[path], name .. ".req")
    return path .. "/" .. name
end
local function replied(base)
    local file = io.open(base .. ".res", "rb")
    if not file then return false end
    assert(file:read("*a") == "ok\nfixture")
    assert(file:close())
    return true
end

if public then
    -- Replace the public directory between a mutation and its deferred
    -- reply. Give the replacement a decoy claim, request and empty guard.
    local held = scratch .. "/held"
    local function present(path)
        local f = io.open(path, "rb")
        if not f then return false end
        f:close()
        return true
    end
    assert(store.request_queue_current())
    mutate = true
    local late = submit(ram, 41)
    turn()
    assert(reads == 1 and present(late .. ".run"))
    assert(os.rename(public, held))
    assert(store.exclusive_directory(public))
    assert(store.exclusive_directory(public .. "/.active"))
    names[public] = {}
    local decoy = submit(public, 41)
    assert(os.rename(decoy .. ".req", decoy .. ".run"))
    local injected = submit(public, 42)
    names[ram] = {"v2-1-2-42.req"}
    turn()
    assert(not store.request_queue_current() and visits == 1 and reads == 1)
    assert(present(late .. ".run") and not present(late .. ".res"))
    assert(present(decoy .. ".run") and not present(decoy .. ".res"))
    assert(present(injected .. ".req"))
    shutdown()
    assert(present(public .. "/.active/."))
    assert(os.rename(public, scratch .. "/replacement"))
    assert(load(root .. "/tests/fixtures/transport-heartbeat.lua"))(root, disk, public, instance, session, scratch)
    return
end

-- A direct startup probe and a new client can use the same basename.
local legacy, fast = submit(disk, 0), submit(ram, 0)
turn()
assert(replied(legacy) and not replied(fast))
names[disk] = {}
mutate = true
turn()
assert(reads == 2 and not replied(fast))
names[ram], mutate = {}, false
turn()
assert(replied(fast))
-- A disk-only client can arrive immediately after an empty disk scan.
-- It must get the very next turn, before even a 75 ms deadline.
local refreshes = disk_refreshes
turn()
assert(disk_refreshes > refreshes)
local submitted = now
local waiting = submit(disk, 1)
turn()
assert(replied(waiting) and now - submitted < 0.075)
names[disk] = {}
turn()

-- A fallback selected before takeover must not run on the new generation.
-- Rejection consumes the claim budget, leaving the current request pending.
local before = reads
local stale = submit(disk, 10, ("a"):rep(32))
local current = submit(disk, 11, session)
turn()
local rejection = assert(io.open(stale .. ".res", "rb"))
assert(rejection:read("*a"):match("^error\nREAPER bridge session changed"))
assert(rejection:close())
assert(reads == before and not replied(current))
turn()
assert(reads == before + 1 and replied(current))
names[disk] = {}

-- Each queue gets first choice after a claim by the other.
local legacy2, fast2 = submit(disk, 2), submit(ram, 2)
turn()
assert(replied(fast2) and not replied(legacy2))
names[ram] = {}
local fast3 = submit(ram, 3)
turn()
assert(replied(legacy2) and not replied(fast3))
names[disk] = {}
turn()
assert(replied(fast3))
names[ram] = {}
turn()

-- A busy disk queue can still claim every turn when there is no fast traffic.
local first, second = submit(disk, 21), submit(disk, 22)
turn()
assert(replied(first) and not replied(second))
turn()
assert(replied(second))
names[disk] = {}
turn()

-- Two long listings share 64 visits and both resume on the next turn.
for i = 1, 32 do names[disk][i], names[ram][i] = "other", "other" end
local disk_tail, ram_tail = submit(disk, 23), submit(ram, 23)
turn()
assert(visits == 64 and not replied(disk_tail) and not replied(ram_tail))
turn()
assert(replied(disk_tail) ~= replied(ram_tail))
turn()
assert(replied(disk_tail) and replied(ram_tail))
names[disk], names[ram] = {}, {}
turn()

-- Lose the queue after enumeration and before claim. The handler must
-- not run and the disk fallback must still work on the following turn.
local before_swap = reads
local decoy = submit(ram, 29)
swaps = true
turn()
assert(displaced and reads == before_swap and assert(io.open(decoy .. ".req", "rb")):close())
local fallback = submit(disk, 29, session)
turn()
assert(replied(fallback) and reads == before_swap + 1)
names[disk], names[ram] = {}, {}
swaps, displaced = false, false
turn()

-- Replacement can displace the generation between a mutation and its reply.
mutate = true
local late = submit(ram, 30)
turn()
assert(not replied(late) and assert(io.open(late .. ".run", "rb")):close())
displaced = true
turn()
assert(not replied(late) and assert(io.open(late .. ".run", "rb")):close())
shutdown()
assert(closed)
local open = io.open
io.open = function() error("access after queue removal") end
turn()
io.open = open
assert(visits == 0 and not replied(late))
