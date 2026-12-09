-- Offline conformance for the bridge-fs deferred scheduler.
--
-- Synthetic tickets only. This is not native REAPER or helper qualification.
-- It exercises: claim/response lifetime, one-reply-per-ticket matching, late
-- reply discard without replaying a mutation, helper failure uncertainty,
-- non-overlapping maintenance, managed-job fswait resumption, project target
-- affinity, native guard fail-closed behaviour and the session generation
-- admission guard.
local root = assert(os.getenv("MCP_REAPER_ROOT"), "MCP_REAPER_ROOT is required")
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"), "MCP_REAPER_TEST_SPOOL is required")
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local json = H.json
local windows = package.config:sub(1, 1) == "\\"
local async = assert(loadfile(H.bridge .. "mcp_reaper_async.lua"))(H.check)

local function fresh(name)
    local reaper, state = fake.new()
    _G.reaper = reaper
    -- The real host exposes one stable reaper table; offline cases replace it.
    rawset(_G, "__mcp_reaper_native_guards_v1", nil)
    -- Minimal native edit/undo surface used by the real runtime's guard
    -- accounting. It intentionally does not simulate undo persistence.
    reaper.Undo_OnStateChangeEx2 = function() end
    reaper.Undo_BeginBlock2 = function() end
    reaper.Undo_EndBlock2 = function() end
    reaper.PreventUIRefresh = function() end
    reaper.TrackList_AdjustWindows = function() end
    reaper.UpdateArrange = function() end
    reaper.Undo_CanUndo2 = function() return "" end
    reaper.Undo_DoUndo2 = function() return 0 end
    local project = state.add_project("async-" .. name, "/fixture/" .. name .. ".rpp")
    state.active_project = project
    project.active = true
    return reaper, state, project
end

local function load_runtime(name)
    local reaper, state = fresh(name)
    local common = H.common()
    local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
        json, H.check, common, spool .. "/" .. name, H.bridge)
    return runtime, reaper, state, common
end

local function mock_ticket()
    return {ready = false, response = nil, error = nil}
end

local function read_job_file(runtime, job_id)
    local file = io.open(runtime.directory .. "/jobs/" .. job_id .. ".json", "rb")
    if not file then return nil end
    local source = file:read("*a")
    file:close()
    return json.decode(source)
end

local function list_job(runtime, job_id)
    for _, job in ipairs(runtime.handlers.list_jobs({}, nil).jobs) do
        if job.job_id == job_id then return job end
    end
end

local bridge_modules = {
    "mcp_reaper_analysis_worker.lua", "mcp_reaper_api_adapters.lua", "mcp_reaper_artifacts.lua",
    "mcp_reaper_async.lua", "mcp_reaper_bridge.lua", "mcp_reaper_bridge_fs.lua",
    "mcp_reaper_discovery_history.lua", "mcp_reaper_discovery_manifests.lua", "mcp_reaper_discovery.lua",
    "mcp_reaper_edit_requests.lua", "mcp_reaper_execution.lua", "mcp_reaper_items.lua",
    "mcp_reaper_json.lua", "mcp_reaper_midi.lua", "mcp_reaper_native_scripts.lua",
    "mcp_reaper_preference_registry.lua", "mcp_reaper_preferences.lua", "mcp_reaper_render.lua",
    "mcp_reaper_render_publisher.lua", "mcp_reaper_render_publisher_windows.lua",
    "mcp_reaper_runtime_resources.lua", "mcp_reaper_runtime_store.lua", "mcp_reaper_runtime_wire.lua",
    "mcp_reaper_runtime.lua", "mcp_reaper_take_fx.lua", "mcp_reaper_timeline.lua",
    "mcp_reaper_track_common.lua", "mcp_reaper_track_envelopes.lua", "mcp_reaper_track_fx.lua",
    "mcp_reaper_tracks.lua", "mcp_reaper_windows_cleanup.lua", "mcp_reaper_windows_render_copy.lua",
    "mcp_reaper_windows_worker.lua", "mcp_reaper_windows.lua", "mcp_reaper_workflows.lua",
}
local function copy_bridge_with_fake_client(name)
    local target = spool .. "/" .. name .. "-bridge"
    local native = target:gsub("/", "\\")
    os.execute('cmd.exe /D /C if not exist "' .. native .. '" mkdir "' .. native .. '" >NUL 2>NUL')
    for _, filename in ipairs(bridge_modules) do
        local input = assert(io.open(H.bridge .. filename, "rb"))
        local source = input:read("*a")
        input:close()
        local output = assert(io.open(target .. "/" .. filename, "wb"))
        assert(output:write(source))
        output:close()
    end
    local fake = [=[
local json, check, context = ...
local bridge = {}
function bridge.new(store)
    local self = {store = store, calls = {}, ticket = nil}
    _G.__fake_bridge_fs = self
    function self:enabled() return true end
    function self:degraded() return false end
    function self:mode() return "fast" end
    function self:attached() return true end
    function self:enqueue(operation, fields)
        return {ready = false, op = operation, fields = fields}
    end
    function self:step()
        self.steps = (self.steps or 0) + 1
        if _G.__fake_bridge_stall then return false end
        local ticket = self.ticket
        if not ticket or ticket.ready then return false end
        self.ticket = nil
        ticket.ready = true
        if ticket.op == "drain" and _G.__fake_bridge_fail_drain then
            ticket.error = "helper rejected the drain"
        end
        return true
    end
    function self:await(operation, fields)
        self.calls[#self.calls + 1] = {op = operation, fields = fields}
        if operation ~= "tick" and operation ~= "drain" then
            return {status = "applied", result = {}}
        end
        local ticket = {op = operation, ready = false}
        self.ticket = ticket
        coroutine.yield({__mcp_bridge_fs_wait_v1 = true, ticket = ticket})
        if ticket.error then error(ticket.error, 0) end
        if operation == "tick" then
            return {status = "applied", result = {tick_seq = fields.tick_seq}}
        end
        return {status = "draining"}
    end
    function self:drain() return true end
    return self
end
function bridge.command()
    error("the fake bridge-fs companion must not launch", 0)
end
return bridge
]=]
    local output = assert(io.open(target .. "/mcp_reaper_bridge_fs.lua", "wb"))
    assert(output:write(fake))
    output:close()
    return target
end

-- Q1: a claimed request is not answered while its handler is suspended, and
-- each reply belongs to its own key/claim. A durable acknowledgement is a
-- second suspension after the native step.
H.case("async request claims, two-ticket routing and durability ack", function()
    local claims, responses = {}, {}
    local mutations = 0
    local queue = async.requests({
        max_pending = 4,
        handle = function(body)
            mutations = mutations + 1
            coroutine.yield(async.wait(body.native_ticket))
            if body.native_ticket.error then error(body.native_ticket.error, 0) end
            if body.ack_ticket then
                coroutine.yield(async.wait(body.ack_ticket))
                if body.ack_ticket.error then error(body.ack_ticket.error, 0) end
            end
            return body.value
        end,
        complete = function(entry, ok, result)
            if not claims[entry.key] then return end
            claims[entry.key] = nil
            responses[#responses + 1] = {key = entry.key, ok = ok, result = result}
        end,
    })
    local first, second = mock_ticket(), mock_ticket()
    claims.first, claims.second = true, true
    queue:add("first", {native_ticket = first, value = "one"})
    queue:add("second", {native_ticket = second, value = "two"})
    H.check(mutations == 2, "handlers did not start exactly once")
    queue:drive(8)
    H.check(#responses == 0 and claims.first and claims.second,
        "a response or claim removal happened before the ticket settled")

    first.ready = true
    queue:drive(8)
    H.check(#responses == 1 and responses[1].key == "first" and responses[1].ok
        and responses[1].result == "one", "first ticket reply was misrouted")
    H.check(claims.second ~= nil, "second claim was removed by the first reply")

    second.ready = true
    queue:drive(8)
    H.check(#responses == 2 and responses[2].key == "second" and responses[2].result == "two",
        "second ticket reply was misrouted")

    local native, ack = mock_ticket(), mock_ticket()
    claims.durable = true
    queue:add("durable", {native_ticket = native, ack_ticket = ack, value = "durable"})
    H.check(mutations == 3, "durability request did not start once")
    native.ready = true
    queue:drive(8)
    H.check(#responses == 2 and claims.durable,
        "request replied before its durability acknowledgement")
    ack.ready = true
    queue:drive(8)
    H.check(#responses == 3 and responses[3].key == "durable" and not claims.durable,
        "durable request did not reply after its acknowledgement")
    H.check(mutations == 3, "durability acknowledgement replayed the mutation")
end)

-- Q2: a disconnected caller does not prove mutation failure. The handler still
-- completes once, but a late public reply is discarded.
H.case("async disconnect keeps mutation and discards the late reply", function()
    local claims, responses, mutations = {gone = true}, 0, 0
    local queue = async.requests({
        handle = function(body)
            mutations = mutations + 1
            coroutine.yield(async.wait(body.ticket))
            if body.ticket.error then error(body.ticket.error, 0) end
            return "applied"
        end,
        complete = function(entry, ok, result)
            if not claims[entry.key] then return end
            claims[entry.key] = nil
            responses = responses + 1
        end,
    })
    local ticket = mock_ticket()
    queue:add("gone", {ticket = ticket})
    claims.gone = nil -- the client removed its claim while the handler waited
    ticket.ready = true
    queue:drive(8)
    H.check(mutations == 1, "disconnected mutation was not completed exactly once")
    H.check(responses == 0, "a late reply was published for a removed claim")
    queue:drive(8)
    H.check(mutations == 1, "a late-turn drive replayed the disconnected mutation")
end)

-- Q3: helper loss after a native step is an explicit uncertain failure, never a
-- durable success, and the body is not replayed.
H.case("async helper failure records uncertainty without replay", function()
    local responses, mutations = {}, 0
    local queue = async.requests({
        handle = function(body)
            mutations = mutations + 1
            coroutine.yield(async.wait(body.ticket))
            if body.ticket.error then error(body.ticket.error, 0) end
            return "unexpected"
        end,
        complete = function(entry, ok, result)
            responses[#responses + 1] = {ok = ok, result = result}
        end,
    })
    local ticket = mock_ticket()
    queue:add("lost", {ticket = ticket})
    ticket.error = "helper lost after the native step; outcome uncertain"
    ticket.ready = true
    queue:drive(8)
    H.check(mutations == 1 and #responses == 1 and not responses[1].ok,
        "helper failure was not surfaced exactly once")
    H.check(tostring(responses[1].result):find("uncertain", 1, true) ~= nil,
        "helper failure lost its uncertainty text")
end)

-- Q3b: a bootstrap/fast-mode loss fails every unsettled ticket explicitly
-- instead of leaving claimed requests pinned forever.
H.case("async fail-closed transition settles all pending claims", function()
    local claims, responses, mutations = {a = true, b = true}, {}, 0
    local queue = async.requests({
        handle = function(body)
            mutations = mutations + 1
            coroutine.yield(async.wait(body.ticket))
            if body.ticket.error then error(body.ticket.error, 0) end
            return "unexpected"
        end,
        complete = function(entry, ok, result)
            if not claims[entry.key] then return end
            claims[entry.key] = nil
            responses[#responses + 1] = {key = entry.key, ok = ok, result = result}
        end,
    })
    local first, second = mock_ticket(), mock_ticket()
    queue:add("a", {ticket = first})
    queue:add("b", {ticket = second})
    H.check(mutations == 2, "pending handlers did not start")
    H.check(queue:fail_all("verified fast mode became unavailable") == 2,
        "fail-closed transition did not report both pending claims")
    queue:drive(8)
    H.check(#responses == 2 and not responses[1].ok and not responses[2].ok,
        "fail-closed transition left a claimed request unanswered")
    H.check(mutations == 2, "fail-closed transition replayed a handler")
end)

-- Q4: one maintenance coroutine, one pass at a time; a deferred ticket cannot
-- start a second overlapping pass.
H.case("async maintenance never overlaps", function()
    local first, second = mock_ticket(), mock_ticket()
    local enters, depth, overlaps, completed = 0, 0, 0, 0
    local maintenance = async.maintenance(function()
        enters = enters + 1
        depth = depth + 1
        if depth > 1 then overlaps = overlaps + 1 end
        local ticket = enters == 1 and first or second
        coroutine.yield(async.wait(ticket))
        depth = depth - 1
        completed = completed + 1
        return enters
    end)
    H.check(maintenance:step() == "wait", "first pass did not suspend")
    H.check(maintenance:step() == "wait", "unsettled pass was resumed")
    H.check(enters == 1 and overlaps == 0, "an unsettled maintenance pass overlapped")
    first.ready = true
    H.check(maintenance:step() == "done" and completed == 1, "settled pass did not complete")
    H.check(maintenance:step() == "wait" and enters == 2 and overlaps == 0,
        "second maintenance pass started while the first was still active")
    second.ready = true
    H.check(maintenance:step() == "done" and completed == 2, "second pass did not complete")
end)

if windows then
    -- J1: managed jobs preserve the same fswait marker. The suspended body is
    -- resumed exactly once after settlement and never re-executes its prefix.
    H.case("managed job fswait resumes exactly once", function()
        local runtime, reaper, state, common = load_runtime("job-fswait")
        local project = state.active_project
        local ticket = mock_ticket()
        _G.__mcp_async_ticket = ticket
        reaper.SetExtState("runtime-async", "runs", "0", false)
        local revision = common.project_revision(project.pointer)
        local started = runtime.handlers.start_lua_job({
            source = [[
                local runs = tonumber(reaper.GetExtState("runtime-async", "runs")) or 0
                reaper.SetExtState("runtime-async", "runs", tostring(runs + 1), false)
                coroutine.yield({__mcp_bridge_fs_wait_v1 = true, ticket = __mcp_async_ticket})
                if __mcp_async_ticket.error then error(__mcp_async_ticket.error, 0) end
                return "resumed"
            ]],
            expected_revision = revision,
        }, nil)
        local job_id = started.job.job_id
        for _ = 1, 4 do runtime.tick() end
        local waiting = runtime.handlers.get_job({job_id = job_id}, nil).job
        H.check((waiting.state == "running" or waiting.state == "queued")
            and reaper.GetExtState("runtime-async", "runs") == "1",
            "job body re-executed while its fswait ticket was unsettled")
        ticket.ready = true
        local terminal
        for _ = 1, 12 do
            runtime.tick()
            terminal = runtime.handlers.get_job({job_id = job_id}, nil).job
            if terminal.state == "completed" or terminal.state == "failed" then break end
        end
        H.check(terminal.state == "completed", "job fswait did not complete: " .. tostring(terminal.error))
        H.check(terminal.values[1].value == "resumed", "job fswait result was lost")
        H.check(reaper.GetExtState("runtime-async", "runs") == "1", "job fswait prefix ran more than once")
        _G.__mcp_async_ticket = nil
        runtime.shutdown("shutdown")
    end)

    -- J1a: while the terminal journal acknowledgement is pending, public reads
    -- expose only the last durable snapshot. Cancellation cannot replace the
    -- finalized result; forgetting is refused; acknowledgement exposes it once.
    H.case("terminal ack window hides unconfirmed completion", function()
        local runtime, reaper, state, common = load_runtime("terminal-window")
        local store = runtime.store
        local original_write = store.write_job
        local terminal_ticket, reached = mock_ticket(), false
        store.write_job = function(record)
            if record.persistence_phase == "terminal" then
                reached = true
                coroutine.yield(async.wait(terminal_ticket))
                if terminal_ticket.error then return false end
            end
            return original_write(record)
        end
        reaper.SetExtState("runtime-async", "terminal-runs", "0", false)
        local started = runtime.handlers.start_lua_job({
            source = [[
                local runs = tonumber(reaper.GetExtState("runtime-async", "terminal-runs")) or 0
                reaper.SetExtState("runtime-async", "terminal-runs", tostring(runs + 1), false)
                return "artifact-descriptor"
            ]],
            expected_revision = common.project_revision(state.active_project.pointer),
        }, nil)
        local job_id = started.job.job_id
        for _ = 1, 8 do
            runtime.tick()
            if reached then break end
        end
        H.check(reached, "terminal journal write was not held at its acknowledgement")
        local raw = read_job_file(runtime, job_id)
        H.check(raw.state == "running" or raw.state == "queued",
            "fixture terminal record was already durable: " .. tostring(raw.state))
        local get = runtime.handlers.get_job({job_id = job_id}, nil).job
        H.check(get.state == "running" and get.values == nil,
            "get_job exposed an unacknowledged completed descriptor")
        local original_jobs = store.jobs
        store.jobs = function()
            local current = read_job_file(runtime, job_id)
            return current and {current} or {}
        end
        local listed = list_job(runtime, job_id)
        store.jobs = original_jobs
        H.check(listed and listed.state == "running" and listed.values == nil,
            "list_jobs exposed an unacknowledged descriptor: "
                .. tostring(listed and listed.state) .. " values=" .. tostring(listed and listed.values))
        local cancelled = runtime.handlers.cancel_job({job_id = job_id}, nil).job
        H.check(cancelled.state == "running",
            "cancel during terminal acknowledgement returned an unconfirmed terminal state")
        H.expect_error(function()
            runtime.handlers.forget_job({job_id = job_id}, nil)
        end, "not durable yet", "forget during terminal acknowledgement")
        H.check(reaper.GetExtState("runtime-async", "terminal-runs") == "1",
            "terminal acknowledgement window replayed the producer body")

        terminal_ticket.ready = true
        local completed
        for _ = 1, 8 do
            runtime.tick()
            completed = runtime.handlers.get_job({job_id = job_id}, nil).job
            if completed.state == "completed" then break end
        end
        H.check(completed.state == "completed" and completed.values[1].value == "artifact-descriptor",
            "acknowledged terminal result was not published: " .. tostring(completed.error))
        H.check(reaper.GetExtState("runtime-async", "terminal-runs") == "1",
            "terminal acknowledgement replayed the producer body")
        store.write_job = original_write
        runtime.shutdown("shutdown")
    end)

    -- J1a2: a failed terminal acknowledgement keeps the nonterminal durable
    -- observation, retries publication, and never reruns or converts the fixed
    -- result into a cancellation.
    H.case("failed terminal ack retries without producer rerun", function()
        local runtime, reaper, state, common = load_runtime("terminal-retry")
        local store = runtime.store
        local original_write = store.write_job
        local terminal_ticket, reached, allow = mock_ticket(), false, false
        store.write_job = function(record)
            if record.persistence_phase == "terminal" and not allow then
                reached = true
                coroutine.yield(async.wait(terminal_ticket))
                return false
            end
            return original_write(record)
        end
        reaper.SetExtState("runtime-async", "retry-runs", "0", false)
        local started = runtime.handlers.start_lua_job({
            source = [[
                local runs = tonumber(reaper.GetExtState("runtime-async", "retry-runs")) or 0
                reaper.SetExtState("runtime-async", "retry-runs", tostring(runs + 1), false)
                return "retry-descriptor"
            ]],
            expected_revision = common.project_revision(state.active_project.pointer),
        }, nil)
        local job_id = started.job.job_id
        for _ = 1, 8 do
            runtime.tick()
            if reached then break end
        end
        H.check(reached, "terminal retry fixture did not reach the acknowledgement")
        terminal_ticket.ready = true
        runtime.tick() -- resume the failed terminal write
        local raw = read_job_file(runtime, job_id)
        H.check(raw.state == "running" or raw.state == "queued",
            "failed terminal acknowledgement changed the durable record")
        local get = runtime.handlers.get_job({job_id = job_id}, nil).job
        H.check(get.state == "running" and get.values == nil,
            "failed terminal acknowledgement exposed a completed descriptor")
        local original_jobs = store.jobs
        store.jobs = function()
            local current = read_job_file(runtime, job_id)
            return current and {current} or {}
        end
        local listed = list_job(runtime, job_id)
        store.jobs = original_jobs
        H.check(listed and listed.state == "running" and listed.values == nil,
            "list_jobs exposed a completed descriptor after a failed terminal ack")
        local cancelled = runtime.handlers.cancel_job({job_id = job_id}, nil).job
        H.check(cancelled.state == "running", "failed terminal ack was overwritten by cancellation")
        H.expect_error(function()
            runtime.handlers.forget_job({job_id = job_id}, nil)
        end, "not durable yet", "forget after failed terminal ack")
        H.check(reaper.GetExtState("runtime-async", "retry-runs") == "1",
            "failed terminal acknowledgement replayed the producer body")

        allow = true
        local completed
        for _ = 1, 8 do
            runtime.tick()
            completed = runtime.handlers.get_job({job_id = job_id}, nil).job
            if completed.state == "completed" then break end
        end
        H.check(completed.state == "completed" and completed.values[1].value == "retry-descriptor",
            "terminal retry did not publish the fixed result: " .. tostring(completed.error))
        H.check(reaper.GetExtState("runtime-async", "retry-runs") == "1",
            "terminal retry replayed the producer body")
        store.write_job = original_write
        runtime.shutdown("shutdown")
    end)

    -- J1b: a terminal finalizer's journal wait remains durable after the
    -- originating tab is deleted; no native edit may resume.
    H.case("terminal finalizer survives a deleted target", function()
        local runtime, reaper, state, common = load_runtime("finalizer-deleted")
        local project = state.active_project
        local ticket = mock_ticket()
        _G.__mcp_final_ticket = ticket
        local started = runtime.handlers.start_lua_job({
            source = [[
                mcp.finally(function()
                    coroutine.yield({__mcp_bridge_fs_wait_v1 = true, ticket = __mcp_final_ticket})
                    if __mcp_final_ticket.error then error(__mcp_final_ticket.error, 0) end
                    reaper.SetExtState("runtime-async", "finalizer-durable", "yes", false)
                end)
                return true
            ]],
            expected_revision = common.project_revision(project.pointer),
        }, nil)
        local job_id = started.job.job_id
        for _ = 1, 4 do runtime.tick() end
        H.check(reaper.GetExtState("runtime-async", "finalizer-durable") == "",
            "finalizer completed before its ticket settled")
        for index = #state.projects, 1, -1 do
            if state.projects[index] == project then table.remove(state.projects, index) end
        end
        state.active_project = nil
        ticket.ready = true
        local terminal
        for _ = 1, 12 do
            runtime.tick()
            terminal = runtime.handlers.get_job({job_id = job_id}, nil).job
            if terminal.state == "completed" or terminal.state == "failed" then break end
        end
        H.check(terminal.state == "completed",
            "deleted-target finalizer lost its terminal record: " .. tostring(terminal.error))
        H.check(reaper.GetExtState("runtime-async", "finalizer-durable") == "yes",
            "deleted-target finalizer did not run once")
        _G.__mcp_final_ticket = nil
        runtime.shutdown("shutdown")
    end)

    -- J2: three sequential jobs each perform a native wait followed by a
    -- durability acknowledgement. This is the scheduler pattern used by the
    -- public helper-backed waveform jobs; each body resumes exactly once.
    H.case("three sequential helper-backed jobs with durable acks", function()
        local runtime, reaper, state, common = load_runtime("sequential-jobs")
        local project = state.active_project
        for index = 1, 3 do
            local revision = common.project_revision(project.pointer)
            local native_ticket, ack_ticket = mock_ticket(), mock_ticket()
            _G.__mcp_job_native, _G.__mcp_job_ack, _G.__mcp_job_index =
                native_ticket, ack_ticket, index
            reaper.SetExtState("runtime-async", "job-runs", "0", false)
            local started = runtime.handlers.start_lua_job({
                source = [[
                    local runs = tonumber(reaper.GetExtState("runtime-async", "job-runs")) or 0
                    reaper.SetExtState("runtime-async", "job-runs", tostring(runs + 1), false)
                    coroutine.yield({__mcp_bridge_fs_wait_v1 = true, ticket = __mcp_job_native})
                    if __mcp_job_native.error then error(__mcp_job_native.error, 0) end
                    coroutine.yield({__mcp_bridge_fs_wait_v1 = true, ticket = __mcp_job_ack})
                    if __mcp_job_ack.error then error(__mcp_job_ack.error, 0) end
                    return "wave-" .. __mcp_job_index
                ]],
                expected_revision = revision,
            }, nil)
            local job_id = started.job.job_id
            for _ = 1, 4 do runtime.tick() end
            H.check(reaper.GetExtState("runtime-async", "job-runs") == "1",
                "sequential job " .. index .. " ran its body before the native ticket settled")
            native_ticket.ready, ack_ticket.ready = true, true
            local terminal
            for _ = 1, 12 do
                runtime.tick()
                terminal = runtime.handlers.get_job({job_id = job_id}, nil).job
                if terminal.state == "completed" or terminal.state == "failed" then break end
            end
            H.check(terminal.state == "completed" and terminal.values[1].value == "wave-" .. index,
                "sequential job " .. index .. " did not complete: " .. tostring(terminal.error))
            H.check(reaper.GetExtState("runtime-async", "job-runs") == "1",
                "sequential job " .. index .. " re-ran its body across acknowledgements")
        end
        _G.__mcp_job_native, _G.__mcp_job_ack, _G.__mcp_job_index = nil, nil, nil
        runtime.shutdown("shutdown")
    end)

    -- P1: an explicit target is restored before suspension, reselected before
    -- resumption and restored afterwards. A closed project fails before the
    -- post-wait native edit.
    H.case("project target affinity around a deferred wait", function()
        local runtime, reaper, state = load_runtime("project-affinity")
        local first = state.active_project
        local second = state.add_project("async-second", "/fixture/second.rpp")
        local first_id, second_id = runtime.project_id(first.pointer), runtime.project_id(second.pointer)
        H.check(runtime.project_id(state.active_project.pointer) == first_id, "fixture active project changed")
        local ticket, entered, edits, resumed_pointer = mock_ticket(), 0, 0, nil
        local thread = coroutine.create(function()
            return runtime.with_target({project_id = second_id}, function(pointer)
                entered = entered + 1
                coroutine.yield(async.wait(ticket))
                if ticket.error then error(ticket.error, 0) end
                resumed_pointer, edits = pointer, edits + 1
                return pointer
            end)
        end)
        local ok, marker = coroutine.resume(thread)
        H.check(ok and async.is_wait(marker), "target callback did not suspend on its ticket")
        H.check(entered == 1 and edits == 0, "target callback ran native work before resumption")
        H.check(state.active_project.pointer == first.pointer, "original project was not restored before suspension")
        local switched = state.add_project("async-switched", "/fixture/switched.rpp")
        reaper.SelectProjectInstance(switched.pointer)
        ticket.ready = true
        local resumed, value = coroutine.resume(thread)
        H.check(resumed and value == second.pointer and edits == 1 and resumed_pointer == second.pointer,
            "target callback did not resume exactly once on the intended project")
        H.check(state.active_project.pointer == first.pointer, "original project was not restored after completion")

        local third = state.add_project("async-nested", "/fixture/nested.rpp")
        local third_id = runtime.project_id(third.pointer)
        local nested_ticket = mock_ticket()
        local nested_resumed
        local nested_thread = coroutine.create(function()
            return runtime.with_target({project_id = second_id}, function()
                return runtime.with_target({project_id = third_id}, function(pointer)
                    coroutine.yield(async.wait(nested_ticket))
                    if nested_ticket.error then error(nested_ticket.error, 0) end
                    nested_resumed = pointer
                    return pointer
                end)
            end)
        end)
        local nested_ok, nested_marker = coroutine.resume(nested_thread)
        H.check(nested_ok and async.is_wait(nested_marker) and state.active_project.pointer == first.pointer,
            "nested target scope did not restore the user's project before suspension")
        nested_ticket.ready = true
        local nested_done, nested_value = coroutine.resume(nested_thread)
        H.check(nested_done and nested_value == third.pointer and nested_resumed == third.pointer,
            "nested target scope did not resume its intended project")
        H.check(state.active_project.pointer == first.pointer,
            "nested target scopes did not restore the original project")
        for index = #state.projects, 1, -1 do
            if state.projects[index] == third then table.remove(state.projects, index) end
        end

        local closed_ticket = mock_ticket()
        local closed_entered, closed_edits = 0, 0
        local closed_thread = coroutine.create(function()
            return runtime.with_target({project_id = second_id}, function()
                closed_entered = closed_entered + 1
                coroutine.yield(async.wait(closed_ticket))
                if closed_ticket.error then error(closed_ticket.error, 0) end
                closed_edits = closed_edits + 1
            end)
        end)
        local closed_ok, closed_marker = coroutine.resume(closed_thread)
        H.check(closed_ok and async.is_wait(closed_marker), "closed-project request did not suspend")
        for index = #state.projects, 1, -1 do
            if state.projects[index] == second then table.remove(state.projects, index) end
        end
        state.active_project = first
        first.active = true
        closed_ticket.ready = true
        local resumed_closed, problem = coroutine.resume(closed_thread)
        H.check(not resumed_closed and tostring(problem):find("closed or was replaced", 1, true) ~= nil,
            "closed project did not fail before resumption")
        H.check(closed_ticket.ready and tostring(closed_ticket.error):find("closed or was replaced", 1, true) ~= nil,
            "closed project did not mark its waiter ticket as failed")
        H.check(closed_entered == 1 and closed_edits == 0,
            "closed project resumed the callback or applied a second native edit")
        runtime.shutdown("shutdown")
    end)

    -- G1: an undo/edit group or UI-refresh guard cannot span a filesystem wait.
    -- The wait is failed closed inside the same turn so the group can unwind.
    H.case("native undo and UI guards fail closed across await", function()
        local runtime, reaper, state, common = load_runtime("native-guards")
        local first = state.active_project
        local second = state.add_project("async-guarded", "/fixture/guarded.rpp")
        local second_id = runtime.project_id(second.pointer)
        local ticket = mock_ticket()
        local outer_yields, edits = 0, 0
        local thread = coroutine.create(function()
            return runtime.with_target({project_id = second_id}, function()
                return common.group_edit(second.pointer, "MCP: async guard", function()
                    coroutine.yield(async.wait(ticket))
                    if ticket.error then error(ticket.error, 0) end
                    edits = edits + 1
                    return true
                end)
            end)
        end)
        local ok, marker = coroutine.resume(thread)
        H.check(ok and not async.is_wait(marker), "undo guard allowed an outer filesystem suspension")
        if async.is_wait(marker) then outer_yields = outer_yields + 1 end
        H.check(outer_yields == 0, "undo guard yielded to the deferred scheduler")
        H.check(ticket.ready and tostring(ticket.error):find("edit group", 1, true) ~= nil,
            "undo guard wait was not failed closed")
        H.check(edits == 0, "native edit continued after the undo guard failure")
        H.check(state.active_project.pointer == first.pointer, "selection was not restored after guard failure")

        local ui_ticket = mock_ticket()
        reaper.PreventUIRefresh(1)
        local ui_thread = coroutine.create(function()
            return runtime.with_target({project_id = second_id}, function()
                coroutine.yield(async.wait(ui_ticket))
                if ui_ticket.error then error(ui_ticket.error, 0) end
                edits = edits + 1
            end)
        end)
        local _, ui_marker = coroutine.resume(ui_thread)
        reaper.PreventUIRefresh(-1)
        H.check(not async.is_wait(ui_marker), "UI guard allowed a deferred suspension")
        H.check(ui_ticket.ready and tostring(ui_ticket.error):find("UI refresh", 1, true) ~= nil,
            "UI guard wait was not failed closed")
        H.check(edits == 0, "native edit continued after the UI guard failure")
        runtime.shutdown("shutdown")
    end)

    -- O1: a reload of the same instance/session generation blocks the old Lua
    -- runtime from admitting native work without a manifest filesystem probe.
    H.case("session generation reload blocks old native admission", function()
        local runtime, reaper, state = load_runtime("generation")
        H.check(runtime.generation_current(), "initial runtime generation was not current")
        local other = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
            json, H.check, H.common(), spool .. "/generation", H.bridge)
        H.check(other.session_id ~= runtime.session_id, "reload reused the session ID")
        H.check(other.generation_current(), "reloaded runtime generation was not current")
        H.check(not runtime.generation_current(), "old runtime still owned the session generation")
        H.expect_error(function()
            runtime.dispatch("execute_lua_typed", {source = "return 1"})
        end, "generation was replaced", "stale generation native admission")
        _G.reaper = reaper
        other.shutdown("shutdown")
    end)

    H.case("no verified companion is explicitly degraded", function()
        local runtime = load_runtime("degraded")
        H.check(runtime.bridge_mode() == "degraded", "no-companion runtime was not degraded: " .. runtime.bridge_mode())
        H.check(not runtime.async_available(), "degraded runtime still advertised deferred fast mode")
        runtime.shutdown("shutdown")
    end)

    -- S1: fast shutdown orders an explicit tick(0) acknowledgement before the
    -- retirement drain. An unacknowledged/refused drain leaves uncertainty and
    -- never publishes a Lua retirement proof.
    H.case("fast shutdown sequences stopping tick before retirement drain", function()
        local bridge_dir = copy_bridge_with_fake_client("fast-shutdown")
        local reaper, state = fresh("fast-shutdown")
        reaper.file_exists = function(path) return path:find("artifact-worker.json", 1, true) ~= nil end
        _G.__fake_bridge_fail_drain = nil
        local runtime = assert(loadfile(bridge_dir .. "/mcp_reaper_runtime.lua"))(
            json, H.check, H.common(), spool .. "/fast-shutdown", bridge_dir .. "/")
        H.check(runtime.async_available(), "verified fake companion did not enable deferred fast mode")
        H.check(runtime.bridge_mode() == "fast", "fake attached client did not report fast mode")
        runtime.shutdown("shutdown")
        local state_result = runtime.shutdown_state
        H.check(state_result and state_result.stopping_ack and state_result.drain_ack,
            "fast shutdown did not acknowledge tick(0) and drain")
        local shutdown_calls = {}
        for _, call in ipairs(_G.__fake_bridge_fs.calls) do
            if call.op == "drain" or call.op == "tick" and call.fields and call.fields.tick_unix_ms == 0 then
                shutdown_calls[#shutdown_calls + 1] = call
            end
        end
        H.check(#shutdown_calls == 2 and shutdown_calls[1].op == "tick"
            and shutdown_calls[1].fields.tick_unix_ms == 0
            and shutdown_calls[2].op == "drain"
            and shutdown_calls[2].fields.retire_generation_reason == "shutdown",
            "fast shutdown did not order tick(0) before the retirement drain")

        local deferred_dir = copy_bridge_with_fake_client("fast-shutdown-deferred")
        local deferred_reaper = fresh("fast-shutdown-deferred")
        deferred_reaper.file_exists = function(path) return path:find("artifact-worker.json", 1, true) ~= nil end
        _G.__fake_bridge_fail_drain = nil
        local deferred = assert(loadfile(deferred_dir .. "/mcp_reaper_runtime.lua"))(
            json, H.check, H.common(), spool .. "/fast-shutdown-deferred", deferred_dir .. "/")
        local fake_deferred = _G.__fake_bridge_fs
        deferred.begin_shutdown("bridge_replaced")
        local passes, status = 0, "waiting"
        while passes < 20 and status ~= "done" and status ~= "error" do
            local before = fake_deferred.steps or 0
            status = deferred.step_shutdown()
            H.check((fake_deferred.steps or 0) - before <= 1,
                "a deferred shutdown turn performed more than one client step")
            passes = passes + 1
        end
        H.check(status == "done" and passes > 1,
            "deferred shutdown did not complete across turns: " .. tostring(status))
        H.check(deferred.shutdown_state.stopping_ack and deferred.shutdown_state.drain_ack,
            "deferred shutdown lost its tick/drain acknowledgements")
        deferred.finish_shutdown()

        local bridge_dir2 = copy_bridge_with_fake_client("fast-shutdown-fail")
        local reaper2 = fresh("fast-shutdown-fail")
        reaper2.file_exists = function(path) return path:find("artifact-worker.json", 1, true) ~= nil end
        _G.__fake_bridge_fail_drain = true
        local failing = assert(loadfile(bridge_dir2 .. "/mcp_reaper_runtime.lua"))(
            json, H.check, H.common(), spool .. "/fast-shutdown-fail", bridge_dir2 .. "/")
        failing.shutdown("shutdown")
        local failed = failing.shutdown_state
        H.check(failed and failed.stopping_ack and not failed.drain_ack and failed.uncertain,
            "refused retirement drain was reported as durable success")
        local proof = io.open(failing.store.retired_generation_path(failing.session_id), "rb")
        H.check(proof == nil, "fast shutdown published a Lua retirement proof without a drain ack")
        if proof then proof:close() end
        _G.__fake_bridge_fail_drain = nil

        local stalled_dir = copy_bridge_with_fake_client("fast-shutdown-stalled")
        local stalled_reaper = fresh("fast-shutdown-stalled")
        stalled_reaper.file_exists = function(path) return path:find("artifact-worker.json", 1, true) ~= nil end
        _G.__fake_bridge_stall = true
        local stalled = assert(loadfile(stalled_dir .. "/mcp_reaper_runtime.lua"))(
            json, H.check, H.common(), spool .. "/fast-shutdown-stalled", stalled_dir .. "/")
        stalled.shutdown("shutdown")
        H.check(stalled.shutdown_state and stalled.shutdown_state.uncertain
            and not stalled.shutdown_state.drain_ack,
            "atexit shutdown falsely confirmed an unsettled drain")
        _G.__fake_bridge_stall = nil
    end)
end

H.finish("runtime-async-dispatch")
