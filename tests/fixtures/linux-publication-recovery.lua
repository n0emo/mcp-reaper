-- Linux regression fixture for Issue #7:
-- Distinguish transient manifest publication pauses from publisher exits,
-- record failing check + ack age, avoid duplicate console spam, keep request
-- polling paused while failed, and emit a visible recovery notice on resume.

local root = assert(os.getenv("MCP_REAPER_ROOT"), "MCP_REAPER_ROOT is required")
local spool = arg[1] or assert(os.getenv("MCP_REAPER_TEST_SPOOL"), "MCP_REAPER_TEST_SPOOL is required")
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local json = H.json

if package.config:sub(1, 1) ~= "\\" and not io.open("/proc/self/stat", "rb") then
    print("SKIP linux publication recovery fixture (Linux /proc required)")
    return
end

local function quote(value)
    return "'" .. tostring(value):gsub("'", "'\\''") .. "'"
end

local function mkdir_private(path)
    local ok = os.execute("umask 077 && mkdir -p -- " .. quote(path))
    H.check(ok == true or ok == 0, "failed to create private directory: " .. path)
end

local function get_upvalue(fn, target)
    for index = 1, 100 do
        local name, value = debug.getupvalue(fn, index)
        if not name then break end
        if name == target then return value, index end
    end
end

local function get_linux_pump(store)
    local pump_heartbeat = get_upvalue(store.heartbeat, "pump_heartbeat")
    if not pump_heartbeat then return nil end
    return get_upvalue(pump_heartbeat, "linux_pump")
end

local function wait_for(predicate, timeout_seconds, label)
    local attempts = math.ceil((timeout_seconds or 3.0) / 0.03)
    for _ = 1, attempts do
        local value = predicate()
        if value then return value end
        os.execute("sleep 0.03")
    end
    error("timed out waiting for " .. tostring(label or "condition"), 2)
end

local function list_dir_entries(path)
    local pipe = io.popen("/usr/bin/perl -e " .. quote([[
        opendir(my $d, $ARGV[0]) or exit 0;
        while (defined(my $e = readdir($d))) {
            next if $e eq '.' || $e eq '..';
            print "$e\n";
        }
    ]]) .. " -- " .. quote(path), "r")
    if not pipe then return {} end
    local items = {}
    for line in pipe:lines() do
        items[#items + 1] = line
    end
    pipe:close()
    table.sort(items)
    return items
end

local function file_exists(path)
    local f = io.open(path, "rb")
    if not f then return false end
    f:close()
    return true
end

local function read_text(path)
    local f = assert(io.open(path, "rb"))
    local text = f:read("*a")
    f:close()
    return text
end

local function write_text(path, text)
    local f = assert(io.open(path, "wb"))
    assert(f:write(text))
    assert(f:close())
end

local function kill_supervisor_and_wait(store)
    local pump = assert(get_linux_pump(store), "missing linux_pump")
    local supervisor = assert(pump.children and pump.children[1], "missing mirror supervisor")
    local pid = assert(tonumber(supervisor.pid), "missing mirror supervisor pid")
    local ok = os.execute("kill -9 " .. tostring(pid) .. " 2>/dev/null")
    H.check(ok == true or ok == 0, "failed to kill mirror supervisor pid " .. tostring(pid))
    wait_for(function()
        local f = io.open("/proc/" .. tostring(pid) .. "/stat", "rb")
        if not f then return true end
        local line = f:read("*l") or ""
        f:close()
        local proc_state = line:match("^%d+ %(.+%) (%S+)")
        return proc_state == "Z" or proc_state == "X"
    end, 3.0, "mirror supervisor exit")
    return pid
end

local real_os_time = os.time
local real_os_getenv = os.getenv
local real_loadfile = loadfile
local active_locks = {}
local active_runtimes = {}
local active_exits = {}

local function cleanup_all()
    os.time = real_os_time
    os.getenv = real_os_getenv
    loadfile = real_loadfile
    for _, pipe in ipairs(active_locks) do
        pcall(function() pipe:close() end)
    end
    active_locks = {}
    for _, exit_fn in ipairs(active_exits) do
        pcall(exit_fn)
    end
    active_exits = {}
    for _, runtime in ipairs(active_runtimes) do
        pcall(function() runtime.shutdown("shutdown") end)
        pcall(function() runtime.store.close_request_queue() end)
    end
    active_runtimes = {}
end

local lock_counter = 0
local function hold_lock_until_released(dir_path, scratch_dir)
    lock_counter = lock_counter + 1
    local sentinel = scratch_dir .. "/release-" .. tostring(lock_counter)
    os.remove(sentinel)
    local holder = assert(io.popen("/usr/bin/perl -MFcntl=:flock -e " .. quote([[
        my ($dir, $sentinel) = @ARGV;
        open(my $d, "<", $dir) or die "open $dir: $!";
        flock($d, LOCK_EX) or die "flock: $!";
        $| = 1;
        print "held\n";
        my $limit = 0;
        while (!-e $sentinel && $limit++ < 400) {
            select undef, undef, undef, 0.025;
        }
    ]]) .. " -- " .. quote(dir_path) .. " " .. quote(sentinel), "r"))
    H.check(holder:read("*l") == "held", "failed to hold directory lock")
    active_locks[#active_locks + 1] = holder
    return {
        release = function()
            write_text(sentinel, "go")
            holder:close()
            for i, entry in ipairs(active_locks) do
                if entry == holder then
                    table.remove(active_locks, i)
                    break
                end
            end
        end,
    }
end

local function setup_reaper(name)
    local reaper, state = fake.new()
    _G.reaper = reaper
    rawset(_G, "__mcp_reaper_native_guards_v1", nil)
    reaper.Undo_OnStateChangeEx2 = function() end
    reaper.Undo_BeginBlock2 = function() end
    reaper.Undo_EndBlock2 = function() end
    reaper.PreventUIRefresh = function() end
    reaper.TrackList_AdjustWindows = function() end
    reaper.UpdateArrange = function() end
    reaper.Undo_CanUndo2 = function() return "" end
    reaper.Undo_DoUndo2 = function() return 0 end
    local project = state.add_project("recovery-" .. name, "/fixture/" .. name .. ".rpp")
    state.active_project = project
    project.active = true
    return reaper, state, project
end

local function run_all()
    mkdir_private(spool)

    -- Scenario 1: End-to-end mcp_reaper_bridge.lua + runtime + store:
    -- transient ack_stale pause -> no duplicate spam -> request polling paused ->
    -- automatic recovery -> recovery notice -> request polling resumes.
    H.case("delayed_ack_pauses_polling_and_emits_recovery_notice", function()
        local bridge_dir = spool .. "/s1-bridge"
        local scratch = spool .. "/s1-scratch"
        mkdir_private(bridge_dir)
        mkdir_private(scratch)

        local reaper, state = setup_reaper("s1")
        local dir_caches = {}
        reaper.EnumerateFiles = function(path, index)
            if index < 0 then
                dir_caches[path] = list_dir_entries(path)
                return nil
            end
            local entries = dir_caches[path]
            return entries and entries[index + 1] or nil
        end

        os.getenv = function(key)
            if key == "MCP_REAPER_BRIDGE_DIR" then return bridge_dir end
            return real_os_getenv(key)
        end

        local captured_runtime
        loadfile = function(path)
            local chunk, err = real_loadfile(path)
            if not chunk then return nil, err end
            if path:match("mcp_reaper_runtime%.lua$") then
                return function(...)
                    captured_runtime = chunk(...)
                    return captured_runtime
                end
            end
            return chunk
        end

        dofile(H.bridge .. "mcp_reaper_bridge.lua")
        os.getenv = real_os_getenv
        loadfile = real_loadfile
        H.check(captured_runtime ~= nil, "bridge did not load runtime")
        active_exits[#active_exits + 1] = function()
            for _, fn in ipairs(state.exits) do fn() end
        end

        local store = captured_runtime.store
        if not store.request_queue_current() then
            print("SKIP scenario 1 (Linux tmpfs /dev/shm queue unavailable)")
            return
        end

        local pump = assert(get_linux_pump(store), "expected linux_pump")
        H.check(pump.mirror == true, "expected active Linux mirror publisher")

        local function run_turn(dt)
            state.time = state.time + (dt or 0.05)
            local callbacks = state.deferred
            state.deferred = {}
            for _, cb in ipairs(callbacks) do cb() end
        end

        -- First poll bootstraps the mirror; the second heartbeat tick sends the first sample.
        run_turn(2.0)
        wait_for(function()
            local seq, stamp = store.last_mirrored_heartbeat()
            return seq ~= nil and stamp ~= nil
        end, 3.0, "initial mirrored heartbeat ack")

        H.check(captured_runtime.publication_failed == nil, "unexpected initial publication_failed")
        H.check(#state.logs == 0, "unexpected initial console logs: " .. tostring(state.logs[1]))

        -- Baseline request succeeds when healthy.
        local req_base = store.directory .. "/v3-" .. captured_runtime.session_id .. "-1-1-10"
        write_text(req_base .. ".req", "get_project_name\n")
        run_turn(0.05)
        H.check(file_exists(req_base .. ".res"), "healthy bridge did not answer request")
        H.check(read_text(req_base .. ".res"):match("^ok\n"), "healthy bridge reply was not ok")

        -- Hold exclusive directory lock and simulate a >10s stalled ack.
        local base_time = real_os_time()
        local lock = hold_lock_until_released(store.directory, scratch)
        os.time = function() return base_time + 11 end
        run_turn(2.0)

        H.check(captured_runtime.publication_failed == true, "publication_failed not set on stale ack")
        local failure = assert(captured_runtime.publication_failure, "missing publication_failure metadata")
        H.check(failure.check == "publisher_availability", "unexpected check: " .. tostring(failure.check))
        H.check(failure.reason == "ack_stale", "unexpected reason: " .. tostring(failure.reason))
        H.check(failure.publisher_exited == false, "stale ack misclassified as publisher exit")
        H.check(#state.logs == 1, "expected 1 console message, got " .. tostring(#state.logs))
        H.check(state.logs[1]:find("check=publisher_availability", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("reason=ack_stale", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("last ack age=", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("paused", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("publisher exited", 1, true) == nil, state.logs[1])

        -- Repeated heartbeat ticks while still stalled must not spam duplicate warnings.
        os.time = function() return base_time + 12 end
        run_turn(2.0)
        H.check(#state.logs == 1, "duplicate warning emitted while paused")

        -- While paused, a new request must not be claimed.
        local paused_req = store.directory .. "/v3-" .. captured_runtime.session_id .. "-1-1-11"
        write_text(paused_req .. ".req", "get_project_name\n")
        run_turn(0.05)
        H.check(file_exists(paused_req .. ".req"), "request was claimed while publication was paused")
        H.check(not file_exists(paused_req .. ".run") and not file_exists(paused_req .. ".res"),
            "paused request should remain unclaimed")

        -- Release lock and restore wall clock; next heartbeat recovers and logs notice.
        os.time = real_os_time
        lock.release()
        run_turn(2.0)

        H.check(captured_runtime.publication_failed == nil, "publication_failed did not clear after recovery")
        H.check(captured_runtime.publication_failure == nil, "publication_failure not cleared on recovery")
        local recovery = assert(captured_runtime.last_publication_recovery, "missing recovery metadata")
        H.check(recovery.previous_check == "publisher_availability", tostring(recovery.previous_check))
        H.check(recovery.previous_reason == "ack_stale", tostring(recovery.previous_reason))
        H.check(#state.logs == 2, "expected recovery console log, got " .. tostring(#state.logs))
        H.check(state.logs[2]:find("recovered", 1, true) ~= nil, state.logs[2])
        H.check(state.logs[2]:find("previous check=publisher_availability", 1, true) ~= nil, state.logs[2])
        H.check(state.logs[2]:find("Request polling has resumed", 1, true) ~= nil, state.logs[2])

        -- Verify the mirror itself processes the post-recovery sample and request polling resumes.
        wait_for(function()
            local status = store.publisher_status()
            return status.available and status.ack_timestamp_ms ~= nil
        end, 3.0, "post-recovery publisher status")
        run_turn(0.05)
        H.check(file_exists(paused_req .. ".res"), "request polling did not resume after recovery")
        H.check(read_text(paused_req .. ".res"):match("^ok\n"), "resumed request reply was not ok")
    end)

    -- Scenario 2: Publisher exit produces distinct non-recoverable warning + reload guidance.
    H.case("publisher_exit_logs_distinct_reload_guidance_without_recovery", function()
        local dir = spool .. "/s2-store"
        mkdir_private(dir)
        local _, state = setup_reaper("s2")
        local common = H.common()
        local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
            json, H.check, common, dir, H.bridge)
        active_runtimes[#active_runtimes + 1] = runtime

        local store = runtime.store
        if not store.open_request_queue() then
            print("SKIP scenario 2 (Linux tmpfs /dev/shm queue unavailable)")
            return
        end
        state.time = state.time + 2.0
        runtime.tick()
        state.time = state.time + 2.0
        runtime.tick()
        wait_for(function()
            return store.last_mirrored_heartbeat() ~= nil
        end, 3.0, "scenario 2 initial mirrored ack")
        H.check(runtime.publication_failed == nil and #state.logs == 0, "unexpected initial failure")

        kill_supervisor_and_wait(store)
        state.time = state.time + 2.0
        runtime.tick()

        H.check(runtime.publication_failed == true, "publication_failed not set on publisher exit")
        local failure = assert(runtime.publication_failure, "missing publisher exit metadata")
        H.check(failure.publisher_exited == true, "expected publisher_exited = true")
        H.check(failure.check == "publisher_exited", "unexpected check: " .. tostring(failure.check))
        H.check(#state.logs == 1, "expected 1 publisher exit log, got " .. tostring(#state.logs))
        H.check(state.logs[1]:find("publisher exited", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("check=publisher_exited", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("will not resume automatically", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("Reload the bridge", 1, true) ~= nil, state.logs[1])

        -- Subsequent ticks stay paused without duplicate spam or recovery notices.
        state.time = state.time + 2.0
        runtime.tick()
        state.time = state.time + 2.0
        runtime.tick()
        H.check(#state.logs == 1, "duplicate log after publisher exit")
        H.check(runtime.publication_failed == true, "dead publisher falsely recovered")
        H.check(runtime.last_publication_recovery == nil, "unexpected recovery metadata")
    end)

    -- Scenario 3: Escalation from transient ack_stale pause to publisher_exited emits reload warning.
    H.case("transient_pause_escalates_when_publisher_exits", function()
        local dir = spool .. "/s3-store"
        local scratch = spool .. "/s3-scratch"
        mkdir_private(dir)
        mkdir_private(scratch)
        local _, state = setup_reaper("s3")
        local common = H.common()
        local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
            json, H.check, common, dir, H.bridge)
        active_runtimes[#active_runtimes + 1] = runtime

        local store = runtime.store
        if not store.open_request_queue() then
            print("SKIP scenario 3 (Linux tmpfs /dev/shm queue unavailable)")
            return
        end
        state.time = state.time + 2.0
        runtime.tick()
        state.time = state.time + 2.0
        runtime.tick()
        wait_for(function()
            return store.last_mirrored_heartbeat() ~= nil
        end, 3.0, "scenario 3 initial mirrored ack")

        local base_time = real_os_time()
        local lock = hold_lock_until_released(store.directory, scratch)
        os.time = function() return base_time + 11 end
        state.time = state.time + 2.0
        runtime.tick()
        os.time = real_os_time
        lock.release()

        H.check(#state.logs == 1 and runtime.publication_failure.publisher_exited == false,
            "expected transient pause before exit")

        kill_supervisor_and_wait(store)
        state.time = state.time + 2.0
        runtime.tick()

        H.check(#state.logs == 2, "expected escalation console message, got " .. tostring(#state.logs))
        H.check(runtime.publication_failure.publisher_exited == true, "expected publisher_exited on escalation")
        H.check(state.logs[2]:find("publisher exited", 1, true) ~= nil, state.logs[2])
        H.check(state.logs[2]:find("Reload the bridge", 1, true) ~= nil, state.logs[2])

        state.time = state.time + 2.0
        runtime.tick()
        H.check(#state.logs == 2, "duplicate escalation log emitted")
    end)

    -- Scenario 4: Exception during store.heartbeat records heartbeat_exception and recovers.
    H.case("heartbeat_exception_records_detail_and_recovers", function()
        local dir = spool .. "/s4-store"
        mkdir_private(dir)
        local _, state = setup_reaper("s4")
        local common = H.common()
        local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
            json, H.check, common, dir, H.bridge)
        active_runtimes[#active_runtimes + 1] = runtime

        local store = runtime.store
        if not store.open_request_queue() then
            print("SKIP scenario 4 (Linux tmpfs /dev/shm queue unavailable)")
            return
        end
        state.time = state.time + 2.0
        runtime.tick()
        state.time = state.time + 2.0
        runtime.tick()
        wait_for(function()
            return store.last_mirrored_heartbeat() ~= nil
        end, 3.0, "scenario 4 initial mirrored ack")

        local real_heartbeat = store.heartbeat
        store.heartbeat = function()
            error("simulated heartbeat write error", 0)
        end
        state.time = state.time + 2.0
        runtime.tick()
        store.heartbeat = real_heartbeat

        H.check(runtime.publication_failed == true, "publication_failed not set on exception")
        H.check(runtime.publication_failure.check == "heartbeat_exception",
            tostring(runtime.publication_failure.check))
        H.check(#state.logs == 1, "expected 1 exception log")
        H.check(state.logs[1]:find("check=heartbeat_exception", 1, true) ~= nil, state.logs[1])
        H.check(state.logs[1]:find("simulated heartbeat write error", 1, true) ~= nil, state.logs[1])

        state.time = state.time + 2.0
        runtime.tick()
        H.check(runtime.publication_failed == nil, "did not recover after heartbeat restored")
        H.check(#state.logs == 2, "expected recovery log after heartbeat exception")
        H.check(state.logs[2]:find("previous check=heartbeat_exception", 1, true) ~= nil, state.logs[2])
        H.check(state.logs[2]:find("Request polling has resumed", 1, true) ~= nil, state.logs[2])
    end)
end

local ok, err = xpcall(run_all, debug.traceback)
cleanup_all()
if not ok then
    io.stderr:write(tostring(err) .. "\n")
    os.exit(1)
end
H.finish("linux-publication-recovery")
