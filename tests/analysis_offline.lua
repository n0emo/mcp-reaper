-- Offline regression tests for the ART-03 analysis worker handshake.
--
-- Run: lua tests/analysis_offline.lua
-- Portable capture checks only: lua tests/analysis_offline.lua --capture-only
--
-- The default cases exercise malformed installation records and protocol
-- messages. The provisioned mode uses a private resource, the installed
-- companion, and the real admission loop with an offline REAPER API boundary.
local ROOT = (arg and arg[0] or ""):match("^(.*)/tests/[^/]+$") or "."
local BRIDGE = ROOT .. "/bridge"
package.path = BRIDGE .. "/?.lua;" .. package.path

local function fail(message) error(message, 0) end
local function check(value, message) if not value then fail(message or "check failed") end end

local function quote(path) return "'" .. path:gsub("'", "'\\''") .. "'" end
local function shell(command)
    local ok, _, code = os.execute(command)
    return ok == true or ok == 0 or code == 0
end
local function exists(path) return shell("test -e " .. quote(path)) end
local function mkdir(path) check(shell("mkdir -p -- " .. quote(path)), "mkdir failed: " .. path) end
local function write(path, value)
    local file, failure = io.open(path, "wb")
    check(file, failure or ("write failed: " .. path))
    check(file:write(value))
    check(file:close())
end
local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local value = file:read("*a")
    file:close()
    return value
end
local function digest(path)
    local output
    if shell("command -v sha256sum >/dev/null 2>&1") then
        output = io.popen("sha256sum -- " .. quote(path) .. " 2>/dev/null", "r")
    else
        output = io.popen("shasum -a 256 " .. quote(path) .. " 2>/dev/null", "r")
    end
    check(output, "digest tool unavailable")
    local line = output:read("*l")
    output:close()
    local value = line and line:match("^(%x+)")
    check(value and #value == 64, "digest failed")
    return value:lower()
end

local json = dofile(BRIDGE .. "/mcp_reaper_json.lua")

local function test_capture()
    local now, writes, probes, turns, reports = 0, 0, 0, 0, 0
    local last_poll, last_report, sealed
    local sleeps = 0
    local host = {
        time_precise = function() return now end,
        file_exists = function(path)
            local sequence = tonumber(path:match("block%-(%d+)%.pcm$"))
            if not sequence then return false end
            probes = probes + 1
            return now < (sequence < 2 and 0.27 or 0.42)
        end,
        GetMasterTrack = function() return "master" end,
        CreateTrackAudioAccessor = function() return "accessor" end,
        DestroyAudioAccessor = function() end,
        AudioAccessorStateChanged = function() return false end,
        GetAudioAccessorStartTime = function() return 0 end,
        GetAudioAccessorEndTime = function() return 1 end,
        GetAudioAccessorSamples = function() return 1 end,
        new_array = function()
            return {clear = function() end, table = function(_, count)
                local values = {}
                for i = 1, count do values[i] = i / 1024 end
                return values
            end}
        end,
    }
    local store = {
        fast_mode = function() return true end,
        read_control = function(_, name)
            check(name == "progress.json" and (not last_poll or now >= last_poll + 0.1),
                "Capture polled worker progress too frequently")
            last_poll = now
        end,
        write_worker_pcm = function(_, sequence)
            check(sequence == writes and (writes < 2 or now >= 0.27), "Exceeded two capture slots")
            writes = writes + 1
            return true
        end,
        publish_control = function(_, name)
            sealed = name == "sealed.json" and now >= 0.42
            return sealed
        end,
    }
    local common = {
        finite = function(x) return x == x and math.abs(x) < math.huge end,
        resolve = function() return "track" end,
        check_revision = function(_, revision) check(revision == "r") end,
        project_revision = function() return "r" end,
    }
    local env = setmetatable({reaper = host}, {__index = _G})
    local analysis = assert(loadfile(BRIDGE .. "/mcp_reaper_analysis_worker.lua", "t", env))(
        json, check, common, {store = store})
    local samples, reference = {}, {}
    local limit = 3.4028234663852886e38
    local special = {0, -0.0, limit, -limit, 1e-300, math.pi}
    for i = 1, 8192 do
        samples[i] = special[i] or (i % 127 - 63) / 37
        reference[i] = string.pack("<d", samples[i])
        if i <= 129 or i == 4095 or i == 4096 or i == 8192 then
            check(analysis._pack_block(samples) == table.concat(reference), "PCM mismatch at length " .. i)
        end
    end
    for _, invalid in ipairs({0/0, math.huge, -math.huge, 3.5e38, -3.5e38}) do
        samples[8193] = invalid
        local ok, problem = pcall(analysis._pack_block, samples)
        check(not ok and tostring(problem):match("nonfinite or float32%-overflow"), "Invalid PCM tail accepted")
    end

    local mcp = {
        main = function(callback) return callback() end,
        finally = function() end,
        cancelled = function() turns = turns + 1 end,
        progress = function()
            check(not last_report or now >= last_report + 0.25, "Capture reported too frequently")
            last_report, reports = now, reports + 1
        end,
        sleep = function(seconds, progress, message)
            if writes == 4 then
                check(seconds == 0.05 and progress == 1 and message == "Waiting for the final analysis blocks",
                    "Final acknowledgement progress changed")
            else
                check(seconds == 0.01 and progress == nil and message == nil,
                    "Queue wait bypassed the progress throttle")
            end
            sleeps = sleeps + 1
            now = now + seconds
        end,
    }
    local block = analysis._block_frames_for("artifact", 1)
    local plan = {frame_count = block * 3 + 1, channels = 1, revision = "r",
        track_guid = "track", start_seconds = 0, sample_rate = 48000}
    analysis._capture("project", mcp, "offline", {}, plan, "artifact", 1)
    check(sealed and writes == 4 and reports == 2 and last_poll >= 0.37, "Incomplete capture or final polling")
    -- One turn starts empty, two have one pending block, all others have two.
    check(turns == writes + sleeps + 1 and probes == 2 * turns - 4,
        "Queue and cancellation probes fell out of step")

    local heartbeat = {last_sequence = 7, changed = 1}
    analysis._worker_progress_heartbeat(heartbeat, nil, {}, 10.99, mcp, "offline", 20)
    check(heartbeat.changed == 1 and heartbeat.last_sequence == 7, "Skipped poll reset the heartbeat")

    -- Hold both slots and cross each timeout just after a poll. With no
    -- registered worker, cancellation reports an unconfirmed exit.
    mcp.artifact_owner = {job_id = "offline"}
    host.file_exists = function(path) return path:match("%.pcm$") ~= nil end
    local function expect_timeout(deadline, before, message)
        now, writes, last_poll, last_report = 0, 0, nil, nil
        mcp.sleep = function()
            check(now <= before, "Missed timeout between progress polls")
            now = now == 0 and before or before + 0.02
        end
        local ok, problem = pcall(analysis._capture, "project", mcp, "offline", {}, plan, "artifact", deadline)
        check(not ok and last_poll == before and tostring(problem):find(message, 1, true), tostring(problem))
    end
    expect_timeout(1, 0.99, "safety deadline elapsed")
    expect_timeout(20, 9.99, "heartbeat stopped")

    -- Simulate the consumer only on queue waits. Both slots must fill before
    -- the first wait, then wrap once, including a one-frame final block.
    local function ring_capture(stale, stall)
        now, writes, last_poll, last_report, sealed = 0, 0, nil, nil, false
        local file = assert(io.tmpfile())
        local slot = 13 + 65536
        assert(file:write(("x"):rep(64), ("\0"):rep(2 * slot)))
        host.file_exists = function(path)
            check(not path:match("block%-"), "Volatile capture probed disk PCM")
            return false
        end
        local consumed = 0
        store.publish_control = function(_, name)
            sealed = name == "sealed.json" and consumed == 4 and io.type(file) == "closed file"
            return sealed
        end
        mcp.sleep = function(seconds)
            check(consumed < 4 and seconds == (consumed == 0 and 0.01 or 0.05))
            if stall == consumed then
                now = 1.01
                return
            end
            for index = 0, 1 do
                local base = 64 + index * slot
                assert(file:seek("set", base))
                local state, sequence, size = string.unpack("<I1I8I4", assert(file:read(13)))
                check(state == 1 and sequence == consumed and size == (sequence == 3 and 8 or block * 8))
                check(file:read(8) == string.pack("<d", 1 / 1024))
                assert(file:seek("set", base))
                assert(file:write("\2"))
                if stale then assert(file:write(string.pack("<I8", sequence + 2))) end
                consumed = consumed + 1
            end
            now = now + seconds
        end
        local ok, problem = pcall(analysis._capture, "project", mcp, "offline", {}, plan, "artifact", 1, file)
        if io.type(file) == "file" then file:close() end
        check(writes == 0, "Volatile capture used the disk writer")
        if stall then
            check(not ok and not sealed and consumed == stall
                and tostring(problem):find("safety deadline elapsed", 1, true), tostring(problem))
        elseif stale then
            check(not ok and not sealed and tostring(problem):find("Stale PCM acknowledgement", 1, true))
        else
            check(ok and sealed, tostring(problem))
        end
    end
    ring_capture(false)
    ring_capture(true)
    ring_capture(false, 0)
    ring_capture(false, 2)
end

local function test_pcm_offer()
    local token = ("a"):rep(64)
    local owner = {instance_id = "instance", session_id = "session", project_id = "project", job_id = "job"}
    local tag = ("c"):rep(32)
    local name = "pcm-" .. tag
    local ready = {protocol = 1, event = "ready", owner = owner}
    local receipt = {owner = owner, kind = "memfd", pid = 123, fd = 7, inode = "987", token = token}
    local job_reads = 0
    local store = {directory = "instance", read_control = function(dir, path)
        job_reads = job_reads + 1
        check(dir == "job" and path == "ready.json")
        return ready
    end}
    local closed, denied, opens, finalizer = false, false, 0
    local file = {
        setvbuf = function(_, mode) return mode == "no" end,
        seek = function(_, where, off) return where == "end" and 131162 or off end,
        read = function(_, size) check(size == 64); return token end,
        close = function() closed = true; return true end,
    }
    local env = setmetatable({
        package = {config = "/"},
        reaper = {time_precise = function() return 0 end, file_exists = function() return true end},
        os = {remove = function() fail("Lua removed a handoff name without identity proof") end},
        io = {
            type = function(f) if f == file and not closed then return "file" end end,
            open = function(path, mode)
                if path == "/proc/123/fdinfo/7" and mode == "rb" then
                    if denied == "info" then return nil end
                    return {read = function() return "flags:\t02\nino:\t987\n" end, close = function() return true end}
                end
                opens = opens + 1
                check((path == "/proc/123/fd/7" or path == "instance/" .. name .. ".disk") and mode == "r+b")
                if not denied then return file end
            end,
        },
    }, {__index = _G})
    local analysis = assert(loadfile(BRIDGE .. "/mcp_reaper_analysis_worker.lua", "t", env))(
        json, check, {}, {store = store})
    local mcp = {cancelled = function() end, finally = function(f) finalizer = f end}
    local stage = {
        seek = function(_, where, off) check(where == "set" and off == 0); return 0 end,
        read = function() return json.encode(receipt) .. "\n" end,
    }
    local function negotiate() return analysis._wait_ready(mcp, "job", owner, 1, tag, stage) end
    check(analysis._wait_ready(mcp, "job", owner, 1) == nil)
    ready.pcm_v1 = {pid = 1, fd = 5, token = token}
    check(not pcall(analysis._wait_ready, mcp, "job", owner, 1) and opens == 0)
    receipt.fd = "7/../8"
    check(not pcall(negotiate) and opens == 0)
    receipt.fd, receipt.inode = 7, "999"
    check(not pcall(negotiate) and opens == 0)
    receipt.inode, denied = "987", "info"
    check(not pcall(negotiate) and opens == 0)
    denied = "open"
    check(not pcall(negotiate) and opens == 1)
    finalizer()
    denied, receipt.token = false, ("b"):rep(64)
    check(not pcall(negotiate) and closed)
    closed, receipt.token = false, token
    local committed = stage.read
    stage.read = function() return json.encode(receipt) end
    local waits = 0
    mcp.sleep = function()
        waits = waits + 1
        check(waits == 1 and opens == 2, "Uncommitted handoff opened a PCM descriptor")
        stage.read = committed
    end
    check(negotiate() == file and not closed)
    check(waits == 1, "The producer did not wait for receipt publication")
    finalizer()
    check(closed, "Cancellation finalizer leaked the PCM handle")
    receipt = {owner = owner, kind = "disk", token = ("b"):rep(64)}
    closed = false
    check(not pcall(negotiate) and closed)
    receipt.token, closed = token, false
    check(negotiate() == file and not closed)
    finalizer()
    check(closed and job_reads == 2, "Linux consulted untrusted job readiness")
end

test_capture()
test_pcm_offer()
if arg[1] == "--capture-only" then
    print("Offline analysis capture checks passed")
    return
end

if arg[1] == "--provisioned" then
    local resource, scratch, clock_file = assert(arg[2]), assert(arg[3]), assert(arg[4])
    local source, spool = resource .. "/Scripts/mcp-reaper/", scratch .. "/spool"
    local fixtures = ROOT .. "/tests/fixtures/provider-contracts/"
    local H = assert(loadfile(fixtures .. "harness.lua"))()
    local fake = assert(loadfile(fixtures .. "fake_reaper.lua"))()
    local wire = assert(loadfile(source .. "mcp_reaper_runtime_wire.lua"))(json, check)
    local state
    reaper, state = fake.new()
    local project = state.add_project("analysis", "/fixture/analysis.rpp")
    local track_guid = H.guid(900)
    state.add_track(project, track_guid)

    local function now()
        return assert(tonumber(read(clock_file)), "The fixture monotonic clock is unavailable.")
    end
    local clock_offset = 0
    reaper.time_precise = function() return now() + clock_offset end
    reaper.GetResourcePath = function() return resource end
    reaper.GetOS = function() return arg[5] end
    reaper.file_exists = function(path)
        local file = io.open(path, "rb")
        if not file then return false end
        file:close()
        return true
    end
    reaper.RecursiveCreateDirectory = function(path) mkdir(path); return 1 end
    reaper.CreateTrackAudioAccessor = state.add_accessor
    reaper.GetAudioAccessorStartTime = function() return 0 end
    reaper.GetAudioAccessorEndTime = function() return 10 end
    local source_changed = false
    reaper.AudioAccessorStateChanged = function() return source_changed end
    reaper.new_array = function()
        local buffer = {clear = function() end}
        buffer.table = function() return buffer.samples end
        return buffer
    end
    local accessor_reads = 0
    reaper.GetAudioAccessorSamples = function(_, rate, channels, start, frames, buffer)
        accessor_reads = accessor_reads + 1
        local first = math.floor(start * rate + 0.5)
        buffer.samples = {}
        for frame = first, first + frames - 1 do
            for channel = 1, channels do
                buffer.samples[#buffer.samples + 1] = (frame % 2 == 0 and -0.5 or 0.25) / channel
            end
        end
        return 1
    end

    local popen, execute = io.popen, os.execute
    local launches, popen_calls, execute_calls, verifier_popen = 0, 0, 0, 0
    io.popen = function(command, ...)
        popen_calls = popen_calls + 1
        if command:find("MCP_REAPER_BUILD_IDENTITY_V1", 1, true) then verifier_popen = verifier_popen + 1 end
        return popen(command, ...)
    end
    os.execute = function(...)
        execute_calls = execute_calls + 1
        return execute(...)
    end
    local launch_hook
    reaper.ExecProcess = function(command, timeout)
        check(timeout == -1, "The REAPER callback attempted a synchronous worker launch.")
        launches = launches + 1
        local replacement = launch_hook and launch_hook(command)
        -- Fixture-only adapter for REAPER's asynchronous host call. All
        -- verifier and companion code runs in the real owned child.
        check(execute((replacement or command) .. " &"), "The fixture could not spawn the worker supervisor.")
        return ""
    end

    local runtime, target
    local function load_runtime()
        runtime = assert(loadfile(source .. "mcp_reaper_runtime.lua"))(
            json, check, H.common(), spool, source)
        target = {instance_id = runtime.instance_id, project_id = runtime.project_id(project.pointer)}
        runtime.tick()
    end
    load_runtime()
    local function legacy(frames, deadline)
        return runtime.dispatch("start_audio_analysis", {
            track_guid = track_guid, sample_rate = 48000, channels = 1,
            start_seconds = 0, end_seconds = frames / 48000, bins = 8, deadline_seconds = deadline,
            expected_revision = runtime.project_info(project.pointer).revision,
        }, target).job.job_id
    end
    local next_request = 0
    local function waveform(deadline)
        next_request = next_request + 1
        return runtime.dispatch("start_artifact_export", {
            request_id = string.format("%032x", next_request + 0x1000),
            expected_session_id = runtime.session_id,
            expected_revision = runtime.project_info(project.pointer).revision,
            source = {kind = "waveform", source = {track_guid = track_guid, origin = "project_seconds"},
                frame_count = 65537, start_seconds = 0, sample_rate_hz = 48000, channels = 1, bins = 12},
            deadline_seconds = deadline or 20,
        }, target).job_id
    end
    local function job(id)
        local result = runtime.dispatch("get_job", {job_id = id}, target)
        return result.job
    end
    local function worker_dir(id) return runtime.store.worker_directory(id) end
    local function cancel(id) runtime.dispatch("cancel_job", {job_id = id}, target) end
    local function read_pcm(path)
        local bytes = assert(read(path), "No actual worker waveform output.")
        local low, high = string.unpack("<ff", bytes)
        check(low == -0.5 and high == 0.25, "The installed worker returned incorrect waveform bytes.")
        return bytes
    end
    local elapsed, heartbeat_window = {}, nil
    local function tick()
        local started = now()
        if heartbeat_window then
            heartbeat_window.gaps[#heartbeat_window.gaps + 1] = started - heartbeat_window.last
            heartbeat_window.last = started
        end
        runtime.tick()
        local deferred = table.remove(state.deferred, 1)
        if deferred then deferred() end
        elapsed[#elapsed + 1] = now() - started
        execute("/bin/sleep 0.005")
    end
    local function until_true(predicate, seconds, message)
        local deadline = now() + seconds
        repeat
            local result = predicate()
            if result then return result end
            tick()
        until now() >= deadline
        fail(message)
    end
    local function terminal(id, state_name, code)
        local result = until_true(function()
            local value = job(id)
            if runtime.store.terminal[value.state] then return value end
        end, 20, "Job did not reach a terminal state: " .. id)
        check(result.state == state_name and (not code or result.artifact_error and result.artifact_error.code == code),
            "Unexpected terminal state: " .. json.encode(result))
        return result
    end
    local function measure_admission(label, callback)
        local started, popens, executes = now(), popen_calls, execute_calls
        local checks, before = verifier_popen, launches
        local id = callback()
        local milliseconds = (now() - started) * 1000
        check(verifier_popen == checks and launches == before, "Admission blocked in worker verification or launch.")
        check(milliseconds <= 250, "Offline admission exceeded the 250 ms budget.")
        print(string.format("%s admission %.1f ms; %d popen, %d execute, 0 synchronous verifier calls",
            label, milliseconds, popen_calls - popens, execute_calls - executes))
        return id
    end
    local function end_heartbeat_window(label)
        local gaps = heartbeat_window.gaps
        heartbeat_window = nil
        table.sort(gaps)
        local p95, max = gaps[math.ceil(#gaps * 0.95)] * 1000, gaps[#gaps] * 1000
        print(string.format("%s offline event-loop heartbeat: %d gaps; p95 %.1f ms; max %.1f ms",
            label, #gaps, p95, max))
        check(p95 <= 250 and max <= 1000, "Offline event-loop heartbeat exceeded its timing bounds.")
    end

    local inline_job = measure_admission("65536-scalar inline", function() return legacy(65536, 20) end)
    terminal(inline_job, "completed")
    check(launches == 0 and accessor_reads > 0, "The inline threshold did not use cooperative capture.")
    heartbeat_window = {last = now(), gaps = {}}
    local legacy_job = measure_admission("65537-scalar legacy", function() return legacy(65537, 20) end)
    until_true(function() return reaper.file_exists(worker_dir(legacy_job) .. "/ready.json") end,
        5, "The provisioned legacy companion did not enter capture: " .. json.encode(job(legacy_job)))
    until_true(function()
        local path = worker_dir(legacy_job) .. "/waveform.part"
        if reaper.file_exists(path) then return read_pcm(path) end
    end, 12, "Large legacy job did not publish real worker output.")
    local worker_result = wire.decode(terminal(legacy_job, "completed").values)[1]
    end_heartbeat_window("65537-scalar legacy")
    check(launches == 1, "Large legacy admission did not launch exactly one supervisor.")

    -- Unknown entries and an outside link must survive the live success path.
    heartbeat_window = {last = now(), gaps = {}}
    local artifact_job = measure_admission("65537-scalar waveform", waveform)
    local directory = worker_dir(artifact_job)
    until_true(function() return reaper.file_exists(directory .. "/ready.json") end, 5,
        "The provisioned artifact companion did not enter capture.")
    local sentinel = scratch .. "/outside-sentinel"
    write(sentinel, "outside sentinel")
    write(directory .. "/unexpected.keep", "quarantined")
    check(shell("ln -s " .. quote(sentinel) .. " " .. quote(directory .. "/worker.log.err")))
    until_true(function()
        if reaper.file_exists(directory .. "/waveform.part") then return read_pcm(directory .. "/waveform.part") end
    end, 12, "Waveform export did not use the installed companion.")
    terminal(artifact_job, "completed")
    end_heartbeat_window("65537-scalar waveform")
    check(read(directory .. "/unexpected.keep") == "quarantined" and read(sentinel) == "outside sentinel"
        and read(directory .. "/request.json") and read(directory .. "/worker.exit"),
        "Mixed or linked cleanup damaged worker or outside evidence.")
    check(os.remove(directory .. "/unexpected.keep") and os.remove(directory .. "/worker.log.err"))
    local remove = os.remove
    local fail_unlink = true
    local unlink_failures = 0
    os.remove = function(path)
        if fail_unlink and path == directory .. "/waveform.part" then
            unlink_failures = unlink_failures + 1
            return nil, "injected owned-file removal failure", 13
        end
        return remove(path)
    end
    until_true(function() return unlink_failures > 0 end, 3, "The worker never retried cleanup.")
    check(read(directory .. "/worker-cleanup.json") and read(directory .. "/waveform.part"),
        "A real unlink failure discarded the cleanup proof.")
    fail_unlink = false
    until_true(function() return not reaper.file_exists(directory .. "/request.json") end, 3,
        "Uncontested worker cleanup did not settle on retry.")
    os.remove = remove

    -- Each actual admission revalidates the bytes, even after a successful
    -- job against the very same installed path.
    for _, path in ipairs({
        resource .. "/.mcp-reaper/install-receipt.json",
        resource .. "/.mcp-reaper/artifact-worker-receipt.json",
        source .. "mcp_reaper_json.lua",
        source .. "bin/mcp-reaper",
    }) do
        local original = assert(read(path))
        local deferred_mutation = function()
            write(path, original .. "\ninvalidated generation\n")
        end
        launch_hook = function() deferred_mutation() end
        local id = waveform()
        terminal(id, "failed", "worker_unavailable")
        check(not reaper.file_exists(worker_dir(id) .. "/ready.json"), "A mutated generation was launched.")
        write(path, original)
        launch_hook = nil
    end
    local changed_id = waveform()
    until_true(function() return reaper.file_exists(worker_dir(changed_id) .. "/ready.json") end, 5,
        "Worker did not become ready for the source-change case.")
    source_changed = true
    terminal(changed_id, "failed", "source_changed")
    source_changed = false
    local cancelled_id = waveform()
    until_true(function() return reaper.file_exists(worker_dir(cancelled_id) .. "/ready.json") end, 5,
        "Worker did not become ready for cancellation.")
    write(worker_dir(cancelled_id) .. "/unexpected.keep", "cancelled but quarantined")
    cancel(cancelled_id)
    terminal(cancelled_id, "cancelled")
    check(read(worker_dir(cancelled_id) .. "/unexpected.keep") == "cancelled but quarantined"
        and read(worker_dir(cancelled_id) .. "/request.json") and read(sentinel) == "outside sentinel",
        "Cancellation damaged a contested worker directory.")
    check(os.remove(worker_dir(cancelled_id) .. "/unexpected.keep"))
    until_true(function()
        return runtime.store.scoped_inventory(worker_dir(cancelled_id), 32) == "absent"
    end, 4, "Cancelled worker did not settle once the unknown entry was removed.")
    local manifest = source .. "artifact-worker.json"
    check(os.rename(manifest, manifest .. ".test-disabled"))
    local prior_launches = launches
    terminal(legacy(65537, 20), "completed")
    terminal(waveform(), "failed", "worker_unavailable")
    check(launches == prior_launches, "A Lua-only resource dispatched a worker.")
    check(os.rename(manifest .. ".test-disabled", manifest))

    -- Simulate two real children that stay alive past the confirmation
    -- window. The production dispatcher, scheduler and cleanup APIs run;
    -- only the host's external-process boundary selects the owned fixture.
    local lock_child = [[
        use Fcntl qw(:DEFAULT :flock);
        use Time::HiRes qw(time sleep);
        my ($lock_path, $observed, $release) = @ARGV;
        sysopen(my $lock, $lock_path, O_CREAT | O_RDWR, 0600) or die $!;
        flock($lock, LOCK_EX | LOCK_NB) or die $!;
        open(my $report, ">", $observed) or die $!;
        print {$report} "$$\n";
        close $report;
        my $bound = time() + 30;
        sleep(0.01) until -e $release || !-e $lock_path || time() >= $bound;
    ]]
    local pending = {}
    local function held_path(id) return scratch .. "/held-" .. id end
    local function release_path(id) return scratch .. "/release-" .. id end
    local function held_launch()
        local id = assert(table.remove(pending, 1))
        local directory = worker_dir(id)
        local command = "/usr/bin/perl -e " .. quote(lock_child) .. " -- "
            .. quote(directory .. "/.worker.lock") .. " " .. quote(held_path(id)) .. " " .. quote(release_path(id))
        return "/bin/sh -c " .. quote("umask 077; " .. command
            .. " && printf '0\\n' >" .. quote(directory .. "/worker.exit.part")
            .. " && /bin/mv " .. quote(directory .. "/worker.exit.part") .. " " .. quote(directory .. "/worker.exit"))
    end
    launch_hook = held_launch
    local first, second = legacy(65537, 30), legacy(65537, 30)
    pending = {first, second}
    until_true(function() return read(held_path(first)) and read(held_path(second)) end, 5,
        "Two real test worker locks were not acquired.")
    cancel(first)
    cancel(second)
    until_true(function()
        return reaper.file_exists(worker_dir(first) .. "/cancel.json")
            and reaper.file_exists(worker_dir(second) .. "/cancel.json")
    end, 5, "The uncertain workers did not receive cancellation.")
    clock_offset = clock_offset + 9
    terminal(first, "lost", "worker_lost")
    terminal(second, "lost", "worker_lost")
    prior_launches = launches
    terminal(waveform(), "failed", "quota")
    terminal(legacy(65537, 0.3), "expired")
    local waiting = legacy(65537, 15)
    until_true(function() return job(waiting).state == "running" end, 3,
        "Legacy request did not wait for a worker slot.")
    cancel(waiting)
    terminal(waiting, "cancelled")
    check(launches == prior_launches, "An uncertain worker released its slot before confirmation.")

    local old_session = runtime.session_id
    runtime.shutdown("bridge_replaced")
    load_runtime()
    check(runtime.session_id ~= old_session and first:sub(1, 32) == target.instance_id,
        "The fixture did not reload the same instance into a new session.")
    terminal(waveform(), "failed", "quota")
    write(worker_dir(first) .. "/worker.exit", "0\n")
    terminal(waveform(), "failed", "quota")
    check(launches == prior_launches and read(worker_dir(first) .. "/request.json"),
        "An exit marker while the real lock was held authorized capacity or cleanup.")

    -- Force a directory cleanup conflict on the child that really stops.
    -- Capacity must settle independently, allowing exactly one more launch.
    write(worker_dir(first) .. "/unexpected.keep", "retain after verified exit")
    write(release_path(first), "release")
    local first_owner = assert(runtime.store.read_private_record(worker_dir(first) .. "/request.json")).owner
    until_true(function() return runtime.store.worker_exit_confirmed(first, first_owner) end, 4,
        "The first owned child never settled its worker lock.")
    local quiet_until = now() + 0.35
    until_true(function() return now() >= quiet_until end, 2, "Cleanup maintenance did not run.")
    local third = legacy(65537, 30)
    pending = {third}
    until_true(function() return read(held_path(third)) end, 5,
        "Settling one child did not restore one slot.")
    terminal(waveform(), "failed", "quota")
    check(launches == prior_launches + 1 and read(worker_dir(first) .. "/unexpected.keep"),
        "One confirmed exit restored the wrong number of slots or lost cleanup evidence.")
    cancel(third)
    write(release_path(second), "release")
    write(release_path(third), "release")
    terminal(third, "cancelled")
    check(os.remove(worker_dir(first) .. "/unexpected.keep"))
    until_true(function()
        return not reaper.file_exists(worker_dir(first) .. "/request.json")
            and not reaper.file_exists(worker_dir(second) .. "/request.json")
            and not reaper.file_exists(worker_dir(third) .. "/request.json")
    end, 5, "Owned worker directories did not settle after the test locks were released.")
    launch_hook = nil

    check(verifier_popen == 0, "An actual analysis turn synchronously ran the install verifier.")
    table.sort(elapsed)
    local p95, max = elapsed[math.ceil(#elapsed * 0.95)] * 1000, elapsed[#elapsed] * 1000
    print(string.format("Provisioned synthetic host: %d event-loop turns; p95 %.1f ms; max %.1f ms",
        #elapsed, p95, max))
    check(p95 <= 250 and max <= 1000, "The provisioned offline event loop exceeded its heartbeat limits.")

    local invalid_module = source .. "mcp_reaper_json.lua"
    local original_module = assert(read(invalid_module))
    write(invalid_module, original_module .. "\n-- changed installed module\n")
    local legacy_reads = accessor_reads
    local fallback = wire.decode(terminal(legacy(65537, 20), "completed").values)[1]
    check(accessor_reads > legacy_reads and fallback.frames == worker_result.frames
        and fallback.signal_stage == worker_result.signal_stage and fallback.bins == worker_result.bins
        and fallback.waveform_f32le[1] == worker_result.waveform_f32le[1]
        and math.abs(fallback.metrics[1].rms - worker_result.metrics[1].rms) < 1e-12,
        "A rejected companion did not preserve the cooperative legacy waveform and result.")
    write(invalid_module, original_module)
    print("provisioned analysis worker tests passed")
    return
end

local temp_pipe = assert(io.popen("cd " .. quote(os.getenv("TMPDIR") or "/tmp/") .. " && pwd -P", "r"))
local temp = assert(temp_pipe:read("*l"))
check(temp_pipe:close())
if temp:sub(-1) ~= "/" then temp = temp .. "/" end
local root = temp .. "mcp-reaper-analysis-offline-" .. tostring(os.time())
    .. "-" .. tostring(math.random(100000, 999999))
local spool = root .. "/spool"
local resource = root .. "/resource/"
local source = resource .. "Scripts/mcp-reaper/"
local install_parent = resource .. "Scripts/"
local archive_source = root .. "/archive/bridge/"
local instance_id = ("1"):rep(32)
local session_id = ("2"):rep(32)
local project_id = ("3"):rep(32)
local job_id = instance_id .. "-" .. ("4"):rep(32)
local take_guid = "{a0000000-0000-0000-0000-000000000000}"
mkdir(spool)
mkdir(source)
mkdir(archive_source)

local clock = 0
local revision = "revision-a"
local revision_ok, accessor_changed, response_count = true, false, 0
local accessor_creates, accessor_destroys, bounds_throws = 0, 0, false

reaper = {
    time_precise = function() return clock end,
    GetAppVersion = function() return "7.0-test" end,
    file_exists = exists,
    RecursiveCreateDirectory = function(path) mkdir(path); return 1 end,
    DestroyAudioAccessor = function() accessor_destroys = accessor_destroys + 1 end,
    AudioAccessorStateChanged = function() return accessor_changed end,
    new_array = function(count) return {clear = function() end, table = function() return {} end} end,
    CountMediaItems = function() return 1 end,
    GetMediaItem = function() return "item" end,
    CountTakes = function() return 1 end,
    GetTake = function() return "take" end,
    TakeIsMIDI = function() return false end,
    GetMediaItemTake_Source = function() return "source" end,
    GetSetMediaItemTakeInfo_String = function() return true, take_guid end,
    CreateTakeAudioAccessor = function() accessor_creates = accessor_creates + 1; return "accessor" end,
    CreateTrackAudioAccessor = function() accessor_creates = accessor_creates + 1; return "accessor" end,
    GetAudioAccessorStartTime = function()
        if bounds_throws then error("bounds failed", 0) end
        return 0
    end,
    GetAudioAccessorEndTime = function() return 2 end,
    GetMasterTrack = function() return "master" end,
    GetResourcePath = function() return resource end,
}

local function read_record(path, limit)
    local value = read(path)
    if not value or #value > (limit or 16 * 1024) then return nil end
    local ok, decoded = pcall(json.decode, value)
    if ok and json.is_object(decoded) then return decoded end
end

local function publish_control(directory, name, value)
    mkdir(directory)
    local data = json.encode(value)
    local temporary = directory .. "/" .. name .. ".test.tmp"
    write(temporary, data)
    return os.rename(temporary, directory .. "/" .. name)
end

local function worker_directory(id)
    return spool .. "/instances/" .. instance_id .. "/artifact-workers-v1/" .. id
end

local store = {
    bridge_version = "0.1.5",
    artifact_worker_protocol = 1,
    root = spool,
    read_record = read_record,
    publish_control = publish_control,
    private_directory = mkdir,
    private_file = function() return true end,
    worker_directory = worker_directory,
    artifact_workers_directory = worker_directory("") and (spool .. "/instances/" .. instance_id
        .. "/artifact-workers-v1"),
    remove_worker_directory = function(id)
        return shell("rm -rf -- " .. quote(worker_directory(id)))
    end,
    is_id = function(value)
        return type(value) == "string" and #value == 32 and not value:find("[^0-9a-f]")
    end,
}

local global_shutdown_hook
local runtime = {
    project_id = function() return project_id end,
    start_native_job = function() error("unexpected native job in offline test") end,
    register_global_shutdown_hook = function(callback) global_shutdown_hook = callback end,
}

local common = {
    integer = function(value, minimum, maximum)
        return type(value) == "number" and value == math.floor(value)
            and value >= minimum and value <= maximum
    end,
    finite = function(value) return type(value) == "number" and value == value
        and value ~= math.huge and value ~= -math.huge end,
    guid = function(value) return value:upper() end,
    resolve = function(_, value) return value end,
    project_revision = function() return revision end,
    check_revision = function(_, expected)
        if not revision_ok or expected ~= revision then error("revision changed", 0) end
        return true
    end,
}

local fallback_handler
local context = {
    store = store,
    runtime = runtime,
    instance_id = instance_id,
    session_id = session_id,
    source_directory = source,
    new_id = function() return ("5"):rep(32) end,
    target_project = function() return {pointer = "project", id = project_id} end,
    workflow_handler = function()
        return fallback_handler
    end,
}

local analysis = assert(loadfile(BRIDGE .. "/mcp_reaper_analysis_worker.lua"))(json, check, common, context)
local owner = {
    instance_id = instance_id, session_id = session_id, project_id = project_id, job_id = job_id,
}

local function source_plan(overrides)
    local source_value = {
        source = {take_guid = take_guid, origin = "take_accessor_seconds"},
        start_seconds = 0, frame_count = 720000, sample_rate_hz = 48000,
        channels = 8, bins = 2048,
    }
    for key, value in pairs(overrides or {}) do source_value[key] = value end
    return source_value
end

-- Manifest and installed path verification ---------------------------------

local target = analysis._host_target()
check(target, "offline host target is unsupported")
local manifest_path = source .. "artifact-worker.json"

local build_source = {
    kind = "git-worktree-sha256-v2",
    sha256 = ("d"):rep(64),
    base_commit = ("a"):rep(40),
    dirty = false,
}

local function binary_header(source_identity, bridge_digest)
    local architecture
    if target == "aarch64-apple-darwin" or target == "x86_64-apple-darwin" then
        local cpu = target == "aarch64-apple-darwin" and 0x0100000c or 0x01000007
        architecture = "\207\250\237\254" .. string.pack("<I4", cpu) .. string.rep("\0", 8)
    elseif target == "aarch64-unknown-linux-gnu" or target == "x86_64-unknown-linux-gnu" then
        local machine = target == "aarch64-unknown-linux-gnu" and 0xb7 or 0x3e
        architecture = "\127ELF" .. string.rep("\0", 14) .. string.pack("<I2", machine)
            .. string.rep("\0", 8)
    else
        error("unsupported offline target " .. tostring(target))
    end
    local identity = {
        schema_version = 1, version = store.bridge_version, target = target,
        source = source_identity or build_source,
    }
    local header = architecture .. "MCP_REAPER_BUILD_IDENTITY_V1\n" .. json.encode(identity) .. "\n"
    if bridge_digest then header = header .. "MCP_REAPER_BRIDGE_MANIFEST_V1\n" .. bridge_digest .. "\n" end
    return header .. string.rep("\0", 8)
end

local function write_binary(path, source_identity, bridge_digest)
    mkdir(path:match("^(.*)/[^/]+$") or source)
    write(path, binary_header(source_identity, bridge_digest))
    check(shell("chmod 700 " .. quote(path)), "chmod failed")
end

local function relative_to_source(path)
    return path:sub(1, #source) == source and path:sub(#source + 1) or path
end

local function parent_path(path)
    local trimmed = path:gsub("[/\\]+$", "")
    local parent = trimmed:match("^(.*)[/\\][^/\\]+$")
    return parent and (parent .. "/") or nil
end

local function relative_to_resource(path)
    local resource = parent_path(parent_path(source))
    local normalized_resource = resource:gsub("\\", "/"):gsub("/+", "/")
    local normalized_path = path:gsub("\\", "/"):gsub("/+", "/")
    return normalized_path:sub(#normalized_resource + 1)
end

local function string_digest(value)
    local output
    if shell("command -v sha256sum >/dev/null 2>&1") then
        output = io.popen("printf '%s' " .. quote(value) .. " | sha256sum", "r")
    else
        output = io.popen("printf '%s' " .. quote(value) .. " | shasum -a 256", "r")
    end
    check(output, "string digest tool unavailable")
    local line = output:read("*l")
    output:close()
    return line:match("^(%x+)")
end

local function resource_identity()
    local resource = parent_path(parent_path(source))
    local pipe = io.popen("cd " .. quote(resource) .. " && pwd -P", "r")
    check(pipe, "canonical resource path unavailable")
    local canonical = pipe:read("*l")
    pipe:close()
    check(canonical, "canonical resource path unavailable")
    return string_digest(canonical)
end

local function owned_fixture()
    local owned_path = "Scripts/mcp-reaper/fixture-owned.lua"
    local owned_file = resource .. owned_path
    mkdir(owned_file:match("^(.*)/[^/]+$"))
    write(owned_file, "return true\n")
    local owned_sha = digest(owned_file)
    local canonical = string.format(
        '{"files":[{"destination":%s,"kind":"bridge_entry","sha256":%s}],'
            .. '"name":"mcp-reaper","schema_version":1,"version":%s}',
        json.quote(owned_path), json.quote(owned_sha), json.quote(store.bridge_version))
    return {path = owned_path, sha256 = owned_sha, kind = "bridge_entry"}, string_digest(canonical)
end

local function write_main_receipt(record, path, restrict)
    local resource = parent_path(parent_path(source))
    local directory = resource .. ".mcp-reaper/"
    mkdir(directory)
    local row, manifest_digest = owned_fixture()
    local receipt = {
        schema_version = 1,
        install_id = record.owner.install_id,
        package_version = store.bridge_version,
        resource_identity = record.owner.resource_identity,
        manifest_sha256 = manifest_digest,
        owned_files = json.array({row}),
        startup = {state = "disabled"},
        source = {
            schema_version = 1, kind = "artifact-worker",
            bridge_version = record.bridge_version, worker_protocol = record.worker_protocol,
            target = record.target, manifest_sha256 = digest(manifest_path),
            executable_sha256 = digest(path), build = record.build,
        },
    }
    for key, value in pairs(restrict or {}) do receipt[key] = value end
    write(directory .. "install-receipt.json", json.encode(receipt))
    return directory .. "install-receipt.json"
end

local function write_receipt(record, path, overrides)
    local resource = parent_path(parent_path(source))
    local directory = resource .. ".mcp-reaper/"
    mkdir(directory)
    local receipt = {
        schema_version = 1,
        kind = "mcp-reaper-artifact-worker-receipt",
        install_id = record.owner.install_id,
        resource_identity = record.owner.resource_identity,
        bridge_version = record.bridge_version,
        worker_protocol = record.worker_protocol,
        target = record.target,
        manifest_path = "Scripts/mcp-reaper/artifact-worker.json",
        manifest_sha256 = digest(manifest_path),
        executable_path = "Scripts/mcp-reaper/bin/mcp-reaper",
        executable_sha256 = digest(path),
        build = record.build,
        owner = record.owner,
    }
    for key, value in pairs(overrides or {}) do receipt[key] = value end
    write(directory .. "artifact-worker-receipt.json", json.encode(receipt))
    return directory .. "artifact-worker-receipt.json"
end

local function write_manifest(overrides, path)
    local _, bridge_digest = owned_fixture()
    local record = {
        schema_version = 1,
        kind = "mcp-reaper-artifact-worker",
        worker_protocol = 1,
        bridge_version = store.bridge_version,
        target = target,
        path = relative_to_source(path),
        bytes = #read(path),
        sha256 = digest(path),
        bridge_manifest_sha256 = bridge_digest,
        build = {
            version = store.bridge_version,
            source_commit = build_source.base_commit,
            target = target,
            source = build_source,
        },
        owner = {kind = "mcp-reaper-install", install_id = "offline",
            resource_identity = resource_identity()},
    }
    for key, value in pairs(overrides or {}) do record[key] = value end
    write(manifest_path, json.encode(record))
    if record.owner and record.owner.kind == "mcp-reaper-install" then
        write_main_receipt(record, path)
        write_receipt(record, path)
    end
end

local bin_worker = source .. "bin/mcp-reaper"
write_binary(bin_worker)
write_manifest(nil, bin_worker)
local status = analysis._worker_status()
check(status.available and status.path == bin_worker,
    "verified installed worker was not enabled: " .. json.encode(status))
check(status.build == store.bridge_version and status.protocol == 1, "verified worker build/protocol")

-- Installed workers bind to the receipt for the current resource directory.
local receipt_path = parent_path(parent_path(source)) .. ".mcp-reaper/artifact-worker-receipt.json"
local valid_manifest = read(manifest_path)
local valid_receipt = read(receipt_path)
local valid_receipt_record = json.decode(valid_receipt)
local function tamper_receipt(key, value)
    local copy = json.decode(valid_receipt)
    copy[key] = value
    write(receipt_path, json.encode(copy))
    local tampered = analysis._worker_status()
    write(receipt_path, valid_receipt)
    return tampered
end
check(not tamper_receipt("install_id", "other").available,
    "worker receipt with a foreign install_id was accepted")
check(not tamper_receipt("resource_identity", ("0"):rep(64)).available,
    "worker receipt with a foreign resource identity was accepted")
check(not tamper_receipt("manifest_sha256", ("0"):rep(64)).available,
    "worker receipt with a wrong manifest digest was accepted")
check(not tamper_receipt("executable_sha256", ("0"):rep(64)).available,
    "worker receipt with a wrong binary digest was accepted")
check(not tamper_receipt("target", "mips-unknown-none").available,
    "worker receipt with a wrong target was accepted")
check(valid_receipt_record.resource_identity == resource_identity(),
    "offline receipt did not bind the current resource identity")
write(bin_worker, binary_header() .. "\0")
check(not analysis._worker_status().available, "mutated installed worker was accepted")
write_binary(bin_worker)
write_manifest(nil, bin_worker)

-- Owner kind is bound to manifest location: package-archive is not valid in
-- the installed source directory.
write_manifest({owner = {kind = "package-archive", name = "mcp-reaper"}}, bin_worker)
check(not analysis._worker_status().available,
    "package-archive owner was accepted in the installed source directory")
write_manifest(nil, bin_worker)

-- The installed worker must bind to the authoritative MAIN install receipt.
local main_receipt_path = parent_path(parent_path(source)) .. ".mcp-reaper/install-receipt.json"
local manifest_record = json.decode(read(manifest_path))
local saved_main_receipt = read(main_receipt_path)
write_main_receipt(manifest_record, bin_worker, {resource_identity = ("0"):rep(64)})
check(not analysis._worker_status().available,
    "worker bound to a main receipt from a different resource")
write(main_receipt_path, saved_main_receipt)

local tampered_main = json.decode(saved_main_receipt)
tampered_main.owned_files[1].sha256 = ("0"):rep(64)
write(main_receipt_path, json.encode(tampered_main))
check(not analysis._worker_status().available,
    "main receipt with a wrong owned-file digest was accepted")
tampered_main = json.decode(saved_main_receipt)
tampered_main.manifest_sha256 = ("0"):rep(64)
write(main_receipt_path, json.encode(tampered_main))
check(not analysis._worker_status().available,
    "main receipt with a wrong manifest digest was accepted")
write(main_receipt_path, saved_main_receipt)

os.remove(main_receipt_path)
check(not analysis._worker_status().available,
    "installed worker was accepted without the main installation receipt")
write(main_receipt_path, saved_main_receipt)

-- A self-consistent worker manifest + worker receipt with a changed install ID
-- still cannot replace the main install identity.
local saved_manifest_record = read(manifest_path)
local saved_worker_receipt = read(receipt_path)
local changed_manifest = json.decode(saved_manifest_record)
local changed_receipt = json.decode(saved_worker_receipt)
changed_manifest.owner.install_id = "worker-only-install"
changed_receipt.install_id = "worker-only-install"
changed_receipt.owner.install_id = "worker-only-install"
write(manifest_path, json.encode(changed_manifest))
write(receipt_path, json.encode(changed_receipt))
check(not analysis._worker_status().available,
    "self-consistent worker-only install ID replacement was accepted")
write(manifest_path, saved_manifest_record)
write(receipt_path, saved_worker_receipt)

-- The main install receipt itself must not be a symlink.
local main_link_target = parent_path(parent_path(source)) .. "main-receipt-outside.json"
write(main_link_target, saved_main_receipt)
os.remove(main_receipt_path)
check(shell("ln -s " .. quote(main_link_target) .. " " .. quote(main_receipt_path)),
    "main receipt symlink failed")
check(not analysis._worker_status().available,
    "symlinked main installation receipt was accepted")
os.remove(main_receipt_path)
write(main_receipt_path, saved_main_receipt)
os.remove(main_link_target)

-- Worker and legacy fallback preserve omitted versus supplied caller deadlines.
local admitted_options
local function capture_admission()
    admitted_options = nil
    runtime.start_native_job = function(_, options)
        admitted_options = options
        return {job = {job_id = job_id}}
    end
end
local function legacy_args(deadline)
    return {
        take_guid = take_guid, sample_rate = 48000, channels = 1,
        start_seconds = 0, end_seconds = 1, bins = 8, deadline_seconds = deadline,
    }
end
capture_admission()
analysis.start_legacy_job(legacy_args(nil), {project_id = project_id})
check(admitted_options and admitted_options.deadline_seconds == nil,
    "omitted legacy deadline was changed at worker admission")
capture_admission()
analysis.start_legacy_job(legacy_args(120), {project_id = project_id})
check(admitted_options and admitted_options.deadline_seconds == 120,
    "supplied legacy deadline changed at worker admission")
local deadline_ok, deadline_problem = pcall(analysis.start_legacy_job, legacy_args(3601),
    {project_id = project_id})
check(not deadline_ok and tostring(deadline_problem):match("at most 3600"),
    "legacy deadline above the published 3600-second maximum was accepted")

-- The spool root is not an installed companion location.
os.remove(manifest_path)
mkdir(spool)
write(spool .. "/artifact-worker.json", json.encode({
    schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
    bridge_version = store.bridge_version, target = target, bytes = #read(bin_worker),
    sha256 = digest(bin_worker), path = "mcp-reaper",
    build = {version = store.bridge_version, source_commit = ("a"):rep(40), target = target},
    owner = {kind = "package-archive", name = "test"},
}))
check(not analysis._worker_status().available, "spool-root manifest incorrectly enabled a worker")
os.remove(spool .. "/artifact-worker.json")

-- Manifest path, protocol, build, target, size and digest are all binding.
write_manifest({ path = "../mcp-reaper" }, bin_worker)
check(not analysis._worker_status().available, "path escaping the module directory was accepted")
write_manifest({ worker_protocol = 2 }, bin_worker)
check(not analysis._worker_status().available, "wrong protocol was accepted")
write_manifest({ build = {version = "0.0.0", source_commit = build_source.base_commit,
    target = target, source = build_source}}, bin_worker)
check(not analysis._worker_status().available, "wrong build was accepted")
local alternate_source = {
    kind = build_source.kind, sha256 = ("e"):rep(64),
    base_commit = ("b"):rep(40), dirty = true,
}
write_manifest({ build = {version = store.bridge_version,
    source_commit = alternate_source.base_commit, target = target, source = alternate_source}},
    bin_worker)
check(not analysis._worker_status().available,
    "manifest source identity different from the binary was accepted")
write_binary(bin_worker, alternate_source)
write_manifest(nil, bin_worker)
check(not analysis._worker_status().available,
    "embedded binary source identity different from the manifest was accepted")

local nullable_source = {
    kind = build_source.kind, sha256 = ("f"):rep(64),
    base_commit = json.null, dirty = true,
}
write_binary(bin_worker, nullable_source)
write_manifest({build = {version = store.bridge_version,
    source_commit = json.null, target = target, source = nullable_source}}, bin_worker)
check(analysis._worker_status().available,
    "nullable no-git base commit source identity was rejected")
local unknown_kind = {
    kind = "git-head-only", sha256 = ("f"):rep(64),
    base_commit = build_source.base_commit, dirty = true,
}
write_binary(bin_worker, unknown_kind)
write_manifest(nil, bin_worker)
check(not analysis._worker_status().available,
    "unknown embedded source identity kind was accepted")
write_binary(bin_worker)
write_manifest(nil, bin_worker)
write_manifest({ bridge_version = "0.0.0" }, bin_worker)
check(not analysis._worker_status().available, "wrong bridge version was accepted")
write_manifest({ target = "mips-unknown-none" }, bin_worker)
check(not analysis._worker_status().available, "wrong target was accepted")
write_manifest({ sha256 = string.rep("0", 64) }, bin_worker)
check(not analysis._worker_status().available, "wrong digest was accepted")
write_manifest({ bytes = #read(bin_worker) + 1 }, bin_worker)
check(not analysis._worker_status().available, "wrong size was accepted")
write_manifest(nil, bin_worker)

-- The documented archive pair lives beside the bridge directory with a
-- package-archive owner and a path relative to that adjacent manifest.
os.remove(manifest_path)
local saved_source, saved_manifest = source, manifest_path
source, manifest_path = archive_source, archive_source .. "artifact-worker.json"
context.source_directory = source
local archive_directory = parent_path(source)
local archive_worker = archive_directory .. "mcp-reaper"
local archive_entry = archive_source .. "mcp_reaper_bridge.lua"
write(archive_entry, "return true\n")
local archive_digest = string_digest(string.format(
    '{"files":[{"destination":"Scripts/mcp-reaper/mcp_reaper_bridge.lua","kind":"bridge_entry","sha256":%s}],'
        .. '"name":"mcp-reaper","schema_version":1,"version":%s}',
    json.quote(digest(archive_entry)), json.quote(store.bridge_version)))
write_binary(archive_worker, nil, archive_digest)
local archive_manifest = archive_directory .. "artifact-worker.json"
write(archive_manifest, json.encode({
    schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
    bridge_version = store.bridge_version, target = target, path = "mcp-reaper",
    bytes = #read(archive_worker), sha256 = digest(archive_worker),
    build = {version = store.bridge_version, source_commit = build_source.base_commit,
        target = target, source = build_source},
    owner = {kind = "package-archive", name = "mcp-reaper"},
}))
local archive_status = analysis._worker_status()
check(archive_status.available and archive_status.path == archive_worker,
    "legitimate archive companion pair was not enabled")
write(archive_entry, "return false\n")
check(not analysis._worker_status().available, "an altered archive module verified against the old binary")
os.remove(archive_manifest)
source, manifest_path = saved_source, saved_manifest
context.source_directory = source

-- An installed resource does not fall back to an adjacent archive manifest
-- when the installer removes the local activation path.
write_manifest(nil, bin_worker)
local relocated_manifest = install_parent .. "artifact-worker.json"
local copied_entry = source .. "mcp_reaper_bridge.lua"
write(copied_entry, "return true\n")
local relocated_digest = string_digest(string.format(
    '{"files":[{"destination":"Scripts/mcp-reaper/fixture-owned.lua","kind":"bridge_module","sha256":%s},'
        .. '{"destination":"Scripts/mcp-reaper/mcp_reaper_bridge.lua","kind":"bridge_entry","sha256":%s}],'
        .. '"name":"mcp-reaper","schema_version":1,"version":%s}',
    json.quote(digest(source .. "fixture-owned.lua")), json.quote(digest(copied_entry)), json.quote(store.bridge_version)))
local relocated_binary = install_parent .. "mcp-reaper-worker"
write_binary(relocated_binary, nil, relocated_digest)
local relocated = {
    schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
    bridge_version = store.bridge_version, target = target, path = "mcp-reaper-worker",
    bytes = #read(relocated_binary), sha256 = digest(relocated_binary),
    build = {version = store.bridge_version, source_commit = build_source.base_commit,
        target = target, source = build_source},
    owner = {kind = "package-archive", name = "mcp-reaper"},
}
write(relocated_manifest, json.encode(relocated))
os.remove(manifest_path)
check(not analysis._worker_status().available,
    "an adjacent archive manifest bypassed an absent installed manifest")
os.remove(relocated_manifest)
os.remove(copied_entry)

-- A manifest symlink is not a verified installation.
write_manifest(nil, bin_worker)
local symlink = source .. "artifact-worker-link.json"
os.remove(symlink)
check(shell("ln -s " .. quote(manifest_path) .. " " .. quote(symlink)), "symlink failed")
os.remove(manifest_path)
check(shell("ln -s " .. quote(symlink) .. " " .. quote(manifest_path)), "manifest symlink failed")
check(not analysis._worker_status().available, "symlinked manifest was accepted")
os.remove(manifest_path)
os.remove(symlink)

-- A ReaperPkg installation verifies directly against the binary's embedded
-- bridge manifest without needing .mcp-reaper receipts.
check(shell("rm -rf -- " .. quote(resource .. ".mcp-reaper")), "remove .mcp-reaper failed")
local pkg_entry = source .. "mcp_reaper_bridge.lua"
write(pkg_entry, "return true\n")
local pkg_digest = string_digest(string.format(
    '{"files":[{"destination":"Scripts/mcp-reaper/fixture-owned.lua","kind":"bridge_module","sha256":%s},'
        .. '{"destination":"Scripts/mcp-reaper/mcp_reaper_bridge.lua","kind":"bridge_entry","sha256":%s}],'
        .. '"name":"mcp-reaper","schema_version":1,"version":%s}',
    json.quote(digest(source .. "fixture-owned.lua")), json.quote(digest(pkg_entry)), json.quote(store.bridge_version)))
write_binary(bin_worker, nil, pkg_digest)
local function write_pkg_manifest(owner_override)
    write(manifest_path, json.encode({
        schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
        bridge_version = store.bridge_version, target = target, path = "bin/mcp-reaper",
        bytes = #read(bin_worker), sha256 = digest(bin_worker),
        bridge_manifest_sha256 = pkg_digest,
        build = {version = store.bridge_version, source_commit = build_source.base_commit,
            target = target, source = build_source},
        owner = owner_override or {kind = "reaper-package", name = "mcp-reaper"},
    }))
end
write_pkg_manifest()
local pkg_status = analysis._worker_status()
check(pkg_status.available and pkg_status.path == bin_worker,
    "verified reaper-package worker was not enabled: " .. json.encode(pkg_status))

-- Negatives for reaper-package: tampered module, missing +x, wrong/extra owner, non-installed layout.
write(source .. "fixture-owned.lua", "return false\n")
check(not analysis._worker_status().available, "tampered reaper-package module was accepted")
write(source .. "fixture-owned.lua", "return true\n")

check(shell("chmod 0644 " .. quote(bin_worker)), "chmod 0644 failed")
check(not analysis._worker_status().available, "non-executable reaper-package binary was accepted")
check(shell("chmod 0755 " .. quote(bin_worker)), "chmod 0755 failed")

write_pkg_manifest({kind = "reaper-package", name = "other"})
check(not analysis._worker_status().available, "wrong reaper-package owner name was accepted")
write_pkg_manifest({kind = "reaper-package", name = "mcp-reaper", extra = "unexpected"})
check(not analysis._worker_status().available, "reaper-package owner with extra field was accepted")

os.remove(manifest_path)
os.remove(pkg_entry)
source, manifest_path = archive_source, archive_source .. "artifact-worker.json"
context.source_directory = source
write(archive_entry, "return true\n")
write_binary(archive_worker, nil, archive_digest)
write(archive_manifest, json.encode({
    schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
    bridge_version = store.bridge_version, target = target, path = "mcp-reaper",
    bytes = #read(archive_worker), sha256 = digest(archive_worker),
    build = {version = store.bridge_version, source_commit = build_source.base_commit,
        target = target, source = build_source},
    owner = {kind = "reaper-package", name = "mcp-reaper"},
}))
check(not analysis._worker_status().available, "reaper-package owner in non-installed directory was accepted")
os.remove(archive_manifest)
source, manifest_path = saved_source, saved_manifest
context.source_directory = source

-- No verified worker must preserve the legacy large analysis path.
fallback_handler = function(project, args)
    response_count = response_count + 1
    return {legacy = true, project = project, args = args}
end
local fallback = analysis.start_legacy_job({
    take_guid = take_guid, sample_rate = 48000, channels = 1,
    start_seconds = 0, end_seconds = 1, bins = 8, expected_revision = "stale",
}, {project_id = project_id})
check(fallback.legacy and fallback.project == "project" and response_count == 1,
    "legacy fallback did not run the cooperative handler")
check(fallback.args.expected_revision == revision,
    "legacy fallback did not refresh its internal revision")
check(fallback.args.take_guid == take_guid and fallback.args.deadline_seconds == nil,
    "legacy fallback changed caller/default arguments")
local fallback_supplied = analysis.start_legacy_job(legacy_args(120), {project_id = project_id})
check(fallback_supplied.legacy and fallback_supplied.args.deadline_seconds == 120,
    "legacy fallback changed a supplied deadline")

local ok, problem
-- Confirmation must leave room for the supervisor's TERM/KILL grace.
check(analysis._worker_graces.cancel > 4, "cancel confirmation grace races the launcher")
check(analysis._worker_graces.completion > 4, "completion grace races publication")

-- Bridge shutdown publishes a cancel marker through the non-yielding runtime
-- shutdown hook before lost finalization.
local shutdown_hook
local shutdown_mcp = {register_shutdown_hook = function(callback) shutdown_hook = callback end}
local shutdown_directory = worker_directory(job_id)
mkdir(shutdown_directory)
local shutdown_completed = false
check(analysis._register_worker_shutdown(
    shutdown_mcp, shutdown_directory, owner, function() return shutdown_completed end) == "shutdown_hook",
    "runtime shutdown hook was not registered")
shutdown_hook()
check(exists(shutdown_directory .. "/cancel.json"), "shutdown hook did not publish cancellation")
shutdown_completed = true
os.remove(shutdown_directory .. "/cancel.json")
shutdown_hook()
check(not exists(shutdown_directory .. "/cancel.json"), "completed worker published shutdown cancellation")

check(type(global_shutdown_hook) == "function", "runtime global shutdown hook was not registered")
shell("rm -rf -- " .. quote(shutdown_directory))

-- Protocol validation -------------------------------------------------------

local function valid_metric()
    return {peak = 0.5, rms = 0.25, dc_offset = 0.0, clipped_samples = 0}
end
local finished = {
    protocol = 1, event = "finished", owner = owner, byte_count = 16,
    sha256 = string.rep("a", 64), metrics = json.array({valid_metric(), valid_metric()}),
}
check(analysis._validate_finished_message(finished, owner, 16, 2),
    "valid finished message was rejected")
ok = pcall(function()
    analysis._validate_finished_message({protocol = 1, event = "finished", owner = owner,
        byte_count = 16, sha256 = string.rep("a", 64), metrics = json.array({valid_metric()})},
        owner, 16, 2)
end)
check(not ok, "metric count different from channels was accepted")
local extra = {}
for key, value in pairs(finished) do extra[key] = value end
extra.command = "arbitrary"
ok = pcall(analysis._validate_finished_message, extra, owner, 16, 2)
check(not ok, "unknown finished field was accepted")
local foreign = {}
for key, value in pairs(owner) do foreign[key] = value end
foreign.session_id = ("9"):rep(32)
ok = pcall(analysis._validate_finished_message,
    {protocol = 1, event = "finished", owner = foreign, byte_count = 16,
        sha256 = string.rep("a", 64), metrics = json.array({valid_metric(), valid_metric()})},
        owner, 16, 2)
check(not ok, "foreign finished owner was accepted")

local failure = {protocol = 1, event = "error", owner = owner,
    code = "source_changed", message = "The source changed."}
local code, message = analysis._validate_error_message(failure, owner)
check(code == "source_changed" and message == "The source changed.",
    "valid error message was rejected")
ok = pcall(analysis._validate_error_message,
    {protocol = 1, event = "error", owner = owner, code = "not_a_code", message = "x"}, owner)
check(not ok, "unknown error code was accepted")
ok = pcall(analysis._validate_error_message,
    {protocol = 1, event = "error", owner = owner, code = "io", message = "x", command = "y"}, owner)
check(not ok, "unknown error field was accepted")

local progress = {
    protocol = 1, event = "progress", owner = owner, frame_count = 0, sequence = 2,
}
check(analysis._validate_progress_message(progress, owner, 1) == 2,
    "valid progress heartbeat was rejected")
ok = pcall(analysis._validate_progress_message, progress, owner, 3)
check(not ok, "backwards progress sequence was accepted")
ok = pcall(analysis._validate_progress_message,
    {protocol = 1, event = "progress", owner = foreign, frame_count = 0, sequence = 2}, owner, 1)
check(not ok, "foreign progress owner was accepted")
ok = pcall(analysis._validate_progress_message,
    {protocol = 1, event = "finished", owner = owner, frame_count = 0, sequence = 2}, owner, 1)
check(not ok, "wrong progress event was accepted")

local maintenance = {}
for _, name in ipairs(analysis.worker_maintenance_files) do maintenance[name] = true end
for _, name in ipairs({
    "worker.sh", "worker.ps1", "worker.pid", "worker.pid.part", "worker.exit",
    "worker.exit.part", "worker.log", "worker.log.err", "request.json", "sealed.json",
    ".waveform.part.tmp",
}) do
    check(maintenance[name], "worker maintenance allowlist is missing " .. name)
end
check(("block-12.pcm"):match(analysis.worker_maintenance_patterns.block_pcm)
    and ("block-12.part"):match(analysis.worker_maintenance_patterns.block_part),
    "worker block maintenance pattern is incomplete")
check(("ready.json." .. ("a"):rep(32) .. ".tmp"):match(
    analysis.worker_maintenance_patterns.control_temp),
    "worker control temporary pattern is incomplete")

local lost_code, lost_message = analysis._classify_worker_failure(true, false, "source_changed")
check(lost_code == "worker_lost" and lost_message:match("cleanup is pending"),
    "started unconfirmed worker failure was not classified lost/uncertain")
check(analysis._classify_worker_failure(true, true, "source_changed") == nil,
    "confirmed worker failure lost its original diagnosis")
check(analysis._classify_worker_failure(false, false, "io") == nil,
    "pre-launch failure was incorrectly classified as a started worker loss")

-- Source change and deadline modelling -------------------------------------

revision_ok = false
ok, problem = pcall(analysis._checked_revision, "project", revision)
check(not ok and tostring(problem):match("^ARTIFACT%[source_changed%]"),
    "revision failure did not retain source_changed")
revision_ok = true
accessor_changed = true
ok, problem = pcall(analysis._checked_accessor, "accessor")
check(not ok and tostring(problem):match("^ARTIFACT%[source_changed%]"),
    "accessor state failure did not retain source_changed")
accessor_changed = false

-- The threshold probe destroys its accessor exactly once even when bounds()
-- raises, so a large legacy decision cannot leak a host accessor.
accessor_creates, accessor_destroys, bounds_throws = 0, 0, false
local probe_args = {
    take_guid = take_guid, sample_rate = 48000, channels = 1,
    start_seconds = 0, end_seconds = 2,
}
check(analysis.should_use_worker(probe_args, {project_id = project_id}),
    "threshold probe did not identify a large capture")
check(accessor_creates == 1 and accessor_destroys == 1,
    "threshold probe did not destroy its accessor exactly once")
accessor_creates, accessor_destroys, bounds_throws = 0, 0, true
check(not analysis.should_use_worker(probe_args, {project_id = project_id}),
    "threshold probe succeeded when bounds raised")
check(accessor_creates == 1 and accessor_destroys == 1,
    "threshold probe leaked or double-destroyed an accessor when bounds raised")
bounds_throws = false

local allowed = analysis.plan(source_plan())
check(allowed.reserved_bytes == allowed.capture_bytes + allowed.waveform_bytes,
    "capture and waveform reservation were not combined")
check(allowed.estimated_capture_seconds < 600, "allowed plan lost its capture estimate")

-- One block per deferred turn at 0.05s: 9,600 turns fit the 480s feasibility
-- budget for 1,024-frame mono blocks. The next frame crosses the boundary.
local boundary = 9600 * 1024
local boundary_plan = analysis.plan(source_plan({
    frame_count = boundary, channels = 1, bins = 1,
}))
check(boundary_plan.estimated_capture_seconds == 480,
    "capture boundary estimate did not use one block per turn")
check(math.abs(analysis._capture_estimate_seconds(boundary + 1, 1, "artifact") - 480.05) < 1e-9,
    "capture estimate incorrectly divided turns by the two-slot queue")
ok, problem = pcall(analysis.plan, source_plan({
    frame_count = boundary + 1, channels = 1, bins = 1,
}))
check(not ok and tostring(problem):match("600%-second job deadline"),
    "capture above the one-block-per-turn boundary was accepted")

ok, problem = pcall(analysis.plan, source_plan({
    frame_count = 33554431, channels = 1, bins = 1,
}))
check(not ok and tostring(problem):match("600%-second job deadline"),
    "unachievable maximum capture was not refused with a deadline diagnosis")

ok, problem = pcall(analysis.plan, source_plan({
    frame_count = 33554431, channels = 1, bins = 2,
}))
check(not ok and tostring(problem):match("combined 268435456%-byte reservation"),
    "capture plus waveform reservation overflow was not rejected")

check(analysis._block_frames_for("legacy_inline", 1) == 4096,
    "legacy mono block size changed")
check(analysis._block_frames_for("artifact", 8) == 512,
    "artifact eight-channel block size changed")

xpcall(function() shell("rm -rf -- " .. quote(root)) end, function() end)
print("analysis offline tests passed")
