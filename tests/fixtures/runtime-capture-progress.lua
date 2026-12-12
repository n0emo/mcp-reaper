-- Offline Lua 5.4. Set MCP_REAPER_ROOT and MCP_REAPER_TEST_SPOOL (empty scratch).
-- Pass --linux for the actual mirror, optionally --slow to hold the writer
-- lock for 110 turns of at least 50 ms each as well as advancing fake time.
local root, spool = assert(os.getenv("MCP_REAPER_ROOT")), assert(os.getenv("MCP_REAPER_TEST_SPOOL"))
local H = dofile(root .. "/tests/fixtures/provider-contracts/harness.lua")
local fake = dofile(H.fixture .. "fake_reaper.lua")
local state
reaper, state = fake.new()
local project = state.add_project("capture", "/fixture/capture.rpp")
state.active_project = project
local common = H.common()
local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
    H.json, H.check, common, spool .. "/capture", H.bridge)
local store = runtime.store
local capture = "Capturing pre-FX audio"
local final_message = "Waiting for the final analysis blocks"
local function tick()
    local status, problem = runtime.tick()
    assert(status ~= "error", tostring(problem or runtime.last_maintenance_error))
end
local function start(callback)
    return runtime.start_native_job(project.pointer, {
        read_only = true, cooperative_cancel = true, deadline_seconds = 60,
        expected_revision = common.project_revision(project.pointer),
    }, function(api)
        api.analysis_worker_ready = true
        return callback(api)
    end).job.job_id
end
local function view(id) return runtime.handlers.get_job({job_id = id}).job end
local function capture_yield(api, progress)
    api.capture_progress(progress, capture)
    api.yield()
end
local function replace(fn, name, value)
    for i = 1, 100 do
        local key, old = debug.getupvalue(fn, i)
        if key == name then
            if value ~= nil then debug.setupvalue(fn, i, value) end
            return old
        end
    end
    error("missing " .. name)
end

-- Run the real capture loop with one frame per block and a consumer that
-- has already acknowledged every block on its first check.
local function immediate_consumer(analysis)
    replace(analysis._capture, "open_capture", function(_, api)
        return 1, function()
            return api.main(function() return {0,0,0,0,0,0,0,0}, true end)
        end, function() end
    end)
    replace(analysis._capture, "publish_pcm", function() end)
    replace(analysis._capture, "acknowledge", function() return {} end)
end

-- On Linux also exercise the real private queue, mirror, and disk journal.
if arg[1] == "--linux" then
    assert(store.open_request_queue())
    tick()
    -- Publication faults pause admission without starving existing jobs.
    -- Exercise both a false result and an exception, then recover.
    local original = store.heartbeat
    local advanced = 0
    local pending = start(function(api)
        advanced = advanced + 1
        api.yield()
        advanced = advanced + 1
    end)
    store.heartbeat = function() return false end
    state.time = state.time + 1.1
    tick()
    assert(runtime.publication_failed and advanced == 1)
    store.heartbeat = function() error("injected publication failure") end
    state.time = state.time + 1.1
    tick()
    assert(runtime.publication_failed and advanced == 2 and view(pending).state == "completed")
    store.heartbeat = original
    state.time = state.time + 1.1
    tick()
    assert(not runtime.publication_failed)
    -- Hold the mirror's generation lock while the fake host advances more
    -- than five seconds. A synchronous retry would wait for the watchdog.
    local function quote(s) return "'" .. s:gsub("'", "'\\''") .. "'" end
    local function hold_lock(tag, directory)
        local release = spool .. "/release-" .. tag
        local lock = assert(io.popen("exec /usr/bin/perl -MFcntl=:flock -e " .. quote([[
        open(my $d, "<", $ARGV[0]) or die;
        flock($d, LOCK_EX) or die;
        $| = 1; print "held\n";
        alarm 20;
        until (-f $ARGV[1]) { select undef, undef, undef, 0.01; }
    ]]) .. " -- " .. quote(directory or store.directory) .. " " .. quote(release)))
        assert(lock:read("*l") == "held")
        return function()
            assert(io.open(release, "wb")):close()
            assert(lock:close(), "The deferred callback waited for the lock watchdog")
        end
    end
    local unlock = hold_lock("slow")
    local id = start(function(api)
        capture_yield(api, 0.25)
        while not api.cancelled() do capture_yield(api, 0.5) end
    end)
    runtime.register_artifact({job_id = id}, "art1_" .. ("b"):rep(32), "export")
    tick()
    if arg[2] == "--slow" then
        for _ = 1, 110 do
            assert(os.execute("sleep 0.05"))
            state.time = state.time + 0.05
            tick()
            assert(not view(id).progress)
        end
    else
        state.time = state.time + 5.5
        tick()
    end
    assert(view(id).progress == nil)
    local function disk()
        local file = assert(io.open(store.job_path(runtime.instance_id, id), "rb"))
        local record = H.json.decode(file:read("*a"))
        file:close()
        return record
    end
    assert(disk().persistence_phase == "running" and not disk().progress)
    unlock()
    for _ = 1, 200 do
        os.execute("sleep 0.01")
        tick()
        if view(id).progress == 0.25 then break end
    end
    assert(view(id).progress == 0.25)
    assert(disk().progress >= 0.25 and disk().artifact_producer.kind == "export")
    runtime.handlers.cancel_job({job_id = id})
    for _ = 1, 200 do
        tick()
        if disk().state == "cancelled" then break end
        os.execute("sleep 0.01")
    end
    assert(disk().state == "cancelled")
    local function stalled_transition(outcome, staged)
        local release = hold_lock(staged and outcome .. "-commit" or outcome,
            staged and store.directory .. "/jobs" or store.directory)
        local observed
        id = start(function(api)
            capture_yield(api, 0.25)
            if outcome == "completed" then
                api.capture_progress(1, final_message)
                assert(api.flush_capture_progress())
                observed = disk().progress
            else
                local cancelled, reason = api.cancelled()
                assert(cancelled)
                observed = reason
            end
        end)
        tick()
        if staged then
            -- Prove the worker has already staged bytes before requesting
            -- cancellation. It is now blocked at the final commit lock.
            local child = replace(store.submit_capture_progress, "linux_pump").children[2]
            local path = store.job_path(runtime.instance_id, id) .. "." .. child.pid .. ".tmp"
            local file
            for _ = 1, 200 do
                file = io.open(path, "rb")
                if file then break end
                os.execute("sleep 0.01")
            end
            assert(file, "No staged progress journal appeared"):close()
        end
        if outcome == "cancelled" then runtime.handlers.cancel_job({job_id = id}) end
        if outcome == "expired" then state.time = state.time + 61 end
        for _ = 1, 4 do tick() end
        assert(disk().state == "running" and view(id).progress == nil)
        if outcome == "completed" then assert(not observed) else assert(observed == outcome) end
        release()
        for _ = 1, 200 do
            tick()
            if disk().state == outcome then break end
            os.execute("sleep 0.01")
        end
        assert(disk().state == outcome, disk().error or outcome)
        if outcome == "completed" then assert(observed == 1) end
    end
    for _, outcome in ipairs({"cancelled", "expired", "completed"}) do
        stalled_transition(outcome, false)
        stalled_transition(outcome, true)
    end
    -- Require the actual Perl acknowledgement. A rejected final ticket
    -- followed by a successful synchronous retry must fail this test.
    local analysis = assert(loadfile(H.bridge .. "mcp_reaper_analysis_worker.lua"))(
        H.json, H.check, common, {runtime = runtime, store = store})
    immediate_consumer(analysis)
    local submit, poll, write = store.submit_capture_progress, store.poll_capture_progress, store.write_job
    local control, publish = store.read_control, store.publish_control
    local final_ticket, final_ack, sealed, retries, release_final
    local barriers = 0
    local original_barrier = replace(write, "progress_barrier", function()
        barriers = barriers + 1
        error("Capture flush attempted a synchronous lock barrier")
    end)
    store.submit_capture_progress = function(record)
        if record.progress == 1 and not release_final then
            -- Block the final ticket itself, after any fractional ticket
            -- has settled. The one-block case has no prior progress.
            release_final = hold_lock("final-" .. record.job_id, store.directory .. "/jobs")
        end
        local ticket, reason = submit(record)
        if record.progress == 1 and ticket then
            assert(record.message == final_message and not final_ticket)
            final_ticket = ticket
        end
        return ticket, reason
    end
    store.poll_capture_progress = function(ticket)
        local ack = poll(ticket)
        if ticket == final_ticket and ack ~= nil then final_ack = ack end
        return ack
    end
    store.write_job = function(record)
        if record.state == "running" and record.progress == 1 then retries = retries + 1 end
        return write(record)
    end
    store.read_control = function() end
    store.publish_control = function(_, name)
        local record = disk()
        assert(name == "sealed.json" and final_ticket, "The final capture frame was never submitted")
        assert(final_ack == final_ticket, "Perl did not acknowledge the final capture ticket")
        assert(retries == 0, "A synchronous journal retry masked a rejected final frame")
        assert(record.state == "running" and record.progress == 1 and record.message == final_message)
        assert(view(id).progress == 1)
        sealed = true
        return true
    end
    for _, frames in ipairs({1, 2}) do
        final_ticket, final_ack, sealed, retries, release_final = nil, nil, false, 0, nil
        id = start(function(api)
            local flush = api.flush_capture_progress
            api.flush_capture_progress = function()
                assert(api.artifact_job.record.progress == 1 and api.artifact_job.record.message == final_message,
                    "Immediate final-block acknowledgement skipped the 100% update")
                return flush()
            end
            return analysis._capture(project.pointer, api, spool, api.artifact_owner,
                {channels = 8, frame_count = frames}, "artifact", nil, {close = function() return true end})
        end)
        for _ = 1, 200 do
            tick()
            if final_ticket or store.terminal[disk().state] then break end
            os.execute("sleep 0.01")
        end
        assert(final_ticket and release_final, disk().error or "Missing final progress ticket")
        for _ = 1, 4 do
            tick()
            assert(not sealed and final_ack == nil and retries == 0 and barriers == 0)
            assert(disk().state == "running" and disk().progress ~= 1 and view(id).progress ~= 1)
        end
        release_final()
        for _ = 1, 200 do
            tick()
            if store.terminal[disk().state] then break end
            os.execute("sleep 0.01")
        end
        local done = disk()
        assert(sealed and done.state == "completed" and retries == 0 and barriers == 0,
            done.error or "missing final ack")
        assert(done.progress == 1 and view(id).progress == 1, "Completion lost the acknowledged 100% update")
    end
    replace(write, "progress_barrier", original_barrier)
    store.submit_capture_progress, store.poll_capture_progress, store.write_job = submit, poll, write
    store.read_control, store.publish_control = control, publish
    -- Same process and instance, different session. Even a late request
    -- addressed to the old mirror cannot replace the disk journal.
    id = start(function(api) api.yield() end)
    tick()
    local old = disk()
    local session = ("f"):rep(32)
    local successor = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
        H.json, H.check, spool .. "/capture", runtime.instance_id, session)
    assert(successor.open_request_queue() and successor.heartbeat(false))
    old.message, old.progress = capture, 0.6
    local stale = assert(store.submit_capture_progress(old))
    for _ = 1, 200 do
        if store.poll_capture_progress(stale) == false then break end
        os.execute("sleep 0.01")
    end
    assert(store.poll_capture_progress(stale) == false and not disk().progress)
    runtime.shutdown("bridge_replaced")
    store.close_request_queue()
    assert(disk().state == "lost" and successor.manifest(runtime.instance_id).session_id == session)
    -- Even the explicit stop fence can revoke a queued R while the spool
    -- lock is unavailable. The job commit lock is separate from discovery.
    id = runtime.instance_id .. "-" .. ("d"):rep(32)
    old.job_id, old.session_id, old.progress, old.message = id, session, nil, nil
    assert(successor.write_job(old))
    local release = hold_lock("revoke")
    old.progress, old.message = 0.6, capture
    assert(successor.submit_capture_progress(old))
    assert(successor.stop_capture_progress())
    old.state, old.persistence_phase = "cancelled", "terminal"
    assert(successor.write_job(old))
    release()
    assert(successor.heartbeat(true))
    successor.close_request_queue()
    assert(disk().state == "cancelled")

    -- Inject failures only in isolated copies of the progress child's code.
    -- Never signal a host process or modify the installed Perl environment.
    local function fault_store(tag, pattern, replacement)
        local s = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
            H.json, H.check, spool .. "/" .. tag, runtime.instance_id, session)
        local pump = replace(s.heartbeat, "pump_heartbeat")
        local source = replace(pump, "linux_mirror")
        local changed, count = source:gsub(pattern, function() return replacement end, 1)
        assert(count == 1, pattern)
        replace(pump, "linux_mirror", changed)
        assert(s.open_request_queue() and s.heartbeat(false))
        return s
    end
    -- A failed child bootstrap must not register the volatile transport.
    for tag, pattern in pairs({
        lock = "sysopen%(my %$independent,",
        decoder = "%$host = %$supervisor;%s*require JSON::PP;",
    }) do
        local failure = tag == "lock" and "exit 1; sysopen(my $independent," or "exit 1;"
        local s = fault_store(tag, pattern, failure)
        assert(not s.request_queue_current() and not s.manifest(runtime.instance_id).request_transport)
        assert(s.heartbeat(true))
        s.close_request_queue()
    end

    -- Exit with a real R outstanding, after registration. The retained fd
    -- must not keep this job or another capture stuck behind a dead child.
    local failed = fault_store("exit", "capture_progress%(%) unless %$ending;", "exit 1 if requested();")
    old.state, old.persistence_phase, old.progress, old.message = "running", "running", nil, nil
    assert(failed.write_job(old))
    old.progress, old.message = 0.25, capture
    local ticket = assert(failed.submit_capture_progress(old))
    local ack
    for _ = 1, 200 do
        ack = failed.poll_capture_progress(ticket)
        if ack ~= nil then break end
        os.execute("sleep 0.01")
    end
    assert(ack == false and replace(failed.poll_capture_progress, "capture_pending") == nil)
    assert(not failed.heartbeat(false))
    local submitted, reason = failed.submit_capture_progress(old)
    assert(not submitted and reason ~= "busy")
    old.state, old.persistence_phase = "cancelled", "terminal"
    assert(failed.write_job(old))
    assert(not failed.heartbeat(true) and not failed.retire_generation("shutdown"))
    print("PASS Linux capture mirror")
    return
end

-- Drive the real Lua mailbox protocol deterministically on any host. Replace
-- only the OS resources, lock barrier and disk writes, never the scheduler.
local slot = assert(io.tmpfile())
assert(slot:write(("a"):rep(32) .. "-"))
local function read(at, count)
    assert(slot:seek("set", at))
    return slot:read(count)
end
local function put(at, bytes)
    assert(slot:seek("set", at))
    assert(slot:write(bytes))
end
local function frame()
    assert(read(32, 1) == "R")
    return read(33, 48), H.json.decode(read(89, tonumber(read(81, 8))))
end
local barriers, disk, transitions = 0, {}, {}
replace(store.submit_capture_progress, "capture_slot", slot)
local pump, child_state = {pipe = true}
replace(store.submit_capture_progress, "linux_pump", pump)
replace(store.submit_capture_progress, "request_queue", {})
replace(store.write_job, "progress_barrier", function()
    assert(read(32, 1) == "C")
    barriers = barriers + 1
    return barriers > 1
end)
replace(store.write_job, "publish", function(_, record)
    assert(io.type(slot) == "closed file" or child_state == "Z" or read(32, 1) ~= "R"
        or select(2, frame()).job_id ~= record.job_id)
    disk[record.job_id] = H.json.decode(H.json.encode(record))
    transitions[#transitions + 1] = record.state
    return true
end)
replace(store.write_job, "publish_reserved", function() end)
store.heartbeat = function(stopping) return not stopping or store.stop_capture_progress() end
store.retire_generation = function() return true end
store.read_job = function(id) return disk[id] end
store.jobs = function() return {} end
local function acknowledge()
    local token, payload = frame()
    disk[payload.job_id] = payload
    put(32, "+" .. token)
end

local checks = 0
local id = start(function(api)
    for i = 1, 5 do
        assert(not api.cancelled())
        checks = checks + 1
        capture_yield(api, i / 10)
    end
    assert(api.cancelled())
end)
tick()
local first, snapshot = frame()
assert(snapshot.progress == 0.1 and snapshot.job_id == id)
state.time = state.time + 5.5
tick()
tick()
assert(barriers == 0 and checks == 3 and frame() == first and not view(id).progress)
disk[id] = snapshot
put(32, "+")
tick()
local second, latest = frame()
assert(first ~= second and latest.progress == 0.4 and view(id).progress == 0.1)
tick()
assert(checks == 5 and frame() == second)
runtime.handlers.cancel_job({job_id = id})
assert(barriers == 0 and frame() == second and disk[id].state == "running")
tick()
tick()
assert(view(id).progress == 0.1 and frame() == second and barriers == 0)
assert(not pcall(runtime.handlers.forget_job, {job_id = id}))
acknowledge()
tick()
assert(view(id).state == "cancelled" and disk[id].state == "cancelled")
assert(transitions[#transitions - 1] == "cancelling")

-- A failed supervisor is not by itself permission to overwrite a job.
-- Confirm progress-child death independently, even with an unlinked slot
-- that still reads R. A live child in disk wait must keep the fence.
local fault = start(function(api)
    capture_yield(api, 0.1)
    while not api.cancelled() do api.yield() end
end)
tick()
local fault_ticket = frame()
child_state = "D"
pump.mirror, pump.failed = true, true
pump.children = {{pid = "1"}, {pid = "2", start = "100"}}
local original_process = replace(store.poll_capture_progress, "read_linux_process", function(pid)
    assert(pid == "2")
    return pid, "100", "alive", child_state
end)
runtime.handlers.cancel_job({job_id = fault})
tick()
assert(frame() == fault_ticket and disk[fault].state == "running")
child_state = "Z"
tick()
assert(disk[fault].state == "cancelled" and barriers == 0)
assert(replace(store.poll_capture_progress, "capture_pending") == nil)
replace(store.poll_capture_progress, "read_linux_process", original_process)
child_state = nil
pump.mirror, pump.failed, pump.children = nil, nil, nil
put(32, "-")

local other = start(function(api)
    capture_yield(api, 0.2)
    capture_yield(api, 0.3)
    api.yield(1, "Waiting for the final analysis blocks")
end)
tick()
local ticket = frame()
assert(ticket ~= first)
put(32, "+" .. first)
tick()
assert(not view(other).progress and not disk[other].progress and read(32, 49) == "C" .. ticket)
put(32, "X" .. ticket)
tick()
assert(view(other).progress == 1 and disk[other].progress == 1)
tick()
assert(view(other).state == "completed")

local script = runtime.handlers.start_lua_job({
    source = [[
        assert(not mcp.capture_progress)
        mcp.analysis_worker_ready = true
        mcp.progress(0.2, "Capturing pre-FX audio")
        mcp.artifact_job.capture_update = true
        mcp.yield()
    ]],
    expected_revision = common.project_revision(project.pointer),
}).job.job_id
tick()
assert(view(script).progress == 0.2 and disk[script].progress == 0.2)
tick()
assert(view(script).state == "completed")

local terminal = start(function(api) capture_yield(api, 0.7) end)
tick()
frame()
tick()
assert(disk[terminal].state == "running" and barriers == 0)
acknowledge()
tick()
assert(disk[terminal].state == "completed")

local sealing = start(function(api)
    api.capture_progress(1, "Waiting for the final analysis blocks")
    api.yield()
    assert(api.flush_capture_progress())
    assert(disk[api.artifact_job.record.job_id].progress == 1)
end)
tick()
assert(select(2, frame()).progress == 1 and not view(sealing).progress)
tick()
assert(disk[sealing].state == "running" and barriers == 0)
acknowledge()
tick()
assert(disk[sealing].state == "completed")

-- A slow first capture must not monopolize the one shared slot. Each
-- contender keeps only the last update, and cancellation is per journal.
local function competing(api)
    for i = 1, 6 do
        if api.cancelled() then return end
        capture_yield(api, i / 10)
    end
end
local left, right = start(competing), start(competing)
tick()
local waiting, original = frame()
tick()
tick()
tick()
assert(original.job_id == left and frame() == waiting and not view(right).progress)
disk[left] = original
put(32, "+")
tick()
tick()
local next_ticket, next_record = frame()
assert(next_record.job_id == right and next_record.progress == 0.3)
runtime.handlers.cancel_job({job_id = left})
assert(frame() == next_ticket and not view(right).progress)
disk[right] = next_record
put(32, "+")
tick()
tick()
assert(disk[left].state == "cancelled" and view(right).progress == 0.3)
runtime.handlers.cancel_job({job_id = right})
tick()
acknowledge()
tick()
assert(disk[right].state == "cancelled")

-- A trusted sync callback retains the ordinary private writer. A capture
-- whose deadline expires while queued still cancels before its next read.
runtime.set_private_sync(function() return true end)
local synced = start(function(api) capture_yield(api, 0.25) end)
tick()
assert(disk[synced].durability == "atomic_synced" and view(synced).progress == 0.25)
assert(read(32, 1) ~= "R")
tick()
runtime.set_private_sync(nil)
local expired = start(function(api)
    capture_yield(api, 0.2)
    local cancelled, reason = api.cancelled()
    assert(cancelled and reason == "expired")
end)
tick()
frame()
state.time = state.time + 61
tick()
assert(disk[expired].state == "running" and read(32, 1) == "R")
tick()
assert(barriers == 0 and view(expired).state == "running")
acknowledge()
tick()
assert(disk[expired].state == "expired" and read(32, 1) ~= "R")
assert(transitions[#transitions - 1] == "cancelling")

-- Exercise real waveform admission, request binding, repeated registration,
-- mcp.main and the worker's capture loop. Fake the external worker, accessor,
-- request filesystem and sink. No REAPER or companion process is launched.
local artifacts = replace(runtime.handlers.start_artifact_export, "artifacts")
local export = artifacts.start_export
local analysis = replace(export, "analysis_tools")()
replace(export, "replay_request", function() end)
replace(export, "request_directory", function() return spool end)
replace(export, "write_private_json", function() return true end)
replace(export, "same_request", function() return true end)
replace(artifacts.begin_sink, "begin_sink", function(_, options)
    return {artifact_id = options.artifact_id, publish_staged = function() end}
end)
analysis.plan = function() return {channels = 8, frame_count = 8, format = {kind = "waveform"}} end
analysis.prepare = function(_, prepared) return prepared end
analysis.export = function(pointer, prepared, _, api)
    api.analysis_worker_ready = true
    return analysis._capture(pointer, api, spool, api.artifact_owner, prepared, "artifact", nil,
        {close = function() return true end})
end
immediate_consumer(analysis)
store.read_control = function() end
local waveform, sealed
store.publish_control = function(_, name)
    if name == "sealed.json" then
        assert(disk[waveform].progress == 1 and view(waveform).progress == 1)
        sealed = true
    end
    return true
end
waveform = runtime.handlers.start_artifact_export({
    request_id = ("a"):rep(32), expected_session_id = runtime.session_id,
    expected_revision = common.project_revision(project.pointer),
    source = {kind = "waveform", channels = 8},
}).job_id
assert(disk[waveform].persistence_phase == "artifact_registered")
for _ = 1, 6 do
    tick()
    if read(32, 1) == "R" then break end
end
assert(read(32, 1) == "R", view(waveform).error)
local active, payload = frame()
assert(payload.job_id == waveform and payload.persistence_phase == "running")
assert(payload.artifact_export_request.source_kind == "waveform")
assert(payload.artifact_producer.artifact_ids[1] == payload.artifact_export_request.artifact_id)
assert(payload.progress == 1/8 and payload.message == capture)
state.time = state.time + 5.5
tick()
tick()
assert(frame() == active and not view(waveform).progress and not disk[waveform].progress)
disk[waveform] = payload
put(32, "+")
for _ = 1, 3 do
    tick()
    if read(32, 1) == "R" then break end
end
local resumed, update = frame()
assert(resumed ~= active and update.progress > payload.progress and view(waveform).progress == 1/8)
for _ = 1, 24 do
    tick()
    if read(32, 1) == "R" then
        local _, pending = frame()
        if pending.progress == 1 then break end
        acknowledge()
    end
end
assert(not sealed and select(2, frame()).progress == 1)
tick()
assert(not sealed and view(waveform).progress < 1 and barriers == 0)
acknowledge()
tick()
assert(sealed and disk[waveform].state == "completed", disk[waveform].error)
assert(disk[waveform].progress == 1 and view(waveform).progress == 1 and barriers == 0)

local last = start(function(api) capture_yield(api, 0.8) end)
tick()
local final_ticket = frame()
assert(not store.stop_capture_progress())
assert(store.poll_capture_progress(final_ticket) == nil and disk[last].state == "running")
runtime.shutdown("bridge_replaced")
assert(barriers == 2 and disk[last].state == "lost" and io.type(slot) == "closed file")
print("PASS capture progress coalescing, acknowledgement, fences and shutdown")
