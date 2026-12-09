-- Resumable bridge-fs scheduling primitives.
--
-- The bridge-fs client yields exactly
--   {__mcp_bridge_fs_wait_v1 = true, ticket = ticket}
-- from a request, maintenance or managed-job coroutine. This module never
-- polls a helper or sleeps: callers drive one bounded pass from a deferred
-- REAPER turn, and resume a coroutine only after its ticket is settled.
local check = ...

local async = {}
local wait_key = "__mcp_bridge_fs_wait_v1"
local main_key = "__mcp_main_call_v1"
local main_dispatch_active = false

function async.wait(ticket)
    check(type(ticket) == "table", "A bridge-fs wait requires a ticket.")
    return {__mcp_bridge_fs_wait_v1 = true, ticket = ticket}
end

function async.is_wait(value)
    return type(value) == "table" and value[wait_key] == true and type(value.ticket) == "table"
end

function async.main_call(fn)
    check(type(fn) == "function", "A main-thread call requires a function.")
    return {[main_key] = true, fn = fn}
end

function async.is_main_call(value)
    return type(value) == "table" and value[main_key] == true and type(value.fn) == "function"
end

function async.can_main_call()
    return main_dispatch_active == true
end

function async.ready(ticket)
    return type(ticket) == "table" and ticket.ready == true
end

-- Used before resuming an already suspended coroutine when its target has
-- closed or a native guard would otherwise span the deferred turn. It is not
-- durable success; it settles the waiter so it can raise/unwind once.
function async.settle(ticket, problem)
    if type(ticket) ~= "table" then return ticket end
    if ticket.ready ~= true then
        ticket.error = problem or "The bridge-fs ticket was settled without a reply."
        ticket.ready = true
    end
    return ticket
end

-- One resumable maintenance pass. `step` starts a fresh pass only after the
-- previous pass completed or failed; while a ticket is unsettled it resumes
-- nothing, so two passes can never overlap.
function async.maintenance(callback)
    check(type(callback) == "function", "Maintenance requires a callback.")
    local self = {thread = nil, wait = nil, done = false}
    function self:step(...)
        if self.done then
            self.error = nil
            self.done = false
        end
        if not self.thread then
            self.thread = coroutine.create(callback)
        end
        if self.wait then
            if not async.ready(self.wait) then return "wait", self.wait end
            self.wait = nil
        end
        local returned = table.pack(coroutine.resume(self.thread, ...))
        if not returned[1] then
            self.thread, self.done, self.error = nil, true, returned[2]
            return "error", returned[2]
        end
        if coroutine.status(self.thread) == "dead" then
            local values = table.pack(table.unpack(returned, 2, returned.n))
            self.thread, self.done = nil, true
            return "done", table.unpack(values, 1, values.n)
        end
        local yielded = returned[2]
        if async.is_wait(yielded) then
            self.wait = yielded.ticket
            return "wait", yielded.ticket
        end
        -- A plain coroutine.yield is the managed-job scheduler's cooperative
        -- sleep, not a filesystem wait. It must not be resumed here.
        pcall(coroutine.close, self.thread)
        self.thread, self.done = nil, true
        self.error = "The bridge maintenance pass suspended without a bridge-fs ticket."
        return "error", self.error
    end
    function self:abandon()
        if self.thread then pcall(coroutine.close, self.thread) end
        self.thread, self.wait, self.done = nil, nil, true
    end
    function self:waiting()
        return self.thread ~= nil and self.wait ~= nil and not async.ready(self.wait)
    end
    return self
end

-- Bounded set of claimed bridge requests. Each entry retains its claim until
-- its handler *and* its durability acknowledgements complete. A ticket is
-- resumed only once per drive pass and only when settled; replies stay bound
-- to their own entry key/claim.
function async.requests(options)
    check(type(options) == "table" and type(options.handle) == "function",
        "A request scheduler requires a handler.")
    local self = {
        handle = options.handle, complete = options.complete,
        max_pending = options.max_pending or 4,
        active = {}, count = 0, closed = false,
    }
    function self:add(key, body)
        check(not self.closed, "The bridge request scheduler is closed.")
        check(self.count < self.max_pending, "The REAPER bridge has too many pending requests.")
        local entry = {key = key, body = body, ticket = nil}
        entry.thread = coroutine.create(function() return self.handle(body) end)
        self.active[#self.active + 1] = entry
        self.count = self.count + 1
        self:resume(entry)
        return entry
    end
    function self:remove(entry)
        for index = #self.active, 1, -1 do
            if self.active[index] == entry then table.remove(self.active, index) break end
        end
    end
    function self:finish(entry, ok, ...)
        if entry.done then return end
        entry.done = true
        self:remove(entry)
        self.count = self.count - 1
        if self.closed then return end
        if self.complete then
            local completed, problem = pcall(self.complete, entry, ok, ...)
            if not completed and options.on_error then options.on_error(problem) end
        end
    end
    function self:resume(entry)
        if entry.done then return end
        local _, main_thread = coroutine.running()
        local resume_args = {n = 0}
        while true do
            local previous_main = main_dispatch_active
            if main_thread then main_dispatch_active = true end
            local returned = table.pack(coroutine.resume(
                entry.thread, table.unpack(resume_args, 1, resume_args.n)))
            main_dispatch_active = previous_main
            if not returned[1] then
                self:finish(entry, false, returned[2])
                return
            end
            if coroutine.status(entry.thread) == "dead" then
                self:finish(entry, true, table.unpack(returned, 2, returned.n))
                return
            end
            local yielded = returned[2]
            if async.is_main_call(yielded) then
                local outcome = table.pack(pcall(yielded.fn))
                resume_args = {outcome, n = 1}
            elseif async.is_wait(yielded) then
                entry.ticket = yielded.ticket
                return
            else
                pcall(coroutine.close, entry.thread)
                self:finish(entry, false, "The bridge handler suspended without a bridge-fs ticket.")
                return
            end
        end
    end
    function self:drive(limit)
        if self.closed then return 0 end
        local snapshot, resumed = {}, 0
        for index, entry in ipairs(self.active) do snapshot[index] = entry end
        for _, entry in ipairs(snapshot) do
            if not entry.done and (not entry.ticket or async.ready(entry.ticket)) then
                entry.ticket = nil
                self:resume(entry)
                resumed = resumed + 1
                if limit and resumed >= limit then break end
            end
        end
        return resumed
    end
    function self:fail_all(message)
        for _, entry in ipairs(self.active) do
            if entry.ticket then async.settle(entry.ticket, message) end
        end
        return self.count
    end
    function self:abandon()
        self.closed = true
        for _, entry in ipairs(self.active) do
            entry.done = true
            if entry.thread then pcall(coroutine.close, entry.thread) end
        end
        self.active, self.count = {}, 0
    end
    function self:full()
        return self.count >= self.max_pending
    end
    function self:pending_count()
        return self.count
    end
    return self
end

return async
