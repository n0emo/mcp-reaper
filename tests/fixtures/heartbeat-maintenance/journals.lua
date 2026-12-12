-- Emit the shipped Lua journals into a disposable spool. This is an offline
-- host fixture; the Rust test consumes the files using the compiled collector.
local repository, root, workspace, instance, session, project_id, epoch, mode = ...
local H = assert(loadfile(repository .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()
local host, state = fake.new()
_G.reaper = host
local json, check = H.json, H.check
local project = state.add_project(project_id, workspace .. "/project/input.rpp")
os.time = function() return assert(tonumber(epoch)) end
local function write(path, bytes)
    local file = assert(io.open(path, "wb"))
    assert(file:write(bytes))
    assert(file:close())
end
local function file_exists(path)
    local file = io.open(path, "rb")
    if not file then return false end
    file:close()
    return true
end
host.GetResourcePath = function() return workspace .. "/resources" end
host.RecursiveCreateDirectory = function(path)
    assert(os.execute("umask 077; mkdir -p -- '" .. path:gsub("'", "'\\''") .. "'"))
    return 1
end
local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(json, check, root, instance, session)
check(store.heartbeat(false), "failed to publish the real heartbeat")
local target = {instance_id = instance, project_id = project_id}
local context = {
    store = store, instance_id = instance, session_id = session, source_directory = H.bridge,
    check_target = function() end,
    target_project = function() return project end,
    selected = function(_, callback) return callback(project.pointer) end,
    diagnostic = tostring, project_if_open = function() return true end,
    project_by_id = function() return project end, new_id = function() return ("a"):rep(32) end,
}

if mode == "edit" then
    local common = H.common()
    local edit = assert(loadfile(H.bridge .. "mcp_reaper_edit_requests.lua"))(json, check, common, context)
    local outcome = edit.apply_edit_request({
        request_id = "MiXeD",
        expected_revision = common.project_revision(project.pointer),
        steps = json.array({{tool = "execute_lua", namespace = "execution_json", arguments = {source = "return true"}}}),
    }, target, function() return {status = "ok"} end)
    check(outcome.state == "completed", "the real edit journal did not complete")
elseif mode:match("^native") then
    local registered, exits = nil, {}
    host.AddRemoveReaScript = function(add, section_id, filename, commit)
        check(section_id == 0 and commit, "unexpected registration")
        if add then
            registered = filename
        elseif mode == "native-pending" then
            return 0
        else
            check(filename == registered, "unregistration does not match the wrapper")
            registered = nil
        end
        return 42001
    end
    host.ReverseNamedCommandLookup = function() return registered and "RS_FIXTURE" end
    host.NamedCommandLookup = function() return registered and 42001 or 0 end
    host.kbd_getTextFromCmd = function() return registered and "Fixture action" or "" end
    host.Main_OnCommand = function()
        local native = setmetatable({
            atexit = function(callback) exits[#exits + 1] = callback end,
            get_action_context = function() return false, registered, 0, 42001 end,
        }, {__index = host})
        local env = setmetatable({reaper = native}, {__index = _G})
        env._G = env
        env.loadfile = function(filename) return loadfile(filename, "t", env) end
        env.dofile = function(filename) return assert(env.loadfile(filename))() end
        assert(env.loadfile(registered))()
    end
    local wire = assert(loadfile(H.bridge .. "mcp_reaper_runtime_wire.lua"))(json, check)
    local native = assert(loadfile(H.bridge .. "mcp_reaper_native_scripts.lua"))(json, check, nil, context, wire)
    native.tick()
    local source = [[
        mcp.observe_callback("attached", {context_retained = true})
        reaper.atexit(function() mcp.observe_callback("detached", {detached = true}) end)
    ]]
    if mode == "native-large" then
        source = source .. [[
            local sample = ("x"):rep(512)
            for _ = 1, 21 do
                mcp.observe_callback("fixture", {error = sample, callback_arg = sample, failure = sample,
                    before = sample, after = sample, detached = sample, unchanged = sample})
            end
        ]]
    end
    local script = native.handlers.start_native_script({source = source}, target).script
    check(script.state == "running", "the real native wrapper did not acknowledge start")
    if mode ~= "native-active" then
        for _, fn in ipairs(exits) do fn() end
        state.time = 1
        native.tick()
        check((registered ~= nil) == (mode == "native-pending"), "unexpected wrapper cleanup state")
    end
elseif mode == "worker-retry" then
    local job_id = instance .. "-" .. ("c"):rep(32)
    local owner = {job_id = job_id, instance_id = instance, session_id = session, project_id = project_id}
    local directory = store.worker_directory(job_id)
    store.private_directory(store.artifact_workers_directory)
    store.private_directory(directory)
    check(store.publish_control(directory, "request.json", {protocol = 1, event = "capture", owner = owner}),
        "could not publish the real worker request")
    for name, bytes in pairs({["worker.exit"] = "0\n", ["worker.log"] = "known worker bytes\n", [".worker.lock"] = ""}) do
        check(store.publish_bytes(directory .. "/" .. name, bytes, 4096, true), "could not write " .. name)
    end
    local remove = os.remove
    os.remove = function(path)
        if path == directory .. "/worker.log" then return nil, "injected removal failure" end
        return remove(path)
    end
    local ok, reason = store.remove_worker_directory(job_id, owner)
    os.remove = remove
    check(not ok and reason == "injected removal failure" and file_exists(directory .. "/worker-cleanup.json"),
        "the real worker cleanup did not keep its retry receipt: " .. tostring(reason))
elseif mode:match("^render") then
    host.GetSetProjectInfo_String = function(_, key)
        return true, ({
            RENDER_FILE = workspace .. "/results", RENDER_PATTERN = "output",
            RENDER_TARGETS = workspace .. "/results/output.wav",
        })[key]
    end
    host.file_exists = file_exists
    host.GetExePath = function() return workspace end
    host.get_ini_file = function() return workspace .. "/reaper.ini" end
    host.genGuid = function() return "{ABCDEF12-ABCD-EF12-ABCD-EF1234567890}" end
    host.Main_SaveProjectEx = function(_, snapshot) write(snapshot, '\n  RENDER_FILE "output.wav"\n') end
    local token = "mcp-render-abcdef12abcdef12abcdef1234567890"
    local transaction = store.directory .. "/" .. token .. ".transaction"
    if mode == "render-prepared" then
        store.exclusive_directory = function() error("simulated stop before launch", 0) end
    end
    host.ExecProcess = function(command)
        if command:find("publisher.sh", 1, true) then
            write(transaction .. "/status", "version=2\ntoken=" .. token
                .. "\ninstance_id=" .. instance .. "\nsession_id=" .. session
                .. "\nproject_id=" .. project_id .. "\njob_id=" .. instance .. "-" .. ("b"):rep(32) .. "\nready\n")
        end
        return "fixture will run the generated script"
    end
    local runtime = {
        directory = store.directory, store = store, instance_id = instance, session_id = session,
        project_id = function() return project_id end,
        start_native_job = function(_, _, work)
            return coroutine.create(function()
                return work({
                    artifact_job = {record = {
                        job_id = instance .. "-" .. ("b"):rep(32), instance_id = instance,
                        session_id = session, project_id = project_id,
                    }},
                    finally = function() end, sleep = coroutine.yield, cancelled = function() return false end,
                })
            end)
        end,
    }
    local tools = assert(loadfile(H.bridge .. "mcp_reaper_render.lua"))(json, check, {
        check_revision = function() end, utf8_string = tostring,
    }, {absolute_path = function(path) return path end}, runtime)
    -- The Rust collector test launches the generated renderer after a
    -- separate compiled maintenance pass. Renderer settlement has its own
    -- bounded child watchdog in the test.
    -- This fixture only drives the renderer. The launcher suite separately
    -- exercises the verified package resolution and the real Rust publisher.
    local load_module = loadfile
    loadfile = function(path, ...)
        if path == H.bridge .. "mcp_reaper_render_publisher.lua" then
            return function() return "exit 1\\n" end
        end
        return load_module(path, ...)
    end
    local ok, problem = coroutine.resume(tools.start_render(project.pointer, {deadline_seconds = 20}))
    loadfile = load_module
    if mode == "render-prepared" then
        check(not ok and problem == "simulated stop before launch", tostring(problem))
    else
        check(ok, tostring(problem))
        -- This fixture exercises collection of the renderer's v2 owner
        -- records, without a real publication worker or unresolved staging.
        for _, name in ipairs({"request.json", "publisher.sh", "status", "renderer"}) do
            assert(os.remove(transaction .. "/" .. name))
        end
        assert(os.remove(transaction))
    end
else
    error("unknown fixture mode")
end
