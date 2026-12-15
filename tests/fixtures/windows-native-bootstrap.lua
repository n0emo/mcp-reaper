-- Offline contract for Windows native bootstrap APIs (`MCPReaper_*`).
-- Simulates a Windows Lua host (`package.config` = "\") on any OS and verifies:
-- 1. All startup directory checks, identity queries, private publishes, and
--    hidden launches route through the native REAPER extension APIs with zero
--    PowerShell/shell calls.
-- 2. Native errors/rejections fail closed WITHOUT falling back to PowerShell.
-- 3. Embedded NUL bytes in `private_publish` and manual Lua-only installs
--    (no native extension APIs) still reach the PowerShell compatibility path.

local root = assert(os.getenv("MCP_REAPER_ROOT"), "MCP_REAPER_ROOT is required")
local spool = assert(os.getenv("MCP_REAPER_TEST_SPOOL"), "MCP_REAPER_TEST_SPOOL is required")
local H = assert(loadfile(root .. "/tests/fixtures/provider-contracts/harness.lua"))()
local fake = assert(loadfile(H.fixture .. "fake_reaper.lua"))()

local orig_pkg_config = package.config
local orig_io_popen = io.popen
local orig_os_execute = os.execute
local orig_os_getenv = os.getenv

local function restore_globals()
    package.config = orig_pkg_config
    io.popen = orig_io_popen
    os.execute = orig_os_execute
    os.getenv = orig_os_getenv
end

local function make_win_reaper(opts)
    opts = opts or {}
    local reaper = fake.new()
    local calls = {
        identity = {},
        ensure_dir = {},
        private_publish = {},
        launch_hidden = {},
        scoped_inventory = {},
        exec_process = {},
    }
    local exec_guard = function(command)
        calls.exec_process[#calls.exec_process + 1] = command
        if opts.forbid_shell then
            error("PowerShell ExecProcess must NOT be called when native APIs are active: " .. tostring(command), 0)
        end
        return "0\nok\n"
    end
    reaper.ExecProcess = exec_guard

    if opts.with_native ~= false then
        reaper.MCPReaper_ProcessIdentity = function(pid)
            calls.identity[#calls.identity + 1] = pid
            if opts.on_identity then return opts.on_identity(pid) end
            if pid == "self" then
                return true, "alive\t4242\t134410436408499281\twindows-creation-handle"
            elseif pid == "4242" then
                return true, "alive\t4242\t134410436408499281\twindows-creation-handle"
            elseif pid == "9999" then
                return false, "absent"
            else
                return false, "error\tOpenProcess denied or failed"
            end
        end
        reaper.MCPReaper_EnsurePrivateDir = function(path, win_root, exclusive)
            calls.ensure_dir[#calls.ensure_dir + 1] = {
                path = path, root = win_root, exclusive = exclusive,
            }
            if opts.on_ensure_dir then return opts.on_ensure_dir(path, win_root, exclusive) end
            return true, ""
        end
        reaper.MCPReaper_PrivatePublish = function(temp_path, dest_path, bytes)
            calls.private_publish[#calls.private_publish + 1] = {
                temp = temp_path, dest = dest_path, bytes = bytes,
            }
            if opts.on_private_publish then return opts.on_private_publish(temp_path, dest_path, bytes) end
            return true, ""
        end
        reaper.MCPReaper_LaunchHidden = function(app, cmd)
            calls.launch_hidden[#calls.launch_hidden + 1] = {app = app, cmd = cmd}
            if opts.on_launch_hidden then return opts.on_launch_hidden(app, cmd) end
            return true, ""
        end
        reaper.MCPReaper_ScopedInventory = function(win_root, relative, limit)
            calls.scoped_inventory[#calls.scoped_inventory + 1] = {
                root = win_root, relative = relative, limit = limit,
            }
            if opts.on_scoped_inventory then
                return opts.on_scoped_inventory(win_root, relative, limit)
            end
            return true, "absent"
        end
    end
    return reaper, calls
end

local function setup_win_env()
    package.config = "\\\n;\n?\n!\n-\n"
    io.popen = function(cmd)
        error("io.popen must NOT be called: " .. tostring(cmd), 0)
    end
    os.execute = function(cmd)
        error("os.execute must NOT be called: " .. tostring(cmd), 0)
    end
    os.getenv = function(key)
        if key == "TEMP" or key == "TMP" then return spool end
        if key == "SystemRoot" then return "C:\\Windows" end
        if key == "MCP_REAPER_STARTUP_TRACE" then return nil end
        return orig_os_getenv(key)
    end
end

local win_root = "C:\\Users\\fixture\\.mcp-reaper\\bridge"
local instance = ("1"):rep(32)
local session = ("2"):rep(32)

local ok, err = xpcall(function()
    H.case("native_store_startup_and_identity_make_zero_shell_calls", function()
        setup_win_env()
        local reaper, calls = make_win_reaper({forbid_shell = true})
        _G.reaper = reaper

        local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
            H.json, H.check, win_root, instance, session)

        H.check(#calls.exec_process == 0, "ExecProcess was called during store startup")
        H.check(#calls.ensure_dir >= 2, "expected EnsurePrivateDir calls for jobs and artifacts-v1")
        H.check(calls.ensure_dir[1].path == win_root .. "\\instances\\" .. instance .. "\\jobs",
            calls.ensure_dir[1].path)
        H.check(calls.ensure_dir[2].path == win_root .. "\\instances\\" .. instance .. "\\artifacts-v1",
            calls.ensure_dir[2].path)

        H.check(#calls.identity == 1 and calls.identity[1] == "self", "expected self identity lookup")
        H.check(store.process_id == "4242", tostring(store.process_id))
        H.check(store.process_start == "134410436408499281", tostring(store.process_start))
        H.check(store.process_start_kind == "windows-creation-handle", tostring(store.process_start_kind))

        local alive = store.process_identity("4242", "windows-creation-handle")
        H.check(alive.state == "alive" and alive.process_start == "134410436408499281", alive.state)

        local absent = store.process_identity("9999", "windows-creation-handle")
        H.check(absent.state == "absent", absent.state)

        local denied = store.process_identity("5555", "windows-creation-handle")
        H.check(denied.state == "error", denied.state)

        local inv_state, inv_entries = store.scoped_inventory(
            win_root .. "\\instances\\" .. instance .. "\\native-scripts", 64)
        H.check(inv_state == "absent" and next(inv_entries) == nil, tostring(inv_state))
        H.check(#calls.scoped_inventory == 1
            and calls.scoped_inventory[1].relative == "instances/" .. instance .. "/native-scripts",
            "expected native ScopedInventory call")

        H.check(store.process_alive({
            process_id = "9999",
            process_start = "134410436408499281",
            process_start_kind = "windows-creation-handle",
        }) == false, "absent PID should report dead")

        H.check(store.process_alive({
            process_id = "5555",
            process_start = "134410436408499281",
            process_start_kind = "windows-creation-handle",
        }) == nil, "denied/error PID should remain unknown")

        H.check(#calls.exec_process == 0, "unexpected PowerShell fallback during identity checks")
    end)

    H.case("native_failures_fail_closed_without_powershell_fallback", function()
        setup_win_env()
        local fail_dir = false
        local reaper, calls = make_win_reaper({
            forbid_shell = true,
            on_ensure_dir = function()
                if fail_dir then
                    return false, "The path grants access to an unexpected Windows principal."
                end
                return true, ""
            end,
            on_private_publish = function()
                return false, "native publish failed"
            end,
            on_launch_hidden = function()
                return false, "native launch failed"
            end,
        })
        _G.reaper = reaper

        local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
            H.json, H.check, win_root, instance, session)

        fail_dir = true
        local ok_dir, dir_err = pcall(store.private_directory, win_root .. "\\instances\\" .. instance .. "\\shared")
        H.check(not ok_dir and tostring(dir_err):find("unexpected Windows principal", 1, true) ~= nil,
            tostring(dir_err))
        H.check(not store.exclusive_directory(win_root .. "\\instances\\" .. instance .. "\\excl"),
            "exclusive directory should fail closed")

        local tmp = win_root .. "\\instances\\" .. instance .. "\\m.json.tmp"
        local dst = win_root .. "\\instances\\" .. instance .. "\\m.json"
        H.check(store.windows.private_publish(tmp, dst, "{\"ok\":true}") == false,
            "native private_publish failure must return false without PowerShell")
        H.check(#calls.private_publish == 1, "expected 1 native private_publish attempt")
        H.check(#calls.exec_process == 0, "private_publish failure fell back to PowerShell")

        local valid_cmd = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
            .. " -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File \"C:\\s.ps1\""
        H.check(store.windows.launch(valid_cmd) == nil,
            "native launch failure must return nil without PowerShell")
        H.check(#calls.launch_hidden == 1, "expected 1 native launch_hidden attempt")
        H.check(#calls.exec_process == 0, "launch_hidden failure fell back to PowerShell")

        -- Non-PowerShell or altered prefix must be rejected before calling native LaunchHidden.
        H.check(store.windows.launch("cmd.exe /c calc") == nil, "tampered launch command accepted")
        H.check(#calls.launch_hidden == 1, "tampered launch command reached native LaunchHidden")

        -- Native ScopedInventory errors must fail closed without falling back to PowerShell.
        reaper.MCPReaper_ScopedInventory = function()
            calls.scoped_inventory[#calls.scoped_inventory + 1] = {fail = true}
            return false, "The path grants access to an unexpected Windows principal."
        end
        local bad_inv_state = store.scoped_inventory(win_root .. "\\instances\\" .. instance .. "\\jobs", 16)
        H.check(bad_inv_state == "unreadable", tostring(bad_inv_state))
        H.check(#calls.exec_process == 0, "ScopedInventory security rejection fell back to PowerShell")
    end)

    H.case("native_publish_and_launch_happy_path_and_nul_fallback", function()
        setup_win_env()
        local reaper, calls = make_win_reaper({forbid_shell = false})
        _G.reaper = reaper

        local store = assert(loadfile(H.bridge .. "mcp_reaper_runtime_store.lua"))(
            H.json, H.check, win_root, instance, session)

        local tmp = win_root .. "\\instances\\" .. instance .. "\\m.json.tmp"
        local dst = win_root .. "\\instances\\" .. instance .. "\\m.json"
        H.check(store.windows.private_publish(tmp, dst, "{\"ok\":1}") == true,
            "native private_publish should succeed")
        H.check(#calls.private_publish == 1 and #calls.exec_process == 0,
            "expected native publish without PowerShell")

        local valid_cmd = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
            .. " -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File \"C:\\s.ps1\""
        H.check(store.windows.launch(valid_cmd) == "0\n", "native launch should return '0\\n'")
        H.check(#calls.launch_hidden == 1 and #calls.exec_process == 0,
            "expected native launch without PowerShell")

        -- Embedded NUL bytes cannot pass as C strings and fall back to PowerShell cleanly.
        H.check(store.windows.private_publish(tmp, dst, "a\0b") == true,
            "embedded NUL private_publish should fall back to PowerShell")
        H.check(#calls.private_publish == 1 and #calls.exec_process == 1,
            "expected PowerShell fallback for NUL payload")

        -- Native ScopedInventory parses readable entries without PowerShell, and
        -- ONLY falls back on buffer_too_small.
        reaper.MCPReaper_ScopedInventory = function()
            calls.scoped_inventory[#calls.scoped_inventory + 1] = {mode = "readable"}
            return true, "readable\n7265636f72642e6a736f6e file 42 1:2:3:1:0:42:4:5:6:7:8:9\n"
        end
        local state, entries = store.scoped_inventory(win_root .. "\\instances\\" .. instance .. "\\jobs", 16)
        H.check(state == "readable" and entries["record.json"] and entries["record.json"].size == 42,
            "native ScopedInventory should parse hex file entry")
        H.check(#calls.exec_process == 1, "readable native ScopedInventory spawned PowerShell")

        reaper.MCPReaper_ScopedInventory = function()
            calls.scoped_inventory[#calls.scoped_inventory + 1] = {mode = "buffer_too_small"}
            return false, "buffer_too_small"
        end
        local fallback_inv = store.scoped_inventory(win_root .. "\\instances\\" .. instance .. "\\jobs", 16)
        H.check(#calls.exec_process == 2, "expected PowerShell fallback on buffer_too_small")
        H.check(fallback_inv == "unreadable", tostring(fallback_inv))
    end)

    H.case("manual_lua_only_install_without_native_apis_uses_powershell_fallback", function()
        setup_win_env()
        local reaper, calls = make_win_reaper({with_native = false, forbid_shell = false})
        _G.reaper = reaper
        reaper.ExecProcess = function(command)
            calls.exec_process[#calls.exec_process + 1] = command
            return "0\nok\n"
        end

        local win = assert(loadfile(H.bridge .. "mcp_reaper_windows.lua"))()
        local valid_cmd = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
            .. " -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File \"C:\\s.ps1\""
        H.check(win.launch(valid_cmd) == "0\n", "manual Lua launch fallback failed")
        H.check(win.private_publish("C:\\a.tmp", "C:\\a.json", "{}") == true,
            "manual Lua private_publish fallback failed")
        H.check(#calls.exec_process == 2, "expected PowerShell ExecProcess calls without native APIs")
    end)
end, debug.traceback)

restore_globals()
if not ok then
    io.stderr:write(tostring(err) .. "\n")
    os.exit(1)
end
H.finish("windows-native-bootstrap")
