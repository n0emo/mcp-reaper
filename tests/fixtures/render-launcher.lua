local root, workspace, platform, mode = ...
local sep = platform == "windows" and "\\" or "/"
-- Generate the Windows launcher even on Unix.
package.config = sep
local token = "mcp-render-" .. ("a"):rep(32)
local instance, session, project = ("1"):rep(32), ("2"):rep(32), ("3"):rep(32)
local id = instance .. "-" .. ("4"):rep(32)
local finalizer
local transaction = workspace .. "/spool/" .. token .. ".transaction"
local binding = ("version=2\ntoken=%s\ninstance_id=%s\nsession_id=%s\nproject_id=%s\njob_id=%s\n")
    :format(token, instance, session, project, id)
local function write(name, content)
    local file = assert(io.open(name, "wb"))
    assert(file:write(content))
    assert(file:close())
end
local store = assert(io.open(root .. "/bridge/" .. "mcp_reaper_runtime_store.lua", "rb"))
local version = assert(store:read("*a"):match('store%.bridge_version%s*=%s*"([^"]+)"'))
store:close()
local json = assert(loadfile(root .. "/bridge/mcp_reaper_json.lua"))()
local runtime = {
    directory = workspace .. "/spool", instance_id = instance, session_id = session,
    project_id = function() return project end,
    store = {
        bridge_version = version,
        windows = {
            command = function(script) return 'powershell -File "' .. script .. '"' end,
            launch = function(command) return reaper.ExecProcess(command, -1) end,
        },
        private_directory = function() end,
        exclusive_directory = function() return true end,
        job_path = function() return workspace .. "/spool/job.json" end,
        publish_private_record = function(name, record)
            write(name, json.encode(record))
            return true
        end,
    },
    start_native_job = function(pointer, options, run)
        return coroutine.create(function()
            return run({
                artifact_job = {record = {job_id = id, instance_id = instance, session_id = session, project_id = project}},
                sleep = coroutine.yield, cancelled = function() return false end,
                finally = function(callback) finalizer = callback end, log = function() end,
            })
        end)
    end,
}
local target = workspace .. "/results/output.wav"
reaper = {
    GetSetProjectInfo_String = function(_, key)
        return true, ({RENDER_FILE = workspace .. "/results", RENDER_PATTERN = "output",
            RENDER_TARGETS = target})[key]
    end,
    file_exists = function(name)
        local stream = io.open(name, "rb")
        if not stream then return false end
        stream:close()
        return true
    end,
    GetExePath = function() return workspace end,
    EnumProjects = function(i) if i == 0 then return project, workspace .. "/project/input.rpp" end end,
    get_ini_file = function() return workspace .. "/reaper.ini" end,
    GetResourcePath = function() return workspace .. "/resources" end,
    genGuid = function() return ("a"):rep(32) end,
    RecursiveCreateDirectory = function() return 1 end,
    Main_SaveProjectEx = function(_, snapshot) write(snapshot, '\n  RENDER_FILE "output.wav"\n') end,
    time_precise = os.clock,
    ExecProcess = function(command)
        if command:find("publisher.sh", 1, true) or command:find("publisher.ps1", 1, true) then
            write(transaction .. sep .. "status", binding .. "ready\n")
        end
        return "started"
    end,
}
local common = {check_revision = function() end, utf8_string = tostring,
    integer = function(n, min, max) return n >= min and n <= max and n % 1 == 0 end}
local tools = assert(loadfile(root .. "/bridge/mcp_reaper_render.lua"))(
    json, assert, common, {absolute_path = function(value) return value end}, runtime)
if platform == "windows" then
    local base = workspace .. "/spool/" .. token
    local tx = base .. ".transaction"
    local stage = workspace .. "/results/." .. token .. "/output.wav"
    local owner = {token = token, instance_id = instance, session_id = session, project_id = project, job_id = id}
    write(base .. ".ps1", common.render_worker_script(workspace .. "/reaper", workspace .. "/reaper.ini",
        workspace .. "/resources", base .. ".profile", workspace .. "/project/." .. token .. ".rpp",
        stage, target, base .. ".done", base .. ".cancel", base .. ".log", base .. ".lock", os.time() + 20, owner))
    -- Dummy-child launcher checks use their own staging layout; admission is checked separately.
    if mode == "launcher-only" then return end
    -- Verify Windows start_render admits the job and emits the reparse-safe publisher.
    local original_exists = reaper.file_exists
    reaper.file_exists = function(name)
        if name == workspace .. "\\reaper.exe" or name == workspace .. "/reaper.ini" then return true end
        return original_exists(name)
    end
    local original_open = io.open
    local opened = {}
    io.open = function(name, mode)
        local normalized = name:gsub("\\", "/")
        if mode and mode:find("w", 1, true) then opened[normalized] = true end
        return original_open(normalized, mode)
    end
    local worker = tools.start_render(project, {})
    assert(coroutine.resume(worker))
    io.open = original_open
    reaper.file_exists = original_exists
    local tx_key = tx:gsub("\\", "/")
    assert(opened[tx_key .. "/publisher.ps1"], "Windows start_render did not emit publisher.ps1")
    local pub = assert(original_open(tx_key .. "/publisher.ps1", "rb"))
    local pub_src = pub:read("*a")
    pub:close()
    assert(pub_src:find("McpWindowsRenderPublisher", 1, true), "Missing McpWindowsRenderPublisher in publisher.ps1")
    assert(pub_src:find("FILE_OPEN_REPARSE_POINT", 1, true), "Missing FILE_OPEN_REPARSE_POINT in publisher.ps1")
    return
end
local worker = tools.start_render(project, {})
assert(coroutine.resume(worker))
print("ready")
io.stdout:flush()
for command in io.lines() do
    if command == "step" then
        local ok, problem = coroutine.resume(worker)
        print(ok and coroutine.status(worker) or "error " .. tostring(problem))
    elseif command == "cleanup" then
        finalizer()
        print("cleanup")
    elseif command == "publisher-failed" then
        os.remove(transaction .. "/audio/output.wav")
        os.remove(transaction .. "/audio")
        write(transaction .. "/status", binding .. "failed\ncancelled")
        print("publisher-failed")
    else
        break
    end
    io.stdout:flush()
end
