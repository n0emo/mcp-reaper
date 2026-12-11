-- Native Windows regression: helper processes must have no visible console,
-- preserve output/exit status, and launch supervisors without waiting for exit.
local root = assert(os.getenv("MCP_REAPER_ROOT"))
local resource = assert(os.getenv("MCP_REAPER_WINDOWS_PROCESS_RESOURCE"))
local json = dofile(root .. "/bridge/mcp_reaper_json.lua")
local report = resource .. "/result.json"
local console_api = [=[
Add-Type -Name ConsoleWindow -Namespace McpTest -MemberDefinition '
    [DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);'
if ([McpTest.ConsoleWindow]::IsWindowVisible([McpTest.ConsoleWindow]::GetConsoleWindow())) {
    throw 'Helper allocated a visible console'
}
]=]
local function write(path, bytes)
    local file = assert(io.open(path, "wb"))
    assert(file:write(bytes))
    assert(file:close())
end
local function read(path)
    local file = io.open(path, "rb")
    if not file then return nil end
    local value = file:read("*a")
    file:close()
    return value
end
local function run()
    assert(reaper.GetResourcePath():lower() == resource:lower(), "wrong resource profile")
    for _, name in ipairs({"windows", "runtime_store", "bridge_fs", "analysis_worker", "artifacts", "render"}) do
        assert(loadfile(root .. "/bridge/mcp_reaper_" .. name .. ".lua"))
    end
    local win = dofile(root .. "/bridge/mcp_reaper_windows.lua")
    io.popen = function() error("Native helpers must not launch a cmd.exe pipe") end
    os.execute = function() error("Native helpers must not launch a visible shell") end

    local pipe = assert(win.capture("$ErrorActionPreference='Stop'\n" .. console_api .. [=[
$self = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $PID)
$parent = Get-Process -Id $self.ParentProcessId
if ($parent.ProcessName -ne 'reaper') { throw 'Unexpected shell parent' }
[Console]::Write("first`r`nsecond`r`ntail")
]=]))
    assert(pipe:read("*l") == "first")
    assert(pipe:read(3) == "sec")
    assert(pipe:read("*l") == "ond")
    assert(pipe:read("*a") == "tail")
    assert(pipe:read("*l") == nil)
    assert(pipe:close())
    pipe = assert(win.capture("[Console]::WriteLine('failure'); exit 7"))
    assert(pipe:lines()() == "failure")
    local ok, kind, status = pipe:close()
    assert(not ok and kind == "exit" and status == 7, "failed helper became success")
    assert(win.run(console_api .. "\n[IO.File]::WriteAllText(" .. win.literal(resource .. "/run.txt") .. ", 'ok')"))
    assert(read(resource .. "/run.txt") == "ok")
    assert(not win.run("throw 'expected failure'"))
    local digest = win.hash_file(resource .. "/run.txt")
    assert(digest == "2689367b205c16ce32ed4200942b8b8b1e262dfc70d9bc9fbc77c49699a4f1df", "unexpected digest: " .. tostring(digest))
    local native_exec = reaper.ExecProcess
    reaper.ExecProcess = function() return nil end
    assert(win.capture("throw 'must not run'") == nil, "failed launch retried through cmd.exe")
    reaper.ExecProcess = native_exec

    local child = resource .. "/detached.ps1"
    write(child, "param([string]$Expected)\n$ErrorActionPreference='Stop'\n"
        .. "if ($Expected -ne 'two words') { throw 'Lost child arguments' }\n" .. console_api .. "\n"
        .. "[IO.File]::WriteAllText(" .. win.literal(resource .. "/child-started") .. ", 'hidden')\n"
        .. "for ($i=0; $i -lt 100; $i++) { if ([IO.File]::Exists("
        .. win.literal(resource .. "/release-child") .. ")) { break }; Start-Sleep -Milliseconds 50 }\n"
        .. "[IO.File]::WriteAllText(" .. win.literal(resource .. "/child-finished") .. ", 'done')\n")
    assert(win.launch(win.command(child) .. ' "two words"'), "detached launch failed")
    assert(not read(resource .. "/child-finished"), "launcher waited for child exit")
    local deadline = reaper.time_precise() + 20
    while read(resource .. "/child-started") ~= "hidden" and reaper.time_precise() < deadline do end
    assert(read(resource .. "/child-started") == "hidden", "detached console check failed")
    write(resource .. "/release-child", "go")
    deadline = reaper.time_precise() + 10
    while read(resource .. "/child-finished") ~= "done" and reaper.time_precise() < deadline do end
    assert(read(resource .. "/child-finished") == "done", "detached child did not exit")
    return {ok=true, host=reaper.GetAppVersion(), hidden_capture=true, hidden_detached=true,
        output_and_failure_status=true, no_shell_retry=true}
end
reaper.defer(function()
    local ok, result = xpcall(run, debug.traceback)
    write(report, json.encode(ok and result or {ok=false, error=tostring(result)}))
    reaper.defer(function() reaper.Main_OnCommand(40004, 0) end)
end)
