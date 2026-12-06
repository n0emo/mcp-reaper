-- Foreign-instance read-only recovery during verified Windows fast mode.
--
-- The foreign records are published with the degraded private spool writer,
-- then read through the current fast-mode public handlers. The public result
-- fields must match the degraded reads; no foreign mutation is attempted.
if package.config:sub(1, 1) ~= "\\" then return end
local root = assert(os.getenv("MCP_REAPER_ROOT"))
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"))
local source_directory = assert(os.getenv("MCP_REAPER_TEST_SOURCE"),
    "MCP_REAPER_TEST_SOURCE must name the verified archive module directory")
if source_directory:sub(-1) ~= "/" and source_directory:sub(-1) ~= "\\" then
    source_directory = source_directory .. "\\"
end
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local reaper_object, fake_state = fake.new()
_G.reaper = reaper_object
reaper.time_precise = os.clock
reaper.file_exists = function(path)
    local file = io.open(path, "rb")
    if not file then return false end
    file:close()
    return true
end
reaper.ExecProcess = function(command, timeout)
    H.check(timeout == -1, "The fixture expected asynchronous dispatch")
    local ok, _, code = os.execute('start "" /b ' .. command .. ' >NUL 2>NUL')
    H.check(ok == true or code == 0, "could not start the Windows supervisor")
    return ""
end
local json = H.json
local common = H.common()
local wire = assert(loadfile(source_directory .. "mcp_reaper_runtime_wire.lua"))(json, H.check)
local function new_id()
    return string.format("%08x%08x%08x%08x", math.random(0, 0xffffffff),
        math.random(0, 0xffffffff), math.random(0, 0xffffffff), math.random(0, 0xffffffff))
end
math.randomseed(os.time() + math.floor(os.clock() * 1000000))

-- Publish a private foreign generation and journals through the degraded
-- writer. The helper has not attached to this store object.
local foreign = new_id()
local foreign_session = new_id()
local foreign_project = new_id()
local foreign_job = foreign .. "-" .. new_id()
local foreign_script = foreign .. "-" .. new_id()
local foreign_store = assert(loadfile(source_directory .. "mcp_reaper_runtime_store.lua"))(
    json, H.check, spool, foreign, foreign_session)
H.check(foreign_store.heartbeat(false), "The foreign manifest could not be published.")
local function private_json(path, value)
    H.check(foreign_store.publish_bytes(path, json.encode(value), 2 * 1024 * 1024, true),
        "The foreign private journal could not be published: " .. tostring(path))
end
local now = os.time() * 1000
local foreign_job_record = {
    instance_id = foreign, session_id = foreign_session, project_id = foreign_project,
    job_id = foreign_job, state = "completed", log = "", log_truncated = false,
    created_unix_ms = now - 1000, updated_unix_ms = now, wire_version = 1,
    persistence_phase = "terminal",
}
H.check(foreign_store.write_job(foreign_job_record), "The foreign job journal could not be published.")
local foreign_script_record = {
    script_id = foreign_script, instance_id = foreign, session_id = foreign_session,
    project_id = foreign_project, state = "completed", source_name = "foreign-script",
    created_unix_ms = now - 1000, started_unix_ms = now - 900,
    finished_unix_ms = now, cleanup_pending = false, journal_version = 1,
}
foreign_store.private_directory(foreign_store.instances_directory .. "\\" .. foreign
    .. "\\native-scripts")
foreign_store.private_directory(foreign_store.instances_directory .. "\\" .. foreign
    .. "\\callback-observations")
private_json(foreign_store.instances_directory .. "\\" .. foreign
    .. "\\native-scripts\\" .. foreign_script .. ".json", foreign_script_record)
local foreign_callback = {
    schema_version = 1, script_id = foreign_script, instance_id = foreign,
    session_id = foreign_session, project_id = foreign_project,
    events = json.array({{event = "ran", unix_ms = now}, {event = "completed", unix_ms = now}}),
}
local foreign_callback_path = foreign_store.instances_directory .. "\\" .. foreign
    .. "\\callback-observations\\" .. foreign_script .. ".json"
private_json(foreign_callback_path, foreign_callback)
local baseline_job = foreign_store.read_job(foreign_job, true)
H.check(baseline_job and baseline_job.state == "completed",
    "The degraded foreign job read did not establish the baseline.")
local baseline_callback = foreign_store.read_private_record(foreign_callback_path, 128 * 1024)
H.check(baseline_callback and baseline_callback.script_id == foreign_script,
    "The degraded foreign callback read did not establish the baseline.")
local baseline_context = {
    store = foreign_store, instance_id = foreign, session_id = foreign_session,
    check_target = function() end,
    target_project = function() end,
}
local baseline_native = assert(loadfile(source_directory .. "mcp_reaper_native_scripts.lua"))(
    json, H.check, common, baseline_context, wire)
local baseline_script = baseline_native.handlers.get_native_script(
    {script_id = foreign_script}, nil).script
local baseline_script_list = baseline_native.handlers.list_native_scripts({},
    {instance_id = foreign, project_id = foreign_project}).scripts
H.check(baseline_script and baseline_script.script_id == foreign_script,
    "The degraded foreign native-script read did not establish the baseline.")
H.check(#baseline_script_list == 1 and baseline_script_list[1].script_id == foreign_script,
    "The degraded foreign native-script list did not establish the baseline.")
local baseline_callbacks = foreign_store.scoped_inventory(foreign_store.instances_directory
    .. "\\" .. foreign .. "\\callback-observations", 512)
local baseline_scripts = foreign_store.scoped_inventory(foreign_store.instances_directory
    .. "\\" .. foreign .. "\\native-scripts", 512)

-- An unsafe private entry must be listed by the instances root but rejected
-- when its foreign journals are opened. The local inventory must stay usable.
local unsafe = ("b"):rep(32)
local bad_dir = spool .. "\\instances\\" .. unsafe
local bad_jobs = bad_dir .. "\\jobs"
H.check(foreign_store.windows.run("$bad=" .. foreign_store.windows.literal(bad_dir) .. "\n"
    .. "[IO.Directory]::CreateDirectory($bad) | Out-Null\n"
    .. "[IO.Directory]::CreateDirectory((Join-Path $bad 'jobs')) | Out-Null\n"
    .. "$acl=[IO.Directory]::GetAccessControl($bad)\n"
    .. "$sid=New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545')\n"
    .. "$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid,'ReadAndExecute','Allow')))\n"
    .. "[IO.Directory]::SetAccessControl($bad,$acl)"), "The unsafe foreign fixture could not be created.")
local bad_job = unsafe .. "-" .. new_id()
local bad_file = io.open(bad_jobs .. "\\" .. bad_job .. ".json", "wb")
assert(bad_file)
assert(bad_file:write(json.encode({job_id = bad_job, instance_id = unsafe})))
assert(bad_file:close())

-- Current fast-mode runtime. The local instance is the fake host's instance.
local runtime = assert(loadfile(source_directory .. "mcp_reaper_runtime.lua"))(
    json, H.check, common, spool, source_directory)
local local_store = runtime.store
local client = runtime.bridge_fs
local deadline = os.clock() + 20
repeat runtime.step_client() until runtime.bridge_mode() == "fast" or os.clock() > deadline
H.check(runtime.bridge_mode() == "fast", "The local fast-mode helper did not attach: "
    .. tostring(client and client.last_error))
runtime.tick()
local function invoke(operation, ...)
    local co = coroutine.create(operation)
    local arguments = table.pack(...)
    local results = table.pack(coroutine.resume(co, table.unpack(arguments, 1, arguments.n)))
    while coroutine.status(co) ~= "dead" do
        H.check(results[1], tostring(results[2]))
        H.check(type(results[2]) == "table" and results[2].__mcp_bridge_fs_wait_v1 == true,
            "The foreign handler yielded an unknown wait value.")
        local ticket = results[2].ticket
        local stop = os.clock() + 15
        while not ticket.ready do
            runtime.step_client()
            H.check(os.clock() <= stop, "The foreign handler ticket did not settle.")
        end
        results = table.pack(coroutine.resume(co))
    end
    if not results[1] then error(results[2], 0) end
    return table.unpack(results, 2, results.n)
end

local fast_job = invoke(function()
    return runtime.handlers.get_job({job_id = foreign_job}, nil)
end).job
H.check(fast_job and fast_job.job_id == baseline_job.job_id
    and fast_job.state == baseline_job.state and fast_job.project_id == baseline_job.project_id
    and fast_job.session_id == baseline_job.session_id,
    "The fast-mode get_job result differs from the degraded foreign read.")
local listed = invoke(function()
    return runtime.handlers.list_jobs({}, nil)
end).jobs
local found_job
for _, row in ipairs(listed) do
    if row.job_id == foreign_job then found_job = row end
    H.check(row.job_id ~= bad_job, "An unsafe foreign job entry was returned.")
end
H.check(found_job and found_job.state == baseline_job.state,
    "The fast-mode list_jobs result omitted the foreign job.")
local fast_script = invoke(function()
    return runtime.handlers.get_native_script({script_id = foreign_script}, nil)
end).script
H.check(fast_script and fast_script.script_id == baseline_script.script_id
    and fast_script.state == baseline_script.state
    and fast_script.project_id == baseline_script.project_id
    and fast_script.source_name == baseline_script.source_name,
    "The fast-mode get_native_script result differs from the degraded foreign read.")
local fast_scripts = invoke(function()
    return runtime.handlers.list_native_scripts({}, nil)
end).scripts
local found_script
for _, row in ipairs(fast_scripts) do
    if row.script_id == foreign_script then found_script = row end
end
H.check(found_script and found_script.state == baseline_script.state,
    "The fast-mode list_native_scripts result omitted the foreign script.")
local fast_callback = invoke(function()
    return local_store.read_private_record(foreign_callback_path, 128 * 1024)
end)
H.check(fast_callback and fast_callback.script_id == baseline_callback.script_id
    and #fast_callback.events == #baseline_callback.events
    and fast_callback.events[1].event == baseline_callback.events[1].event,
    "The fast-mode foreign callback read differs from the degraded journal.")
local fast_callback_inventory = invoke(function()
    return local_store.scoped_inventory(foreign_store.instances_directory .. "\\" .. foreign
        .. "\\callback-observations", 512)
end)
H.check(fast_callback_inventory == "readable"
    and baseline_callbacks == "readable",
    "The foreign callback inventory was unreadable.")
local fast_scripts_inventory = invoke(function()
    return local_store.scoped_inventory(foreign_store.instances_directory .. "\\" .. foreign
        .. "\\native-scripts", 512)
end)
H.check(fast_scripts_inventory == "readable" and baseline_scripts == "readable",
    "The foreign native-script inventory was unreadable.")
local instances = invoke(function() return local_store.instances(512) end)
local seen_foreign
for _, instance in ipairs(instances) do if instance == foreign then seen_foreign = true end end
H.check(seen_foreign, "The instances inventory omitted the foreign instance.")
local local_jobs_state = invoke(function()
    return local_store.scoped_inventory(local_store.directory .. "\\jobs", 512)
end)
H.check(local_jobs_state == "readable", "The unsafe foreign entry broke local job inventory.")

local function stop_helper()
    if client and client:attached() then
        pcall(function()
            local_store.heartbeat(true)
            client:drain_wait("shutdown", 6)
        end)
    end
    if client and client:attached() and client.ready and client.ready.helper then
        os.execute('taskkill /PID ' .. tostring(client.ready.helper.process_id) .. ' /F >NUL 2>NUL')
    end
end
stop_helper()
print("Windows foreign read-only fast-mode recovery contract passed")
