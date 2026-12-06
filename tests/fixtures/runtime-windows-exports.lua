-- Offline Windows export integration through the bridge's real job dispatch.
-- Fast mode launches the trusted archive companion through the verified
-- supervisor; the fixture itself never claims release provenance.
if package.config:sub(1, 1) ~= "\\" then return end
local root = assert(os.getenv("MCP_REAPER_ROOT"))
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"))
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local state
reaper, state = fake.new()
reaper.time_precise = os.clock
local project = state.add_project("Windows exports", "C:\\fixture.rpp")
local resource = arg[1]
local source_directory = os.getenv("MCP_REAPER_TEST_SOURCE")
    or (resource and (resource .. "/Scripts/mcp-reaper/")) or H.bridge
if source_directory:sub(-1) ~= "/" and source_directory:sub(-1) ~= "\\" then
    source_directory = source_directory .. "\\"
end
local export_mode = os.getenv("MCP_REAPER_TEST_EXPORT_MODE")
local expect_fast = source_directory ~= H.bridge
local render_mode = export_mode == "render" or (not expect_fast and export_mode == nil)
local track_guid, accessor_reads = H.guid(900), 0
if source_directory ~= H.bridge then
    state.add_track(project, track_guid)
    if resource then reaper.GetResourcePath = function() return resource end end
    reaper.CreateTrackAudioAccessor = state.add_accessor
    reaper.DestroyAudioAccessor = function() end
    reaper.GetAudioAccessorStartTime = function() return 0 end
    reaper.GetAudioAccessorEndTime = function() return 10 end
    reaper.AudioAccessorStateChanged = function() return false end
    reaper.new_array = function()
        local buffer = {clear=function() end}
        buffer.table = function() return buffer.samples end
        return buffer
    end
    reaper.GetAudioAccessorSamples = function(_, _, channels, _, frames, buffer)
        accessor_reads = accessor_reads + 1
        buffer.samples = {}
        for i = 1, frames * channels do buffer.samples[i] = 0.5 end
        return 1
    end
end
reaper.file_exists = function(path)
    local file = io.open(path, "rb")
    if not file then return false end
    file:close()
    return true
end
reaper.ExecProcess = function(command, timeout)
    H.check(timeout == -1, "The fixture expected asynchronous dispatch")
    _G.__mcp_test_exec_count = (_G.__mcp_test_exec_count or 0) + 1
    local log = spool .. "\\exec-" .. tostring(_G.__mcp_test_exec_count) .. ".log"
    local ok, _, code = os.execute('start "" /b ' .. command .. ' >> "' .. log .. '" 2>&1')
    H.check(ok == true or code == 0, "could not start the Windows supervisor")
    return ""
end

local common = H.common()
local runtime = assert(loadfile(source_directory .. "mcp_reaper_runtime.lua"))(
    H.json, H.check, common, spool, source_directory)
local function is_wait(value)
    return type(value) == "table" and value.__mcp_bridge_fs_wait_v1 == true
        and type(value.ticket) == "table"
end
local peak_step, peak_tick, peak_handler = 0, 0, 0
local peak_handlers = {}
local step_samples, tick_samples, handler_samples = {}, {}, {}
local step_count, tick_count, handler_count = 0, 0, 0
local measuring = false
local function step_client()
    local started = os.clock()
    local ok, problem = runtime.step_client()
    local elapsed = os.clock() - started
    peak_step = math.max(peak_step, elapsed)
    step_count = step_count + 1
    if elapsed > 0.050 or step_count % 64 == 0 then step_samples[#step_samples + 1] = elapsed end
    if measuring and elapsed > 0.050 then
        print(string.format("SLOW step %.1f ms at %d", 1000 * elapsed, step_count))
    end
    return ok, problem
end
local function tick()
    local started = os.clock()
    local status, problem = runtime.tick()
    local elapsed = os.clock() - started
    peak_tick = math.max(peak_tick, elapsed)
    tick_count = tick_count + 1
    if elapsed > 0.050 or tick_count % 64 == 0 then tick_samples[#tick_samples + 1] = elapsed end
    if measuring and elapsed > 0.050 then
        print(string.format("SLOW tick %.1f ms at %d", 1000 * elapsed, tick_count))
    end
    return status, problem
end
local function settle(ticket, seconds)
    local deadline = os.clock() + (seconds or 60)
    while not ticket.ready do
        step_client()
        H.check(os.clock() <= deadline, "The bridge-fs export wait did not settle.")
    end
end
local function invoke(label, operation, ...)
    local co = coroutine.create(operation)
    local arguments = table.pack(...)
    local results = table.pack(coroutine.resume(co, table.unpack(arguments, 1, arguments.n)))
    while coroutine.status(co) ~= "dead" do
        H.check(results[1], tostring(results[2]))
        H.check(is_wait(results[2]), "The export handler yielded an unknown wait value.")
        local wait_ticket = results[2].ticket
        local wait_op = wait_ticket.op or "?"
        local wait_ref = ""
        if type(wait_ticket.fields) == "table" then
            local ref = wait_ticket.fields.ref
            if not ref and type(wait_ticket.fields.refs) == "table"
                and type(wait_ticket.fields.refs[1]) == "table" then
                ref = wait_ticket.fields.refs[1].ref
            end
            if type(ref) == "table" then
                wait_ref = ref.kind or ref.tree or ""
                if ref.job_id then wait_ref = wait_ref .. ":" .. ref.job_id end
                if ref.artifact_id then wait_ref = wait_ref .. ":" .. ref.artifact_id end
            end
        end
        settle(wait_ticket)
        local started = os.clock()
        results = table.pack(coroutine.resume(co))
        local elapsed = os.clock() - started
        peak_handler = math.max(peak_handler, elapsed)
        peak_handlers[label] = math.max(peak_handlers[label] or 0, elapsed)
        handler_count = handler_count + 1
        if elapsed > 0.050 or handler_count % 64 == 0 then
            handler_samples[#handler_samples + 1] = elapsed
        end
        if elapsed > 0.050 then
            print(string.format("SLOW handler %s after %s/%s %.1f ms", label, wait_op, tostring(wait_ref),
                1000 * elapsed))
        end
    end
    if not results[1] then error(results[2], 0) end
    return table.unpack(results, 2, results.n)
end
local function drive()
    step_client()
    tick()
end

if expect_fast then
    local deadline = os.clock() + 20
    repeat step_client() until runtime.bridge_mode() == "fast" or os.clock() > deadline
    H.check(runtime.bridge_mode() == "fast",
        "The verified archive bridge-fs companion did not attach: "
        .. tostring(runtime.bridge_fs and runtime.bridge_fs.last_error))
end
tick()
local project_id = runtime.project_id(project.pointer)
local target = {instance_id=runtime.instance_id, project_id=project_id}
local function await_job(id)
    local stop = os.clock() + 60
    repeat
        drive()
        local reply = invoke("get_job", function()
            return runtime.dispatch("get_job", {job_id=id}, target)
        end)
        local job = reply.job
        if job.state == "completed" or job.state == "failed" or job.state == "lost" then return job end
    until os.clock() >= stop
    error("Windows export did not terminate")
end
local function export(id, source)
    local reply = invoke("start_artifact_export", function()
        return runtime.dispatch("start_artifact_export", {
            request_id=("%032x"):format(id), expected_session_id=runtime.session_id,
            expected_revision=runtime.project_info(project.pointer).revision,
            source=source, deadline_seconds=55,
        }, target)
    end)
    return await_job(reply.job_id)
end
local function stop_fast_helper()
    if not expect_fast then return end
    local helper = runtime.bridge_fs
    if helper and helper:attached() then
        pcall(function()
            runtime.store.heartbeat(true)
            helper:drain_wait("shutdown", 6)
        end)
    end
    if helper and helper:attached() and helper.ready and helper.ready.helper then
        os.execute('taskkill /PID ' .. tostring(helper.ready.helper.process_id) .. ' /F >NUL 2>NUL')
    end
end
local function stats(samples)
    if #samples == 0 then return 0, 0 end
    local sorted = {}
    for index, value in ipairs(samples) do sorted[index] = value end
    table.sort(sorted)
    return sorted[math.max(1, math.ceil(#sorted * 0.95))], sorted[#sorted]
end
local function report(label)
    local worst_label, worst_handler = "none", 0
    for name, value in pairs(peak_handlers) do
        if value > worst_handler then worst_label, worst_handler = name, value end
    end
    local step_p95, step_max = stats(step_samples)
    local tick_p95, tick_max = stats(tick_samples)
    local handler_p95, handler_max = stats(handler_samples)
    print(string.format("%s passed (fast=%s; step p95/max %.1f/%.1f ms; "
        .. "tick p95/max %.1f/%.1f ms; handler p95/max %.1f/%.1f ms [%s]; samples %d/%d/%d)",
        label, tostring(runtime.bridge_mode()), 1000 * step_p95, 1000 * step_max,
        1000 * tick_p95, 1000 * tick_max, 1000 * handler_p95, 1000 * handler_max,
        worst_label, step_count, tick_count, handler_count))
    if runtime.bridge_mode() == "fast" then
        H.check(step_p95 <= 0.050 and step_max <= 0.050
            and tick_p95 <= 0.050 and tick_max <= 0.050
            and handler_p95 <= 0.050 and handler_max <= 0.050,
            string.format("Export callback exceeded 50 ms: step %.1f/%.1f tick %.1f/%.1f handler %.1f/%.1f",
                1000 * step_p95, 1000 * step_max, 1000 * tick_p95, 1000 * tick_max,
                1000 * handler_p95, 1000 * handler_max))
    end
end

-- Exclude the one-time supervisor launch/manifest bootstrap and the first GC
-- from the steady artifact callback window; it is reported separately above as
-- bootstrap work. Twenty idle turns warm allocation/GC first.
for _ = 1, 20 do step_client(); tick() end
peak_step, peak_tick, peak_handler = 0, 0, 0
step_samples, tick_samples, handler_samples = {}, {}, {}
step_count, tick_count, handler_count = 0, 0, 0
peak_handlers = {}
measuring = true

if render_mode then
    local render_id = H.guid(100)
    local source = spool .. "\\source.wav"
    local digest = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    local file = assert(io.open(source, "wb"))
    assert(file:write("hello"))
    assert(file:close())
    common.render_artifacts = {[render_id] = {
        artifact_id=render_id, project_id=project_id, path=source, bytes=5, sha256=digest, format="WAVE",
        sample_rate=48000, channels=1, frame_count=1, length_seconds=1/48000, expires_unix=os.time()+180,
    }}
    local render_source = {kind="render", render_id=render_id}
    local completed = export(1, render_source)
    H.check(completed.state == "completed", completed.error or "Windows render export did not complete")
    local producer = invoke("read_completed_job", function()
        return runtime.store.read_job(completed.job_id).artifact_producer
    end)
    local artifact = producer.artifact_ids[1]
    file = assert(io.open(runtime.store.artifact_directory(artifact) .. "\\payload", "rb"))
    H.check(file:read("*a") == "hello", "The private snapshot has different bytes")
    file:close()
    file = assert(io.open(source, "rb"))
    H.check(file:read("*a") == "hello", "The original render changed")
    file:close()
    local inventory_state, artifact_entries = invoke("artifact_inventory", function()
        return runtime.store.scoped_inventory(runtime.store.artifact_directory(artifact), 32)
    end)
    H.check(inventory_state == "readable"
        and not reaper.file_exists(runtime.store.artifact_directory(artifact) .. "\\.render-copy.ps1"),
        "a successful copy left helper residue")

    H.check(os.remove(source), "could not remove the certified render source")
    local missing = export(2, render_source)
    H.check(missing.state == "failed" and missing.artifact_error.code == "path_denied",
        missing.error or "a vanished certified render was not typed path_denied")
    local missing_request = invoke("read_missing_job", function()
        return runtime.store.read_job(missing.job_id).artifact_export_request
    end)
    local missing_state = invoke("missing_inventory", function()
        return runtime.store.scoped_inventory(runtime.store.artifact_directory(missing_request.artifact_id), 32)
    end)
    H.check(missing_state == "absent", "path_denied left private staging behind")

    file = assert(io.open(source, "wb"))
    assert(file:write("hello"))
    assert(file:close())
    local retried = export(3, render_source)
    H.check(retried.state == "completed", retried.error or "a retry after path_denied did not succeed")

    file = assert(io.open(source, "wb"))
    assert(file:write("HELLO"))
    assert(file:close())
    local changed = export(4, render_source)
    H.check(changed.state == "failed" and changed.artifact_error.code == "source_changed",
        changed.error or "The render certificate accepted different bytes")
    report("Windows render-copy export contract")
else
    local source = {kind="waveform", source={track_guid=track_guid, origin="project_seconds"},
        frame_count=16, start_seconds=0, sample_rate_hz=48000, channels=1, bins=4}
    for index = 1, 3 do
        local job = export(index, source)
        H.check(job.state == "completed", job.error or "Windows waveform export did not complete")
    end
    local reply = invoke("start_audio_analysis", function()
        return runtime.dispatch("start_audio_analysis", {
            track_guid=track_guid, sample_rate=48000, channels=1, start_seconds=0, end_seconds=16/48000, bins=4,
            deadline_seconds=55, expected_revision=runtime.project_info(project.pointer).revision,
        }, target)
    end)
    local legacy = await_job(reply.job.job_id)
    H.check(legacy.state == "completed" and accessor_reads == 4, legacy.error or "Unexpected accessor reads")
    report("Three sequential Windows waveform exports and public legacy analysis")
end
stop_fast_helper()
