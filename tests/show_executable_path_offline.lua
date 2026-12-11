-- Offline tests for bridge/mcp_reaper_show_executable_path.lua.
-- Run: lua5.4 tests/show_executable_path_offline.lua

local json = dofile("bridge/mcp_reaper_json.lua")
local mod = assert(loadfile("bridge/mcp_reaper_show_executable_path.lua"))({})

local function check(cond, msg)
    if not cond then error(msg or "assertion failed", 2) end
end

local function make_env(opts)
    local files = opts.files or {}
    local execs = opts.execs or {}
    return {
        script_dir = opts.script_dir,
        resource_dir = opts.resource_dir,
        windows = opts.windows or false,
        host_os = opts.host_os or "Linux",
        host_arch = opts.host_arch or "x86_64",
        processor_architecture = opts.processor_architecture,
        json = json,
        file_exists = function(path) return files[path] ~= nil end,
        read_file = function(path) return files[path] end,
        is_executable = function(path) return execs[path] == true end,
    }
end

-- 1. Installed POSIX layout with spaces + Unicode and reaper-package owner
do
    local resource = "/tmp/REAPER Profile — тест"
    local script_dir = resource .. "/Scripts/mcp-reaper/"
    local manifest_path = script_dir .. "artifact-worker.json"
    local exe_path = script_dir .. "bin/mcp-reaper"
    local manifest = json.encode({
        schema_version = 1,
        kind = "mcp-reaper-artifact-worker",
        worker_protocol = 1,
        bridge_version = "0.2.1",
        target = "x86_64-unknown-linux-gnu",
        path = "bin/mcp-reaper",
        owner = { kind = "reaper-package", name = "mcp-reaper" },
    })
    local res = mod.resolve(make_env({
        script_dir = script_dir,
        resource_dir = resource,
        files = { [manifest_path] = manifest, [exe_path] = "elf" },
        execs = { [exe_path] = true },
    }))
    check(res.ok, "expected ok: " .. tostring(res.error))
    check(res.executable == exe_path, "unexpected exe: " .. tostring(res.executable))
    check(res.installed == true, "expected installed=true")

    local cfg_no_env = mod.build_mcp_config(res.executable, nil, { json = json })
    local dec1 = json.decode(cfg_no_env)
    check(dec1.mcpServers.reaper.command == exe_path, "config command mismatch")
    check(dec1.mcpServers.reaper.env == nil, "unexpected env when bridge_dir nil")

    local custom_spool = "/tmp/custom spool — тест"
    local cfg_env = mod.build_mcp_config(res.executable, custom_spool, { json = json })
    local dec2 = json.decode(cfg_env)
    check(dec2.mcpServers.reaper.env.MCP_REAPER_BRIDGE_DIR == custom_spool, "custom spool mismatch")
end

-- 2. Installed Windows layout with spaces, Unicode, backslash escaping, and ARM64EC
do
    local resource = "C:\\Users\\Тест User\\AppData\\Roaming\\REAPER"
    local script_dir = resource .. "\\Scripts\\mcp-reaper\\"
    local manifest_path = script_dir .. "artifact-worker.json"
    local exe_path = script_dir .. "bin\\mcp-reaper.exe"
    local manifest = json.encode({
        schema_version = 1,
        kind = "mcp-reaper-artifact-worker",
        worker_protocol = 1,
        bridge_version = "0.2.1",
        target = "x86_64-pc-windows-msvc",
        path = "bin/mcp-reaper.exe",
        owner = { kind = "reaper-package", name = "mcp-reaper" },
    })
    local res = mod.resolve(make_env({
        script_dir = script_dir,
        resource_dir = resource,
        windows = true,
        processor_architecture = "AMD64",
        files = { [manifest_path] = manifest, [exe_path] = "pe" },
    }))
    check(res.ok, "expected Windows ok: " .. tostring(res.error))
    check(res.executable == exe_path, "unexpected Windows exe: " .. tostring(res.executable))

    local cfg = mod.build_mcp_config(res.executable, nil, { json = json })
    check(cfg:find("C:\\\\Users\\\\", 1, true) ~= nil, "expected escaped backslashes in JSON")
    check(json.decode(cfg).mcpServers.reaper.command == exe_path, "Windows JSON roundtrip failed")

    -- ARM64EC REAPER sets PROCESSOR_ARCHITECTURE=AMD64 with aarch64-pc-windows-msvc binary
    local arm_manifest = json.encode({
        schema_version = 1,
        kind = "mcp-reaper-artifact-worker",
        worker_protocol = 1,
        bridge_version = "0.2.1",
        target = "aarch64-pc-windows-msvc",
        path = "bin/mcp-reaper.exe",
        owner = { kind = "reaper-package", name = "mcp-reaper" },
    })
    local arm_res = mod.resolve(make_env({
        script_dir = script_dir,
        resource_dir = resource,
        windows = true,
        processor_architecture = "AMD64",
        files = { [manifest_path] = arm_manifest, [exe_path] = "pe" },
    }))
    check(arm_res.ok, "expected ARM64EC under AMD64 ok: " .. tostring(arm_res.error))

    -- Pure ARM64 must reject x86_64 binary
    local bad_arm = mod.resolve(make_env({
        script_dir = script_dir,
        resource_dir = resource,
        windows = true,
        processor_architecture = "ARM64",
        files = { [manifest_path] = manifest, [exe_path] = "pe" },
    }))
    check(not bad_arm.ok, "x86_64 manifest should fail on ARM64")
end

-- 3. Archive layout allowed outside resource, package-archive rejected in installed location
do
    local archive_dir = "/tmp/mcp-reaper-x86_64-apple-darwin/"
    local script_dir = archive_dir .. "bridge/"
    local manifest_path = archive_dir .. "artifact-worker.json"
    local exe_path = archive_dir .. "mcp-reaper"
    local manifest = json.encode({
        schema_version = 1,
        kind = "mcp-reaper-artifact-worker",
        worker_protocol = 1,
        bridge_version = "0.2.1",
        target = "x86_64-apple-darwin",
        path = "mcp-reaper",
        owner = { kind = "package-archive", name = "mcp-reaper" },
    })
    local ok_archive = mod.resolve(make_env({
        script_dir = script_dir,
        resource_dir = "/Users/test/Library/Application Support/REAPER",
        host_os = "Darwin",
        host_arch = "x86_64",
        files = { [manifest_path] = manifest, [exe_path] = "macho" },
        execs = { [exe_path] = true },
    }))
    check(ok_archive.ok and ok_archive.executable == exe_path, "archive layout failed: " .. tostring(ok_archive.error))

    local resource = "/tmp/reaper-res"
    local inst_script = resource .. "/Scripts/mcp-reaper/"
    local bad_inst = mod.resolve(make_env({
        script_dir = inst_script,
        resource_dir = resource,
        host_os = "Darwin",
        host_arch = "x86_64",
        files = { [inst_script .. "artifact-worker.json"] = manifest, [inst_script .. "mcp-reaper"] = "macho" },
        execs = { [inst_script .. "mcp-reaper"] = true },
    }))
    check(not bad_inst.ok, "package-archive must be rejected in installed layout")
end

-- 4. Negatives: missing binary, non-executable, wrong arch, traversal
do
    local resource = "/tmp/res"
    local script_dir = resource .. "/Scripts/mcp-reaper/"
    local manifest_path = script_dir .. "artifact-worker.json"
    local exe_path = script_dir .. "bin/mcp-reaper"
    local valid = json.encode({
        schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
        bridge_version = "0.2.1", target = "x86_64-unknown-linux-gnu", path = "bin/mcp-reaper",
        owner = { kind = "reaper-package", name = "mcp-reaper" },
    })

    -- Missing binary
    check(not mod.resolve(make_env({
        script_dir = script_dir, resource_dir = resource,
        files = { [manifest_path] = valid },
    })).ok, "missing binary must fail")

    -- Non-executable binary
    check(not mod.resolve(make_env({
        script_dir = script_dir, resource_dir = resource,
        files = { [manifest_path] = valid, [exe_path] = "elf" },
        execs = {},
    })).ok, "non-executable binary must fail")

    -- Wrong target arch
    local wrong_arch = json.encode({
        schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
        bridge_version = "0.2.1", target = "aarch64-unknown-linux-gnu", path = "bin/mcp-reaper",
        owner = { kind = "reaper-package", name = "mcp-reaper" },
    })
    check(not mod.resolve(make_env({
        script_dir = script_dir, resource_dir = resource,
        files = { [manifest_path] = wrong_arch, [exe_path] = "elf" },
        execs = { [exe_path] = true },
    })).ok, "wrong target arch must fail")

    -- Traversal
    local traversal = json.encode({
        schema_version = 1, kind = "mcp-reaper-artifact-worker", worker_protocol = 1,
        bridge_version = "0.2.1", target = "x86_64-unknown-linux-gnu", path = "../mcp-reaper",
        owner = { kind = "reaper-package", name = "mcp-reaper" },
    })
    check(not mod.resolve(make_env({
        script_dir = script_dir, resource_dir = resource,
        files = { [manifest_path] = traversal, [resource .. "/Scripts/mcp-reaper"] = "elf" },
        execs = { [resource .. "/Scripts/mcp-reaper"] = true },
    })).ok, "traversal path must fail")
end

-- 5. Base64 helper check
check(mod.base64_encode("foobar") == "Zm9vYmFy", "base64 ASCII failed")
check(mod.base64_encode("C:\\тест") == "Qzpc0YLQtdGB0YI=", "base64 UTF-8 failed")

print("show_executable_path offline tests passed")
