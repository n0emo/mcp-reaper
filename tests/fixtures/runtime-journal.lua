-- Offline runtime journal, wire and callback conformance fixture.
-- Synthetic structural checks only; this is not native REAPER qualification.

local root = assert(os.getenv("MCP_REAPER_ROOT"), "MCP_REAPER_ROOT is required")
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"), "MCP_REAPER_TEST_SPOOL is required")
local harness_path = root .. "/tests/fixtures/provider-contracts/harness.lua"
local H = assert(loadfile(harness_path))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local json = H.json

local function fresh(name)
    local reaper, state = fake.new()
    _G.reaper = reaper
    local project = state.add_project("journal-" .. name, "/fixture/" .. name .. ".rpp")
    state.active_project = project
    return reaper, state, project
end

local function path(...)
    return table.concat({...}, "/")
end

local function read_bytes(filename)
    local file = assert(io.open(filename, "rb"))
    local value = assert(file:read("*a"))
    file:close()
    return value
end

local function read_json(filename)
    return json.decode(read_bytes(filename))
end

local function shell_quote(value)
    return "'" .. value:gsub("'", "'\\''") .. "'"
end

local function trim(value)
    return (value:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function file_exists(filename)
    local file = io.open(filename, "rb")
    if file then file:close(); return true end
    return false
end

local windows = package.config:sub(1, 1) == "\\"

local function same_path(left, right)
    if windows then
        return left:gsub("\\", "/") == right:gsub("\\", "/")
    end
    return left == right
end

local function file_mode(filename)
    if windows then return file_exists(filename) and "private" or nil end
    local pipe = io.popen("stat -c '%a' " .. shell_quote(filename)
        .. " 2>/dev/null || stat -f '%Lp' " .. shell_quote(filename) .. " 2>/dev/null", "r")
    if not pipe then return nil end
    local mode = trim(pipe:read("*a") or "")
    pipe:close()
    return mode
end

local function is_private(filename)
    if windows then
        -- Windows has no POSIX mode. The offline fixture only verifies that the
        -- bridge produced the private record; ACL qualification is not claimed.
        return file_exists(filename)
    end
    return file_mode(filename) == "600"
end

local function write_json(filename, value)
    local file = assert(io.open(filename, "wb"))
    assert(file:write(json.encode(value)))
    assert(file:close())
end

local function write_text(filename, value)
    local file = assert(io.open(filename, "wb"))
    assert(file:write(value))
    assert(file:close())
end

local function make_directory(directory)
    if windows then
        local native = directory:gsub("/", "\\")
        local quoted = '"' .. native:gsub('"', '""') .. '"'
        local ok = os.execute("cmd.exe /D /C if not exist " .. quoted .. " mkdir " .. quoted .. " >NUL 2>NUL")
        H.check(ok == true or ok == 0, "could not create fixture directory: " .. directory)
        return
    end
    local ok = os.execute("mkdir -p " .. shell_quote(directory))
    H.check(ok == true or ok == 0, "could not create fixture directory: " .. directory)
end

local function next_hex(seed)
    return string.rep(string.format("%x", seed):sub(-1), 32)
end

-- R2: recognized JSON arrays are ordinary wire tables, never resource handles.
local wire = assert(loadfile(H.bridge .. "mcp_reaper_runtime_wire.lua"))(json, H.check)
local exported = 0
local array_value = json.array({1, {nested = true}})
local encoded = wire.encode({n = 1, [1] = array_value}, function()
    exported = exported + 1
    return "should-not-export"
end, function() return false end)
H.check(exported == 0, "wire encoder exported a JSON array as a resource: " .. exported)
H.check(encoded[1].type == "table" and #encoded[1].entries == 2,
    "wire encoder did not preserve the JSON array table")
local again = wire.encode({n = 1, [1] = array_value}, function()
    exported = exported + 1
    return "should-not-export"
end, function() return false end)
H.check(exported == 0 and #again[1].entries == 2,
    "repeated array encoding grew the resource export registry")

-- R1: the native callback journal must survive the real JSON encoder.
do
    local _, state = fresh("callback")
    local instance = next_hex(1)
    local session = next_hex(2)
    local project_id = next_hex(3)
    local token = next_hex(4)
    local script_id = instance .. "-" .. token
    local record = {
        script_id = script_id, instance_id = instance, session_id = session, project_id = project_id,
        state = "starting", source_name = "journal callback", command_id = 42001,
        created_unix_ms = 1, section_id = 0,
    }
    local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
        json, H.check, spool .. "/callback-store", instance, session)
    local native_directory = path(store.instances_directory, instance, "native-scripts")
    store.private_directory(native_directory)
    local record_path = path(native_directory, script_id .. ".json")
    H.check(store.publish_private_record(record_path, record), "could not write native script journal")
    state.action_context = {0, 42001}
    state.set_ext("mcp-reaper-native-scripts", "session:" .. store.directory, session)
    local source = [[
        mcp.observe_callback("constructed", {calls = 0})
        mcp.observe_callback("invoked", {calls = 1})
    ]]
    assert(loadfile(H.bridge .. "mcp_reaper_native_scripts.lua"))(json, H.check, nil, {
        native = true, store = store, script_id = script_id, source = source,
        arguments = json.encode(json.array()),
    }, wire)
    for _, callback in ipairs(state.exits) do callback() end
    local journal_path = path(store.directory, "callback-observations", script_id .. ".json")
    local journal = read_json(journal_path)
    H.check(json.is_array(journal.events) and #journal.events == 2,
        "callback events were not encoded as a JSON array")
    H.check(journal.events[1].event == "constructed" and journal.events[2].event == "invoked",
        "callback event ordering was not retained")
    H.check(is_private(record_path), "native script journal was not private")
    H.check(is_private(journal_path), "native callback journal was not private")
end

-- R3.2/R4: the actual edit-request writer publishes private journals and
-- applies bounded maintenance before admission.
do
    local _, _, edit_project = fresh("edit")
    edit_project.id = next_hex(12)
    local instance = next_hex(13)
    local session = next_hex(14)
    local edit_store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
        json, H.check, spool .. "/edit-store", instance, session)
    local edit_common = H.common()
    local dispatch_calls = 0
    local edit = assert(loadfile(H.bridge .. "mcp_reaper_edit_requests.lua"))(json, H.check,
        edit_common, {
            store = edit_store, instance_id = instance, session_id = session,
            check_target = function() end,
            target_project = function() return edit_project end,
            selected = function(project, callback) return callback(project.pointer) end,
            diagnostic = function(problem) return tostring(problem) end,
            project_if_open = function() return true end,
        })
    local function edit_target()
        return {instance_id = instance, project_id = edit_project.id}
    end
    local privacy_args = {
        request_id = "privacy-edit", expected_revision = edit_common.project_revision(edit_project.pointer),
        steps = json.array({{tool = "execute_lua", namespace = "execution_json", arguments = {source = "return true"}}}),
    }
    local dispatch = function()
        dispatch_calls = dispatch_calls + 1
        return {status = "ok"}
    end
    local result = edit.apply_edit_request(privacy_args, edit_target(), dispatch)
    H.check(result.state == "completed", "edit-request privacy fixture did not complete")
    H.check(result.journal_version == nil and result.journal_updated_unix_ms == nil,
        "internal edit journal fields leaked into the public result")
    local request_dir = path(edit_store.directory, "edit-requests")
    local started_path = path(request_dir, "edit-privacy-edit.started.json")
    local outcome_path = path(request_dir, "edit-privacy-edit.outcome.json")
    H.check(is_private(started_path), "edit-request started journal was not private")
    H.check(is_private(outcome_path), "edit-request outcome journal was not private")

    -- Recent replay evidence stays and is idempotent.
    local replay = edit.apply_edit_request(privacy_args, edit_target(), dispatch)
    H.check(replay.state == "completed" and replay.request_id == "privacy-edit",
        "recent edit replay did not return the stored outcome")
    H.check(dispatch_calls == 1, "recent edit replay dispatched again")

    local now = os.time() * 1000
    local old = now - 25 * 60 * 60 * 1000
    local function write_pair(id, state, updated, outcome_id, outcome_session)
        local base = "edit-" .. id:lower()
        local started = {request_id = id, session_id = session, project_id = edit_project.id,
            target = edit_target(), arguments = {}, external_effects = json.array(), journal_version = 1,
            journal_created_unix_ms = updated, journal_updated_unix_ms = updated}
        local outcome = {request_id = outcome_id or id, state = state, steps = json.array(), external_effects = json.array(),
            project_id = edit_project.id, session_id = outcome_session or session, journal_version = 1,
            journal_instance_id = instance,
            journal_created_unix_ms = updated, journal_updated_unix_ms = updated}
        H.check(edit_store.publish_private_record(path(request_dir, base .. ".started.json"), started),
            "could not write retention started fixture")
        H.check(edit_store.publish_private_record(path(request_dir, base .. ".outcome.json"), outcome),
            "could not write retention outcome fixture")
        return path(request_dir, base .. ".started.json"), path(request_dir, base .. ".outcome.json")
    end
    local expired_started, expired_outcome = write_pair("expired-edit", "completed", old)
    local unknown_started, unknown_outcome = write_pair("unknown-edit", "unknown", old)
    local case_started, case_outcome = write_pair("Case-Edit", "completed", old, "case-edit")
    local wrong_started, wrong_outcome = write_pair("wrong-owner", "completed", old, nil, next_hex(9))
    local foreign = path(request_dir, "edit-foreign.txt")
    write_text(foreign, "foreign")
    local maintenance = edit.apply_edit_request({
        request_id = "maintenance-edit", expected_revision = edit_common.project_revision(edit_project.pointer),
        steps = json.array({{tool = "execute_lua", namespace = "execution_json", arguments = {source = "return true"}}}),
    }, edit_target(), dispatch)
    H.check(maintenance.state == "completed", "maintenance admission edit failed")
    H.check(not file_exists(expired_started) and not file_exists(expired_outcome),
        "expired terminal edit journals were not retained-pruned")
    H.check(file_exists(unknown_started) and file_exists(unknown_outcome),
        "uncertain edit evidence was pruned")
    H.check(file_exists(foreign), "foreign edit file was pruned")
    H.check(file_exists(started_path) and file_exists(outcome_path),
        "recent replay evidence was pruned")
    H.check(file_exists(case_started) and file_exists(case_outcome), "a case-colliding edit pair was pruned")
    H.check(file_exists(wrong_started) and file_exists(wrong_outcome), "a foreign edit outcome was pruned")

    local function apply(id)
        return pcall(edit.apply_edit_request, {
            request_id = id, expected_revision = privacy_args.expected_revision, steps = privacy_args.steps,
        }, edit_target(), dispatch)
    end
    local before = dispatch_calls
    H.check(not apply("case-edit") and not apply("wrong-owner") and dispatch_calls == before,
        "contested edit evidence allowed dispatch")
    if not windows then
        local fifo = path(request_dir, "unknown-fifo")
        H.check(os.execute("mkfifo " .. shell_quote(fifo)), "could not create fixture FIFO")
        local fifo_ok, fifo_problem = apply("fifo-blocked")
        H.check(not fifo_ok and tostring(fifo_problem):find("unsafe entry", 1, true) and dispatch_calls == before,
            "unknown FIFO was opened or bypassed admission")
        H.check(os.remove(fifo), "could not remove fixture FIFO")
        H.check(os.execute("chmod 300 " .. shell_quote(request_dir)), "could not deny inventory fixture access")
        local denied_ok, denied_problem = apply("unreadable-inventory")
        H.check(os.execute("chmod 700 " .. shell_quote(request_dir)), "could not restore edit fixture access")
        H.check(not denied_ok and tostring(denied_problem):find("inventory", 1, true) and dispatch_calls == before,
            "failed inventory was interpreted as empty")
    end

    local started, terminal = write_pair("interrupted", "completed", old)
    local fence = path(request_dir, "edit-interrupted.retiring.json")
    local real_remove = os.remove
    os.remove = function(name)
        if same_path(name, started) then return nil, "injected started unlink failure", 13 end
        return real_remove(name)
    end
    local trigger_ok = apply("retirement-trigger")
    os.remove = real_remove
    H.check(trigger_ok and file_exists(started) and file_exists(fence) and not file_exists(terminal),
        "interrupted pair removal did not leave its replay fence")
    before = dispatch_calls
    H.check(not apply("interrupted") and dispatch_calls == before, "interrupted retirement dispatched again")
    H.check(apply("retirement-retry") and not file_exists(started) and not file_exists(fence),
        "interrupted pair removal did not finish on retry")
    started, terminal = write_pair("final-unlink", "completed", old)
    fence = path(request_dir, "edit-final-unlink.retiring.json")
    os.remove = function(name)
        if same_path(name, fence) then return nil, "injected fence unlink failure", 13 end
        return real_remove(name)
    end
    trigger_ok = apply("last-unlink-trigger")
    os.remove = real_remove
    H.check(trigger_ok and not file_exists(started) and not file_exists(terminal) and file_exists(fence),
        "failed final unlink did not retain the owned retirement fence")
    before = dispatch_calls
    H.check(not apply("final-unlink") and dispatch_calls == before,
        "an outcome-only retirement fence allowed repeated dispatch")
    H.check(apply("last-unlink-retry") and not file_exists(fence), "owned retirement fence did not finish on retry")

    -- Pinned file-count quota refuses before dispatch.
    local quota_store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
        json, H.check, spool .. "/edit-quota", next_hex(15), next_hex(16))
    local quota = assert(loadfile(H.bridge .. "mcp_reaper_edit_requests.lua"))(json, H.check,
        edit_common, {
            store = quota_store, instance_id = next_hex(15), session_id = next_hex(16),
            check_target = function() end,
            target_project = function() return edit_project end,
            selected = function(project, callback) return callback(project.pointer) end,
            diagnostic = function(problem) return tostring(problem) end,
            project_if_open = function() return true end,
        })
    local quota_dir = path(quota_store.directory, "edit-requests")
    quota_store.private_directory(quota_dir)
    for index = 1, 511 do write_text(path(quota_dir, string.format("pinned-%03d", index)), "x") end
    local quota_dispatched = false
    local ok, problem = pcall(quota.apply_edit_request, {
        request_id = "quota-edit", expected_revision = edit_common.project_revision(edit_project.pointer),
        steps = json.array({{tool = "execute_lua", namespace = "execution_json", arguments = {source = "return true"}}}),
    }, {instance_id = next_hex(15), project_id = edit_project.id}, function()
        quota_dispatched = true
        return {status = "ok"}
    end)
    H.check(not ok and tostring(problem):find("quota is full", 1, true),
        "pinned quota did not refuse admission")
    H.check(not quota_dispatched, "pinned quota dispatched an edit before reserving outcome room")
    H.check(not file_exists(path(quota_dir, "edit-quota-edit.started.json")),
        "pinned quota wrote a started journal")
    for index = 1, 511 do H.check(os.remove(path(quota_dir, string.format("pinned-%03d", index))), "quota fixture cleanup") end
    local function sparse(name, bytes)
        local file = assert(io.open(path(quota_dir, name), "wb"))
        assert(file:seek("set", bytes - 1))
        assert(file:write("\0"))
        assert(file:close())
    end
    for index = 1, 63 do sparse("bytes-" .. index, 2 * 1024 * 1024) end
    sparse("outcome-reserve-blocker", 600 * 1024)
    local args = {request_id = "aggregate", expected_revision = privacy_args.expected_revision, steps = privacy_args.steps}
    local target = {instance_id = next_hex(15), project_id = edit_project.id}
    before = dispatch_calls
    H.check(not pcall(quota.apply_edit_request, args, target, dispatch) and dispatch_calls == before,
        "aggregate bytes did not reserve the full 1.5 MiB outcome before edit dispatch")
    H.check(os.remove(path(quota_dir, "outcome-reserve-blocker")), "could not restore edit quota capacity")
    H.check(quota.apply_edit_request(args, target, dispatch).state == "completed" and dispatch_calls == before + 1,
        "a permissible aggregate at the per-file boundary was denied")
end

-- Exercise real registration, the generated wrapper, exit and the entire
-- bridge cleanup tick before independently reading callback evidence.
do
    local host, native_state = fresh("native-retention")
    local native_root = spool .. "/native-retention"
    local registration_calls, removals, block_removal = 0, 0, true
    local registered, action_files, callbacks, exits = {}, {}, {}, {}
    host.AddRemoveReaScript = function(add, section_id, filename, commit)
        H.check(section_id == 0 and commit, "unexpected managed action registration mode")
        if add then
            registration_calls = registration_calls + 1
            local command = 42000 + registration_calls
            registered[command], action_files[filename] = filename, command
            return command
        end
        removals = removals + 1
        if block_removal then return 0 end
        local command = action_files[filename]
        if not command then return 0 end
        registered[command], action_files[filename] = nil, nil
        return command
    end
    host.ReverseNamedCommandLookup = function(command) return registered[command] and ("RS" .. command) end
    host.NamedCommandLookup = function(name)
        local command = tonumber(name:match("^_RS(%d+)$"))
        return registered[command] and command or 0
    end
    host.kbd_getTextFromCmd = function(command) return registered[command] and "Managed test action" or "" end
    host.Main_OnCommand = function(command)
        local native_reaper = setmetatable({
            defer = function(callback) callbacks[#callbacks + 1] = callback end,
            atexit = function(callback) exits[#exits + 1] = callback end,
            get_action_context = function() return false, registered[command], 0, command end,
        }, {__index = host})
        local env = setmetatable({reaper = native_reaper}, {__index = _G})
        env._G = env
        env.loadfile = function(filename) return loadfile(filename, "t", env) end
        env.dofile = function(filename) return assert(env.loadfile(filename))() end
        assert(env.loadfile(registered[command]))()
    end
    local function load_runtime()
        return assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(json, H.check, H.common(), native_root, H.bridge)
    end
    local native = load_runtime()
    native.tick()
    local source = [[
        mcp.observe_callback("attached", {context_retained = true})
        reaper.defer(function() mcp.observe_callback("invoked", {calls = 1}) end)
        reaper.atexit(function() mcp.observe_callback("detached", {detached = true, unchanged = true}) end)
    ]]
    local function start()
        local script = native.handlers.start_native_script({source = source}).script
        H.check(script.state == "running", "native fixture did not acknowledge the real wrapper")
        for _, fn in ipairs(callbacks) do fn() end
        for _, fn in ipairs(exits) do fn() end
        callbacks, exits = {}, {}
        return script
    end
    local script = start()
    local native_dir = path(native.directory, "native-scripts")
    local proof_dir = path(native.directory, "callback-observations")
    local proof = path(proof_dir, script.script_id .. ".json")
    local wrapper = path(native_dir, script.script_id .. ".lua")
    local record = path(native_dir, script.script_id .. ".json")
    native_state.time = 1
    native.tick()
    H.check(removals == 1 and registered[script.command_id] and file_exists(wrapper) and read_json(record).cleanup_pending,
        "failed action unregistration did not pin the registration")
    block_removal = false
    native_state.time = 2
    native.tick()
    H.check(removals == 2 and not registered[script.command_id] and not file_exists(wrapper),
        "the cleanup tick did not promptly unregister the settled action")
    local observation = read_json(proof)
    H.check(#observation.events == 3 and observation.events[1].event == "attached"
        and observation.events[2].event == "invoked" and observation.events[3].event == "detached"
        and observation.events[3].detached and observation.events[3].unchanged and #callbacks == 0,
        "cleanup before readback lost or changed callback ordering, detach or quiescence proof")
    H.check(read_json(record).cleanup_settled_unix_ms and not read_json(record).cleanup_pending,
        "the native journal did not persist settled cleanup")

    local _, other_state = fresh("native-wrong-owner")
    other_state.set_ext("mcp-reaper-bridge", "instance-id", next_hex(1))
    local other = load_runtime()
    H.check(other.handlers.get_native_script({script_id = script.script_id}).script.state == "completed",
        "historical native status did not resolve by owner")
    H.expect_error(function() other.handlers.forget_native_script({script_id = script.script_id}) end,
        "originating REAPER instance", "cross-instance native evidence forgetting")
    H.check(file_exists(proof), "another instance removed the callback proof")
    _G.reaper = host

    local orphan = path(proof_dir, "orphan.json.previous")
    local file = assert(io.open(orphan, "wb"))
    assert(file:seek("set", 64 * 1024 * 1024 - 500 * 1024 - 1))
    assert(file:write("\0"))
    assert(file:close())
    local before = registration_calls
    local ok, problem = pcall(native.handlers.start_native_script, {
        source = source,
        args = json.array({{type = "string", value = string.rep("\n", 120 * 1024)}}),
    })
    H.check(not ok and tostring(problem):find("quota", 1, true) and registration_calls == before,
        "orphan backup bytes plus serialized arguments bypassed native quota before registration")
    H.check(os.remove(orphan), "could not remove fixture orphan")
    for i = 1, 64 do write_text(path(proof_dir, "orphan-" .. i .. ".bin"), "x") end
    H.check(not pcall(native.handlers.start_native_script, {source = source}) and registration_calls == before,
        "unknown entries bypassed the native record cap")
    for i = 1, 64 do H.check(os.remove(path(proof_dir, "orphan-" .. i .. ".bin")), "could not remove fixture orphan") end

    local real_time = os.time
    os.time = function() return real_time() + 25 * 60 * 60 end
    local recent = start()
    os.time = real_time
    H.check(not file_exists(proof) and not file_exists(record)
        and file_exists(path(proof_dir, recent.script_id .. ".json")),
        "aged native history was not pruned independently of fresh callback proof")
    os.time = function() return real_time() + 25 * 60 * 60 end
    H.check(native.handlers.forget_native_script({script_id = recent.script_id}).forgotten
        and not file_exists(path(proof_dir, recent.script_id .. ".json")),
        "owner forget did not remove the matching native record and callback")
    os.time = real_time
end

-- Load a real runtime for the job-journal checks.
local reaper, state, project = fresh("jobs")
local common = H.common()
local runtime = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
    json, H.check, common, spool .. "/runtime", H.bridge)
H.check(type(runtime.generation_retired) == "function",
    "runtime.generation_retired must be exported to producers")
H.check(runtime.generation_retired({session_id = runtime.session_id}) == false,
    "unretired generation must not be reported retired")
local revision = common.project_revision(project.pointer)

local function tick_until_job(job_id, states)
    for _ = 1, 200 do
        runtime.tick()
        local record = runtime.handlers.get_job({job_id = job_id}, nil).job
        for _, wanted in ipairs(states) do
            if record.state == wanted then return record end
        end
    end
    error("job did not reach " .. table.concat(states, "/"), 0)
end

-- R4: explicit producer identity is persisted before payload bytes and hidden
-- from the public job projection. Core reads the raw authoritative journal.
local artifact_id = "art1_" .. string.rep("a", 32)
local launched = runtime.handlers.start_lua_job({
    source = "mcp.register_artifact('" .. artifact_id .. "', 'binary'); return true",
    expected_revision = revision, deadline_seconds = 60,
}, nil)
local completed = tick_until_job(launched.job.job_id, {"completed", "failed"})
H.check(completed.state == "completed", "artifact marker job did not complete: " .. tostring(completed.error))
for field in pairs({artifact_producer = true, deadline_unix_ms = true, persistence_phase = true,
    updated_unix_ms = true, created_unix_ms = true}) do
    H.check(completed[field] == nil, "public job leaked private field " .. field)
end
local raw = read_json(path(runtime.directory, "jobs", launched.job.job_id .. ".json"))
H.check(json.is_object(raw.artifact_producer) and raw.artifact_producer.version == 1
    and raw.artifact_producer.kind == "binary" and json.is_array(raw.artifact_producer.artifact_ids)
    and #raw.artifact_producer.artifact_ids == 1 and raw.artifact_producer.artifact_ids[1] == artifact_id,
    "raw job journal did not retain the authoritative artifact producer marker")
H.check(type(raw.deadline_unix_ms) == "number", "job deadline was not persisted")
H.check(raw.durability == "atomic_unsynced",
    "job journal did not state explicit unsynced durability")
H.check(is_private(path(runtime.directory, "jobs", launched.job.job_id .. ".json")),
    "actual store.write_job did not publish a private 0600 job journal")

-- R4: the runtime marks the producer automatically when a binary writer begins,
-- before the first append.
local automatic = runtime.handlers.start_lua_job({
    source = [[
        local writer = mcp.artifact_begin(8)
        mcp.artifact_append(writer, "AAAAAAAA")
        mcp.artifact_finish(writer)
        return true
    ]],
    expected_revision = common.project_revision(project.pointer),
}, nil)
local automatic_completed = tick_until_job(automatic.job.job_id, {"completed", "failed"})
H.check(automatic_completed.state == "completed",
    "automatic binary marker job failed: " .. tostring(automatic_completed.error))
local automatic_raw = read_json(path(runtime.directory, "jobs", automatic.job.job_id .. ".json"))
H.check(automatic_raw.artifact_producer.kind == "binary"
    and #automatic_raw.artifact_producer.artifact_ids == 1,
    "begin_sink did not persist the binary artifact producer marker")
H.check(automatic_completed.artifact_producer == nil,
    "automatic producer marker leaked into the public projection")
local automatic_id = automatic_raw.artifact_producer.artifact_ids[1]
H.expect_error(function()
    runtime.handlers.forget_job({job_id = automatic.job.job_id}, nil)
end, "artifact job", "staged artifact evidence forgetting")
do
    local _, other_state = fresh("foreign-jobs")
    other_state.set_ext("mcp-reaper-bridge", "instance-id", next_hex(11))
    local other = assert(loadfile(H.bridge .. "mcp_reaper_runtime.lua"))(
        json, H.check, H.common(), spool .. "/runtime", H.bridge)
    other.tick()
    H.check(other.handlers.get_job({job_id = automatic.job.job_id}).job.state == "completed",
        "another instance could not read historical job status")
    H.expect_error(function()
        other.handlers.forget_job({job_id = automatic.job.job_id})
    end, "originating REAPER instance", "cross-instance producer forgetting")
    H.check(file_exists(path(runtime.directory, "jobs", automatic.job.job_id .. ".json")),
        "the other instance unlinked the producer journal")
    _G.reaper = reaper
end
-- Simulate the core commit visibility point: a matching ready owner record.
local automatic_directory = path(runtime.directory, "artifacts-v1", automatic_id)
make_directory(automatic_directory)
write_json(path(automatic_directory, "record.json"), {
    version = 1, state = "ready", artifact = {
        artifact_id = automatic_id,
        owner = {instance_id = runtime.instance_id, session_id = runtime.session_id,
            project_id = automatic_completed.project_id, job_id = automatic.job.job_id},
    },
})
H.check(runtime.handlers.forget_job({job_id = automatic.job.job_id}, nil).forgotten,
    "committed artifact evidence did not release the job guard")
H.expect_error(function()
    runtime.handlers.get_job({job_id = automatic.job.job_id}, nil)
end, "forgotten", "committed artifact job forgetting")

do
    local corrupt_path = path(runtime.directory, "jobs", launched.job.job_id .. ".json")
    local original = read_json(corrupt_path)
    write_text(corrupt_path, "{")
    H.check(not runtime.store.remove_job(launched.job.job_id) and file_exists(corrupt_path),
        "an unreadable journal was unlinked")
    H.expect_error(function() runtime.handlers.forget_job({job_id = launched.job.job_id}) end,
        "forgotten", "public unreadable journal forgetting")
    write_json(corrupt_path, original)
end

if not windows then
    local store = runtime.store
    local worker_id = runtime.instance_id .. "-" .. next_hex(14)
    local owner = {job_id = worker_id, instance_id = runtime.instance_id,
        session_id = runtime.session_id, project_id = runtime.project_id(project.pointer)}
    local worker = store.worker_directory(worker_id)
    store.private_directory(worker)
    H.check(store.publish_control(worker, "request.json", {protocol = 1, event = "capture", owner = owner}),
        "could not seed owned worker request")
    local request, exit, spool_lock = path(worker, "request.json"), path(worker, "worker.exit"), path(worker, ".worker.lock")
    local log, unknown = path(worker, "worker.log"), path(worker, "unknown")
    local sentinel = path(runtime.directory, "outside-sentinel.txt")
    write_text(sentinel, "outside")
    write_text(exit, "0\n")
    write_text(log, "worker log")
    write_text(spool_lock, "")
    write_text(unknown, "unrecognized")
    H.check(not store.remove_worker_directory(worker_id, owner) and file_exists(log) and file_exists(request),
        "an unknown worker child caused partial cleanup")
    H.check(os.remove(unknown) and os.remove(log), "could not replace worker fixture log")
    H.check(os.execute("ln -s " .. shell_quote(sentinel) .. " " .. shell_quote(log)), "could not seed worker fixture link")
    H.check(not store.remove_worker_directory(worker_id, owner) and file_exists(log) and file_exists(request),
        "a linked worker child caused partial cleanup")
    H.check(os.remove(log), "could not unlink fixture link")
    write_text(log, "worker log")

    local holder = assert(io.popen("/usr/bin/perl -e " .. shell_quote([[
        open my $lock, '+<', $ARGV[0] or die;
        flock $lock, 2 or die;
        $| = 1; print "held\n"; sleep 3;
    ]]) .. " " .. shell_quote(spool_lock), "r"))
    H.check(holder:read("*l") == "held", "could not acquire the fixture worker lock")
    H.check(not store.worker_exit_confirmed(worker_id, owner) and not store.remove_worker_directory(worker_id, owner)
        and file_exists(log) and file_exists(request), "cleanup modified a held worker directory")
    H.check(holder:close(), "fixture lock holder did not exit")
    H.check(store.worker_exit_confirmed(worker_id, owner), "a matching free worker exit was not confirmed")
    local remove = os.remove
    os.remove = function(name)
        if same_path(name, request) then return nil, "injected worker unlink failure", 13 end
        return remove(name)
    end
    local removed, reason = store.remove_worker_directory(worker_id, owner)
    os.remove = remove
    H.check(not removed and reason == "injected worker unlink failure" and file_exists(request)
        and store.worker_exit_confirmed(worker_id, owner), "actual worker removal failure was not retained and propagated")
    H.check(store.remove_worker_directory(worker_id, owner) and not file_exists(request),
        "a partially cleaned worker did not retry to completion")
    local outside = assert(io.open(sentinel, "rb"))
    H.check(outside:read("*a") == "outside", "worker cleanup changed the outside sentinel")
    outside:close()
end

local overflow = runtime.handlers.start_lua_job({
    source = [[
        for index = 1, 17 do
            mcp.register_artifact("art1_" .. string.format("%032x", 2000 + index), "binary")
        end
    ]],
    expected_revision = common.project_revision(project.pointer),
}, nil)
local overflow_record = tick_until_job(overflow.job.job_id, {"completed", "failed"})
H.check(overflow_record.state == "failed" and (overflow_record.error or ""):find("Too many artifact IDs", 1, true),
    "runtime accepted more than 16 artifact IDs")

-- R3: a coroutine error after a cooperative cancellation keeps the confirmed
-- cancelled state rather than becoming failed.
local cancelled = runtime.start_native_job(project.pointer, {
    deadline_seconds = 60, read_only = true, cooperative_cancel = true,
    expected_revision = common.project_revision(project.pointer),
}, function(mcp)
    mcp.sleep(30)
    error("cancelled boom")
end).job
tick_until_job(cancelled.job_id, {"running"})
runtime.handlers.cancel_job({job_id = cancelled.job_id}, nil)
local terminal = tick_until_job(cancelled.job_id, {"cancelled", "failed", "expired", "lost"})
H.check(terminal.state == "cancelled", "cancelled coroutine reported " .. terminal.state)

-- R5: a throwing finalizer cannot leave a clean completed projection.
local finalizer_failure = runtime.handlers.start_lua_job({
    source = "mcp.finally(function() error('finalizer boom') end); return true",
    expected_revision = common.project_revision(project.pointer),
}, nil)
local failed_finalizer = tick_until_job(finalizer_failure.job.job_id, {"completed", "failed"})
H.check(failed_finalizer.state == "failed",
    "finalizer failure was reported as " .. failed_finalizer.state)
H.check((failed_finalizer.cleanup_error or ""):find("finalizer boom", 1, true) ~= nil,
    "finalizer failure diagnosis was lost")

-- R5: a terminal journal write failure is retried rather than silently losing
-- the authoritative result.
if package.config:sub(1, 1) ~= "\\" then
    local pending_write = runtime.handlers.start_lua_job({
        source = "return true",
        expected_revision = common.project_revision(project.pointer),
    }, nil)
    local jobs_directory = path(runtime.directory, "jobs")
    local read_only = os.execute("chmod 500 " .. shell_quote(jobs_directory))
    H.check(read_only == true or read_only == 0,
        "could not make the fixture jobs directory read-only")
    runtime.tick()
    local pending = runtime.handlers.get_job({job_id = pending_write.job.job_id}, nil).job
    H.check(pending.state ~= "completed" and (pending.state == "queued" or pending.state == "running"),
        "unacknowledged terminal state was exposed publicly: " .. tostring(pending.state))
    H.check(pending.values == nil, "unacknowledged terminal values were exposed publicly")
    local before = read_json(path(jobs_directory, pending_write.job.job_id .. ".json"))
    H.check(before.state == "queued", "failed journal write unexpectedly changed the durable record")
    local restored = os.execute("chmod 700 " .. shell_quote(jobs_directory))
    H.check(restored == true or restored == 0, "could not restore the fixture jobs directory")
    runtime.tick()
    local durable = read_json(path(jobs_directory, pending_write.job.job_id .. ".json"))
    H.check(durable.state == "completed", "terminal journal write was not retried")
end

-- R7: shutdown hooks run before an unconfirmed active job becomes lost.
H.check(runtime.register_global_shutdown_hook(function()
    reaper.SetExtState('runtime-journal', 'global-shutdown-first', 'yes', false)
end), "global shutdown hook was not registered")
local shutdown_started = runtime.handlers.start_lua_job({
    source = [[
        mcp.register_shutdown_hook(function()
            assert(reaper.GetExtState('runtime-journal', 'global-shutdown-first') == 'yes')
            reaper.SetExtState('runtime-journal', 'shutdown-hook', 'called', false)
        end)
        mcp.sleep(30)
    ]],
    expected_revision = common.project_revision(project.pointer),
}, nil)
tick_until_job(shutdown_started.job.job_id, {"running"})
local artifact_shutdown = runtime.handlers.start_lua_job({
    source = [[
        local writer = mcp.artifact_begin(8)
        mcp.sleep(30)
        return writer
    ]],
    expected_revision = common.project_revision(project.pointer),
}, nil)
tick_until_job(artifact_shutdown.job.job_id, {"running"})
runtime.shutdown()
H.check(reaper.GetExtState("runtime-journal", "global-shutdown-first") == "yes",
    "global shutdown hook did not run")
H.check(reaper.GetExtState("runtime-journal", "shutdown-hook") == "called",
    "shutdown did not invoke the registered job hook after the global hook")
local stopped = runtime.handlers.get_job({job_id = shutdown_started.job.job_id}, nil).job
H.check(stopped.state == "lost", "unconfirmed shutdown job was reported as " .. stopped.state)
local retirement = read_json(path(runtime.directory, "retired-generations-v1",
    runtime.session_id .. ".json"))
local stopped_manifest = read_json(path(spool, "runtime", "instances", runtime.instance_id .. ".json"))
H.check(retirement.version == 1 and retirement.instance_id == runtime.instance_id
    and retirement.session_id == runtime.session_id and retirement.writes_stopped == true
    and retirement.reason == "shutdown", "generation retirement proof is incomplete")
H.check(retirement.process_id == stopped_manifest.process_id
    and retirement.process_start == stopped_manifest.process_start
    and retirement.process_start_kind == stopped_manifest.process_start_kind,
    "generation retirement proof did not bind the actual process identity")
H.check(runtime.generation_retired({session_id = runtime.session_id,
    process_id = retirement.process_id, process_start = retirement.process_start,
    process_start_kind = retirement.process_start_kind}),
    "runtime.generation_retired rejected the current authoritative proof")
H.check(not runtime.generation_retired({session_id = runtime.session_id, process_id = "1"}),
    "runtime.generation_retired accepted a mismatched process identity")
H.check(not runtime.generation_retired({session_id = next_hex(9)}),
    "runtime.generation_retired accepted an unrelated session")
local artifact_stopped = runtime.handlers.get_job({job_id = artifact_shutdown.job.job_id}, nil).job
H.check(artifact_stopped.state == "unreachable",
    "unconfirmed artifact worker shutdown was reported as " .. artifact_stopped.state)
local artifact_stopped_raw = read_json(path(runtime.directory, "jobs", artifact_shutdown.job.job_id .. ".json"))
local artifact_stopped_id = artifact_stopped_raw.artifact_producer.artifact_ids[1]
local retained_staging = io.open(path(runtime.directory, "artifacts-v1", artifact_stopped_id, "payload.part"), "rb")
H.check(retained_staging ~= nil, "uncertain artifact staging was cleaned without worker confirmation")
if retained_staging then retained_staging:close() end

local function job_record(id, session, extra)
    local record = {
        job_id = next_hex(5) .. "-" .. id, instance_id = next_hex(5), session_id = session,
        project_id = next_hex(7), state = "running", log = "", log_truncated = false,
        wire_version = 1, created_unix_ms = os.time() * 1000,
    }
    for key, value in pairs(extra or {}) do record[key] = value end
    return record
end

-- R5/R6: terminal inference is persisted, and artifact-pending evidence cannot
-- be removed by forget/prune.
local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
    json, H.check, spool .. "/store", next_hex(5), next_hex(6))
H.check(store.heartbeat(false), "could not publish the fixture manifest")
local published_identity = read_json(path(spool, "store", "instances", next_hex(5) .. ".json"))
H.check(published_identity.process_start_kind == store.process_start_kind,
    "manifest did not publish the preferred process_start_kind field")
H.check(published_identity.process_identity_kind == nil,
    "manifest published a non-preferred process identity field name")
H.check(published_identity.process_id == store.process_id
    and published_identity.process_start == store.process_start,
    "manifest identity fields did not match the measured registry identity")
H.check(is_private(path(spool, "store", "instances", next_hex(5) .. ".json")),
    "store.heartbeat did not publish the registry manifest privately")
if not windows then
    local name = next_hex(5) .. ".json"
    local manifest = path(store.instances_directory, name)
    local job = job_record(next_hex(0), next_hex(6))
    local jobs = path(store.directory, "jobs")
    local journal = path(jobs, job.job_id .. ".json")
    local execute, popen = os.execute, io.popen
    local calls = 0
    local function counted(original)
        return function(...)
            calls = calls + 1
            return original(...)
        end
    end
    local count_execute, count_popen = counted(execute), counted(popen)
    local function measured(write, value)
        calls = 0
        os.execute, io.popen = count_execute, count_popen
        local ok, published = pcall(write, value)
        os.execute, io.popen = execute, popen
        H.check(ok and published, "batch publication failed: " .. tostring(published))
        return calls
    end
    local heartbeat_calls, progress_calls = 0, 0
    local version = store.bridge_version
    -- Cross two 32-file batch boundaries and leave unused slots for shutdown.
    for step = 1, 70 do
        local marker = version .. "-fixture." .. step
        store.bridge_version = marker
        local previous, old
        if step <= 2 then
            previous = read_bytes(manifest)
            local replace = store.replace_file
            local function fail() return false end
            if step == 1 then store.set_private_sync(fail) else store.replace_file = fail end
            local published = store.heartbeat(false)
            store.set_private_sync(nil)
            store.replace_file = replace
            H.check(not published and read_bytes(manifest) == previous,
                "failed " .. (step == 1 and "sync" or "rename") .. " changed the manifest")
            old = assert(io.open(manifest, "rb"))
        end
        heartbeat_calls = heartbeat_calls + measured(store.heartbeat, false)
        store.bridge_version = version
        if old then
            H.check(old:read("*a") == previous, "heartbeat overwrote the open manifest in place")
            old:close()
        end
        H.check(is_private(manifest), "heartbeat manifest was not private at step " .. step)
        local current = read_json(manifest)
        H.check(current.instance_id == next_hex(5) and current.session_id == next_hex(6)
            and current.bridge_version == marker and current.heartbeat_unix_ms > 0,
            "wrong or stale heartbeat manifest at step " .. step)

        job.progress = step / 128
        progress_calls = progress_calls + measured(store.write_job, job)
        local saved = read_json(journal)
        H.check(is_private(journal) and saved.job_id == job.job_id and saved.state == "running"
            and saved.progress == job.progress, "stale or non-private progress journal at step " .. step)
    end
    H.check(store.heartbeat(true), "could not stop the fixture heartbeat")
    H.check(is_private(manifest) and read_json(manifest).heartbeat_unix_ms == 0,
        "stopped heartbeat did not publish a private stopped manifest")
    local state, entries = store.scoped_inventory(store.instances_directory, 128)
    H.check(state == "readable", "could not inspect heartbeat staging cleanup")
    for entry in pairs(entries) do
        H.check(entry == name or entry == next_hex(5), "heartbeat left a staging entry: " .. entry)
    end
    H.check(heartbeat_calls <= 6, "70 heartbeats used " .. heartbeat_calls .. " shell calls (maximum 6)")
    H.check(progress_calls <= 6, "70 progress writes used " .. progress_calls .. " shell calls (maximum 6)")
    state, entries = store.scoped_inventory(jobs, 128)
    H.check(state == "readable" and entries[job.job_id .. ".json"], "missing progress journal after stop")
    for entry in pairs(entries) do
        H.check(entry == job.job_id .. ".json", "progress left a staging entry: " .. entry)
    end

    -- A separate stop must leave a slot whose reservation marker was replaced.
    H.check(store.heartbeat(false), "could not reserve sentinel batch")
    state, entries = store.scoped_inventory(store.instances_directory, 128)
    H.check(state == "readable", "could not inspect sentinel batch")
    local batch
    for entry in pairs(entries) do
        if entry:match("^%.mcp%-stage%-" .. next_hex(6) .. "%.%d+$") then
            batch = path(store.instances_directory, entry)
            break
        end
    end
    H.check(batch ~= nil, "missing sentinel batch")
    local slot = path(batch, "1")
    local marker = read_bytes(slot)
    H.check(marker:match("^%x+:1$"), "expected an unused heartbeat slot")
    local sentinel = (marker:sub(1, 1) == "0" and "1" or "0") .. marker:sub(2)
    write_text(slot, sentinel)
    H.check(store.heartbeat(true), "could not stop sentinel batch")
    H.check(file_exists(slot) and read_bytes(slot) == sentinel, "stop changed the sentinel")
    assert(os.remove(slot))
    assert(os.remove(batch))
end
H.check(store.retire_generation("bridge_replaced"), "could not publish replacement retirement proof")
local retirement_store = read_json(store.retired_generation_path(next_hex(6)))
H.check(retirement_store.version == 1 and retirement_store.instance_id == next_hex(5)
    and retirement_store.session_id == next_hex(6) and retirement_store.writes_stopped == true
    and retirement_store.reason == "bridge_replaced",
    "replacement retirement proof is incomplete")
H.check(retirement_store.process_start_kind == store.process_start_kind
    and retirement_store.process_start == store.process_start
    and retirement_store.process_id == store.process_id,
    "replacement retirement proof lost the measured process identity")
H.check(is_private(store.retired_generation_path(next_hex(6))),
    "retirement proof was not private")
H.check(store.durability == "atomic_unsynced", "absent sync callback must state atomic_unsynced")
local sync_calls = 0
H.check(store.set_private_sync(function()
    sync_calls = sync_calls + 1
    return true
end) == "atomic_synced", "trusted private sync callback was not installed")
H.check(store.heartbeat(false), "private synced heartbeat failed")
H.check(sync_calls > 0, "trusted private sync callback was not called")
H.check(store.generation_retired({session_id = next_hex(6), process_id = store.process_id,
    process_start = store.process_start, process_start_kind = store.process_start_kind}),
    "matching retirement proof was not accepted")
H.check(not store.generation_retired({session_id = next_hex(6), process_id = "1"}),
    "mismatched process identity was accepted as retired")
H.check(not store.generation_retired({session_id = next_hex(8)}),
    "a different session was accepted as retired")

-- C5: real process identity is measured on the owning OS. Same PID/start is
-- alive, absent/dead or start-mismatched is confirmed not alive, and missing or
-- unknown identity is never treated as death.
local dead_process
do
H.check(store.process_start_kind == "linux-proc-start"
    or store.process_start_kind == "posix-ps-start"
    or store.process_start_kind == "windows-creation-handle",
    "no usable process identity kind was measured")
H.check(store.process_identity_kind == store.process_start_kind,
    "legacy identity-kind alias disagreed with process_start_kind")
H.check(store.process_id and store.process_id:match("^%d+$") and type(store.process_start) == "string"
    and #store.process_start > 0, "current process identity is incomplete")
local current_identity = store.process_identity(store.process_id, store.process_start_kind)
H.check(current_identity.state == "alive" and current_identity.process_start == store.process_start,
    "current process identity did not measure as alive")
if store.process_start_kind == "linux-proc-start" then
    H.check(store.process_start:match("^%d+$"), "Linux process_start is not field-22 start ticks")
elseif store.process_start_kind == "windows-creation-handle" then
    H.check(store.process_start:match("^%d+$"), "Windows process_start is not a decimal creation FILETIME")
else
    H.check(store.process_start:match(
        "^%a%a%a%s+%a%a%a%s+%d+%s+%d%d:%d%d:%d%d%s+%d%d%d%d$"),
        "POSIX process_start is not a fixed LC_ALL=C TZ=UTC lstart value")
end
local manifest_identity = {
    process_id = store.process_id, process_start = store.process_start,
    process_start_kind = store.process_start_kind,
}
H.check(store.process_alive(manifest_identity) == true,
    "same PID and start were not retained as alive")
local mismatched_start = store.process_start:match("^%d+$")
    and tostring(tonumber(store.process_start) + 1) or (store.process_start .. "-reused")
H.check(store.process_alive({process_id = store.process_id,
    process_start = mismatched_start,
    process_start_kind = store.process_start_kind}) == false,
    "a reused PID with a different start was not confirmed dead")
H.check(store.process_alive({process_id = store.process_id,
    process_start = store.process_start}) == nil,
    "missing identity kind fabricated a death result")

local lua = os.getenv("MCP_REAPER_LUA") or "lua"
local child_pid, child_identity, child_dead
if windows then
    local command = 'powershell.exe -NoProfile -NonInteractive -Command "'
        .. "$p=Start-Process -FilePath 'cmd.exe' -ArgumentList '/D /C ping -n 3 127.0.0.1 >NUL' "
        .. "-PassThru -WindowStyle Hidden; [Console]::Write($p.Id)\""
    local pipe = assert(io.popen(command, "r"))
    child_pid = trim(pipe:read("*l") or "")
    pipe:close()
    H.check(child_pid:match("^%d+$"), "could not retain a Windows subprocess PID")
    child_identity = store.process_identity(child_pid, store.process_start_kind)
    H.check(child_identity.state == "alive", "the retained Windows subprocess was not measured alive")
    H.check(store.process_alive({process_id = child_pid, process_start = child_identity.process_start,
        process_start_kind = store.process_start_kind}) == true,
        "the retained live Windows subprocess was not alive")
    child_dead = false
    for _ = 1, 60 do
        local alive = store.process_alive({process_id = child_pid, process_start = child_identity.process_start,
            process_start_kind = store.process_start_kind})
        if alive == false then child_dead = true; break end
        local until_time = os.clock() + 0.1
        while os.clock() < until_time do end
    end
else
    local child_command = "(" .. shell_quote(lua) .. " -e 'os.execute(\"sleep 2\")' >/dev/null 2>&1) & echo $!"
    local child_pipe = assert(io.popen(child_command, "r"))
    child_pid = trim(child_pipe:read("*l") or "")
    child_pipe:close()
    H.check(child_pid:match("^%d+$"), "could not retain a Lua subprocess PID")
    child_identity = store.process_identity(child_pid, store.process_start_kind)
    H.check(child_identity.state == "alive", "the retained Lua subprocess was not measured alive")
    H.check(store.process_alive({process_id = child_pid, process_start = child_identity.process_start,
        process_start_kind = store.process_start_kind}) == true,
        "the retained live subprocess was not alive")
    child_dead = false
    for _ = 1, 60 do
        local alive = store.process_alive({process_id = child_pid, process_start = child_identity.process_start,
            process_start_kind = store.process_start_kind})
        if alive == false then child_dead = true; break end
        os.execute("sleep 0.1")
    end
end
H.check(child_dead, "the exited subprocess did not produce confirmed absence")
dead_process = {process_id = child_pid, process_start = child_identity.process_start,
    process_start_kind = store.process_start_kind}
end

local function artifact_ids(count)
    local ids = json.array()
    for index = 1, count do ids[index] = "art1_" .. string.format("%032x", 1000 + index) end
    return ids
end
local valid16 = job_record(string.rep("8", 32), next_hex(6), {
    state = "completed", artifact_producer = {version = 1, kind = "export", artifact_ids = artifact_ids(16)},
})
H.check(store.write_job(valid16), "could not write 16-artifact fixture")
H.check(store.read_job(valid16.job_id) ~= nil, "16 artifact IDs must remain valid")
local invalid17 = job_record(string.rep("9", 32), next_hex(6), {
    state = "completed", artifact_producer = {version = 1, kind = "export", artifact_ids = artifact_ids(17)},
})
H.check(store.write_job(invalid17), "could not write 17-artifact fixture")
H.check(store.read_job(invalid17.job_id) == nil, "17 artifact IDs must be rejected")

local lost_artifact = "art1_" .. string.rep("b", 32)
make_directory(path(store.artifacts_directory, lost_artifact))
write_json(path(store.artifacts_directory, lost_artifact, "staged.json"), {})
-- A session change alone is not death evidence.
local replacement_record = job_record(string.rep("1", 32), next_hex(8), {
    deadline_unix_ms = os.time() * 1000 + 60000,
})
H.check(store.write_job(replacement_record), "could not write replacement fixture")
local replacement_state = store.read_job(replacement_record.job_id).state
H.check(replacement_state ~= "lost" and replacement_state ~= "expired",
    "a session change alone fabricated process death")

H.check(dead_process ~= nil, "concrete dead-process identity was not captured")
local dead_manifest = {
    instance_id = next_hex(5), session_id = next_hex(6),
    heartbeat_unix_ms = os.time() * 1000,
    process_id = dead_process.process_id, process_start = dead_process.process_start,
    process_start_kind = dead_process.process_start_kind,
}
write_json(path(spool, "store", "instances", next_hex(5) .. ".json"), dead_manifest)
local lost_record = job_record(string.rep("2", 32), next_hex(6), {
    deadline_unix_ms = os.time() * 1000 + 60000,
    artifact_producer = {version = 1, kind = "export", artifact_ids = json.array({lost_artifact})},
})
H.check(store.write_job(lost_record), "could not write lost fixture")
local lost = store.read_job(lost_record.job_id)
H.check(lost.state == "lost" and lost.persistence_phase == "terminal_inferred",
    "concrete process death was not inferred")
local lost_raw = read_json(path(spool, "store", "instances", next_hex(5), "jobs", lost_record.job_id .. ".json"))
H.check(lost_raw.state == "lost", "inferred loss was not persisted to the journal")
H.check(lost_raw.artifact_producer.artifact_ids[1] == lost_artifact,
    "inferred loss discarded the pending artifact producer evidence")
H.check(store.remove_job(lost_record.job_id) == false,
    "inferred terminal artifact evidence was removable")
H.check(store.heartbeat(false), "could not restore the live fixture manifest")

-- A live but blocked/uncertain owner past its deadline is not terminal: no
-- inferred expiry and no cleanup authority.
local blocked_record = job_record(string.rep("3", 32), next_hex(6), {
    deadline_unix_ms = os.time() * 1000 - 1000,
})
H.check(store.write_job(blocked_record), "could not write blocked fixture")
local blocked = store.read_job(blocked_record.job_id)
H.check(blocked.state == "unreachable" and blocked.state ~= "expired",
    "elapsed deadline fabricated terminal expiry")
local blocked_raw = read_json(path(spool, "store", "instances", next_hex(5), "jobs",
    blocked_record.job_id .. ".json"))
H.check(blocked_raw.state == "running", "uncertain deadline state was persisted as terminal")
H.check(store.remove_job(blocked_record.job_id) == false,
    "uncertain live job evidence was removed")

local retained_artifact = "art1_" .. string.rep("d", 32)
make_directory(path(store.artifacts_directory, retained_artifact))
write_json(path(store.artifacts_directory, retained_artifact, "staged.json"), {})
local retained = job_record(string.rep("4", 32), next_hex(6), {
    state = "completed", artifact_producer = {
        version = 1, kind = "export", artifact_ids = json.array({retained_artifact}),
    },
})
H.check(store.write_job(retained), "could not write retained artifact fixture")
H.check(store.remove_job(retained.job_id) == false, "staged artifact evidence was deleted")
H.check(read_json(path(spool, "store", "instances", next_hex(5), "jobs",
    retained.job_id .. ".json")).state == "completed", "retained artifact job disappeared")
-- The matching ready owner record is the private commit visibility point.
write_json(path(store.artifacts_directory, retained_artifact, "record.json"), {
    version = 1, state = "ready", artifact = {
        artifact_id = retained_artifact,
        owner = {instance_id = retained.instance_id, session_id = retained.session_id,
            project_id = retained.project_id, job_id = retained.job_id},
    },
})
H.check(store.remove_job(retained.job_id), "committed artifact evidence did not release the job")
H.check(store.job_artifact_pending(retained) == false,
    "committed artifact evidence still reported pending")

-- C3: the exact core sidecar releases pending forget/prune after commit/failure.
local ack_artifact = "art1_" .. string.rep("e", 32)
make_directory(path(store.artifacts_directory, ack_artifact))
write_json(path(store.artifacts_directory, ack_artifact, "staged.json"), {})
local ack_record = job_record(string.rep("5", 32), next_hex(6), {
    state = "completed", artifact_producer = {
        version = 1, kind = "binary", artifact_ids = json.array({ack_artifact}),
    },
})
H.check(store.write_job(ack_record), "could not write sidecar ack fixture")
write_json(store.job_sidecar_path(ack_record), {
    version = 1, job_id = ack_record.job_id, instance_id = ack_record.instance_id,
    session_id = ack_record.session_id, project_id = ack_record.project_id,
    state = "completed", artifact = {artifact_id = ack_artifact},
})
H.check(store.job_artifact_pending(ack_record),
    "completed sidecar settled while staged evidence remained")
H.check(store.remove_job(ack_record.job_id) == false,
    "completed sidecar authorized cleanup while staged evidence remained")
local ack_evidence = store.job_artifact_evidence(ack_record)
H.check(ack_evidence.artifacts[1].status == "ack_pending_cleanup",
    "pending cleanup diagnosis was not retained")
os.remove(path(store.artifacts_directory, ack_artifact, "staged.json"))
H.check(store.job_artifact_pending(ack_record) == false,
    "matching completed sidecar did not release after cleanup")
H.check(store.remove_job(ack_record.job_id), "sidecar ack did not permit terminal forgetting")
H.check(not file_exists(store.job_sidecar_path(ack_record)),
    "exact matching core sidecar was not removed with its job journal")

local failed_artifact = "art1_" .. string.rep("f", 32)
make_directory(path(store.artifacts_directory, failed_artifact))
write_json(path(store.artifacts_directory, failed_artifact, "staged.json"), {})
local failed_record = job_record(string.rep("6", 32), next_hex(6), {
    state = "failed", artifact_producer = {
        version = 1, kind = "binary", artifact_ids = json.array({failed_artifact}),
    },
})
H.check(store.write_job(failed_record), "could not write failure ack fixture")
write_json(store.job_sidecar_path(failed_record), {
    version = 1, job_id = failed_record.job_id, instance_id = failed_record.instance_id,
    session_id = failed_record.session_id, project_id = failed_record.project_id,
    state = "failed", artifact_error = {code = "cancelled", message = "fixture failure cleanup"},
})
H.check(store.job_artifact_pending(failed_record),
    "failure sidecar settled while staged evidence remained")
H.check(store.remove_job(failed_record.job_id) == false,
    "failure sidecar authorized cleanup while staged evidence remained")
os.remove(path(store.artifacts_directory, failed_artifact, "staged.json"))
H.check(store.job_artifact_pending(failed_record) == false,
    "matching failure sidecar did not release after cleanup")
H.check(store.remove_job(failed_record.job_id), "failure sidecar did not permit forgetting")

local foreign_artifact = "art1_" .. string.rep("9", 32)
make_directory(path(store.artifacts_directory, foreign_artifact))
write_json(path(store.artifacts_directory, foreign_artifact, "staged.json"), {})
local foreign_record = job_record(string.rep("7", 32), next_hex(6), {
    state = "completed", artifact_producer = {
        version = 1, kind = "binary", artifact_ids = json.array({foreign_artifact}),
    },
})
H.check(store.write_job(foreign_record), "could not write foreign sidecar fixture")
write_json(store.job_sidecar_path(foreign_record), {
    version = 1, job_id = foreign_record.job_id, instance_id = foreign_record.instance_id,
    session_id = next_hex(8), project_id = foreign_record.project_id,
    state = "completed", artifact = {artifact_id = foreign_artifact},
})
H.check(store.job_artifact_pending(foreign_record), "foreign sidecar identity released evidence")
H.check(store.remove_job(foreign_record.job_id) == false,
    "foreign sidecar identity permitted cleanup")
H.check(file_exists(store.job_sidecar_path(foreign_record)),
    "foreign sidecar was deleted with an unrelated job")

-- R3.3: unknown-only, malformed and contested directories pin evidence.
local unknown_artifact = "art1_" .. string.rep("8", 32)
make_directory(path(store.artifacts_directory, unknown_artifact))
write_text(path(store.artifacts_directory, unknown_artifact, "unknown.bin"), "unknown")
local unknown_record = job_record(string.rep("a", 32), next_hex(6), {
    state = "completed", artifact_producer = {
        version = 1, kind = "binary", artifact_ids = json.array({unknown_artifact}),
    },
})
H.check(store.write_job(unknown_record), "could not write unknown-dir fixture")
H.check(store.job_artifact_pending(unknown_record), "unknown-only artifact directory settled")
H.check(store.job_artifact_evidence(unknown_record).artifacts[1].status == "pending_unknown",
    "unknown directory status was not diagnosed")
H.check(store.remove_job(unknown_record.job_id) == false, "unknown artifact cross-reference was dropped")

local malformed_artifact = "art1_" .. string.rep("7", 32)
make_directory(path(store.artifacts_directory, malformed_artifact))
write_text(path(store.artifacts_directory, malformed_artifact, "record.json"), "{not json")
local malformed_record = job_record(string.rep("b", 32), next_hex(6), {
    state = "completed", artifact_producer = {
        version = 1, kind = "binary", artifact_ids = json.array({malformed_artifact}),
    },
})
H.check(store.write_job(malformed_record), "could not write malformed-record fixture")
H.check(store.job_artifact_pending(malformed_record), "malformed artifact record settled")
H.check(store.job_artifact_evidence(malformed_record).artifacts[1].status == "pending_malformed",
    "malformed record status was not diagnosed")
H.check(store.remove_job(malformed_record.job_id) == false, "malformed artifact cross-reference was dropped")

local foreign_leftover_artifact = "art1_" .. string.rep("6", 32)
make_directory(path(store.artifacts_directory, foreign_leftover_artifact))
write_text(path(store.artifacts_directory, foreign_leftover_artifact, "foreign.tmp"), "foreign")
local foreign_leftover = job_record(string.rep("c", 32), next_hex(6), {
    state = "completed", artifact_producer = {
        version = 1, kind = "binary", artifact_ids = json.array({foreign_leftover_artifact}),
    },
})
H.check(store.write_job(foreign_leftover), "could not write foreign-leftover fixture")
write_json(path(store.artifacts_directory, foreign_leftover_artifact, "record.json"), {
    version = 1, state = "ready", artifact = {
        artifact_id = foreign_leftover_artifact,
        owner = {instance_id = foreign_leftover.instance_id, session_id = foreign_leftover.session_id,
            project_id = foreign_leftover.project_id, job_id = foreign_leftover.job_id},
    },
})
H.check(store.job_artifact_pending(foreign_leftover),
    "ready owner proof dropped an unknown leftover cross-reference")
H.check(store.remove_job(foreign_leftover.job_id) == false,
    "unknown leftover permitted terminal forgetting")
os.remove(path(store.artifacts_directory, foreign_leftover_artifact, "foreign.tmp"))
H.check(store.job_artifact_pending(foreign_leftover) == false,
    "ready owner proof did not settle a known-clean directory")
H.check(store.remove_job(foreign_leftover.job_id), "clean ready owner record did not permit forgetting")

print("runtime journal, wire, callback, cancellation, shutdown, process identity and retention checks passed.")
