-- Resolve and display the active profile's verified mcp-reaper executable path
-- and ready-to-paste MCP server configuration.
--
-- When loaded with a table argument (for tests), returns the module helpers
-- without opening a dialog. When run directly by REAPER, opens the dialog.

local options = ...
local separator = package.config:sub(1, 1)
local windows = separator == "\\"

local function trimmed(path)
    if type(path) ~= "string" then return "" end
    local clean = path:gsub("[/\\]+$", "")
    if clean == "" and path ~= "" then return path:sub(1, 1) end
    return clean
end

local function script_directory_from_debug()
    local source = debug.getinfo(1, "S").source
    if type(source) ~= "string" then return nil end
    local directory = source:match("^@(.*[/\\])")
    return directory
end

local function ensure_trailing_separator(path, is_windows)
    if type(path) ~= "string" or path == "" then return nil end
    local tail = path:sub(-1)
    if tail ~= "/" and tail ~= "\\" then
        return path .. (is_windows and "\\" or "/")
    end
    return path
end

local function parent_directory(path, is_windows)
    local clean = trimmed(path)
    local parent = clean:match("^(.*)[/\\][^/\\]+$")
    if not parent or parent == "" then return nil end
    return ensure_trailing_separator(parent, is_windows)
end

local function join_native(base, relative, is_windows)
    local clean_base = trimmed(base)
    local clean_rel = relative:gsub("^[/\\]+", "")
    if is_windows then
        clean_rel = clean_rel:gsub("/", "\\")
        return clean_base .. "\\" .. clean_rel
    end
    if clean_base == "/" then
        return "/" .. clean_rel
    end
    return clean_base .. "/" .. clean_rel
end

local function quote_posix(value)
    return "'" .. value:gsub("'", "'\\''") .. "'"
end

local function default_file_exists(path)
    if reaper and type(reaper.file_exists) == "function" then
        local ok, present = pcall(reaper.file_exists, path)
        if ok then return present == true end
    end
    local handle = io.open(path, "rb")
    if handle then
        handle:close()
        return true
    end
    return false
end

local function read_bounded(path, limit)
    local handle, err = io.open(path, "rb")
    if not handle then return nil, err or ("Could not open " .. path) end
    local data = handle:read(limit + 1)
    handle:close()
    if not data then return nil, "Could not read " .. path end
    if #data > limit then return nil, path .. " exceeds the manifest size limit." end
    return data
end

local function run_trimmed(command)
    local pipe = io.popen(command, "r")
    if not pipe then return nil end
    local line = pipe:read("*l")
    pipe:close()
    if type(line) ~= "string" then return nil end
    return (line:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function default_is_executable(path)
    if windows then return true end
    local ok = os.execute("test -x " .. quote_posix(path) .. " >/dev/null 2>&1")
    return ok == true or ok == 0
end

local function valid_relative_executable(relative, is_windows)
    if type(relative) ~= "string" or #relative == 0 or #relative > 4096 then
        return false
    end
    if relative:sub(1, 1) == "/" or relative:find("\\", 1, true) or relative:find("[%z\r\n]") then
        return false
    end
    for part in relative:gmatch("[^/]+") do
        if part == "." or part == ".." then return false end
    end
    if relative:sub(-1) == "/" or relative:find("//", 1, true) then
        return false
    end
    if is_windows then
        return relative == "mcp-reaper.exe" or relative:match("/mcp%-reaper%.exe$") ~= nil
    end
    return relative == "mcp-reaper" or relative:match("/mcp%-reaper$") ~= nil
end

local function host_matches_target(target, env)
    if type(target) ~= "string" or target == "" then return false end
    local is_windows = env and env.windows
    if is_windows == nil then is_windows = windows end
    if is_windows then
        if not target:match("^[^-]+%-pc%-windows%-msvc$") then return false end
        local arch = env and env.processor_architecture or os.getenv("PROCESSOR_ARCHITECTURE") or ""
        arch = arch:upper()
        if arch == "ARM64" then
            return target == "aarch64-pc-windows-msvc"
        end
        if arch == "AMD64" or arch == "" then
            return target == "x86_64-pc-windows-msvc" or target == "aarch64-pc-windows-msvc"
        end
        return false
    end

    local os_name = env and env.host_os or run_trimmed("uname -s 2>/dev/null")
    local machine = env and env.host_arch or run_trimmed("uname -m 2>/dev/null")
    if not os_name or not machine then return false end

    local expected_arch
    if machine == "arm64" or machine == "aarch64" then
        expected_arch = "aarch64"
    elseif machine == "x86_64" or machine == "amd64" then
        expected_arch = "x86_64"
    else
        return false
    end

    if os_name == "Darwin" then
        return target == (expected_arch .. "-apple-darwin")
    elseif os_name == "Linux" then
        return target == (expected_arch .. "-unknown-linux-gnu")
    end
    return false
end

local function load_json(script_dir, env)
    if env and env.json then return env.json end
    local loader, err = loadfile(script_dir .. "mcp_reaper_json.lua")
    if not loader then
        error("Could not load mcp_reaper_json.lua: " .. tostring(err), 0)
    end
    return loader()
end

local function resolve(env)
    local is_windows = env and env.windows
    if is_windows == nil then is_windows = windows end

    local script_dir = ensure_trailing_separator((env and env.script_dir) or script_directory_from_debug(), is_windows)
    if not script_dir then
        return { ok = false, error = "Could not locate the mcp-reaper script directory." }
    end

    local ok_json, json = pcall(load_json, script_dir, env)
    if not ok_json then
        return { ok = false, error = tostring(json) }
    end

    local resource_dir = env and env.resource_dir
    if resource_dir == nil and reaper and type(reaper.GetResourcePath) == "function" then
        local ok_res, value = pcall(reaper.GetResourcePath)
        if ok_res and type(value) == "string" and value ~= "" then
            resource_dir = value
        end
    end

    local installed = false
    if type(resource_dir) == "string" and resource_dir ~= "" then
        local expected = trimmed(resource_dir):gsub("\\", "/") .. "/Scripts/mcp-reaper"
        local actual = trimmed(script_dir):gsub("\\", "/")
        if is_windows then
            installed = actual:lower() == expected:lower()
        else
            installed = actual == expected
        end
    end

    local file_exists = (env and env.file_exists) or default_file_exists
    local read_file = (env and env.read_file) or read_bounded
    local is_executable = (env and env.is_executable) or default_is_executable

    local candidates = { join_native(script_dir, "artifact-worker.json", is_windows) }
    if not installed then
        local parent = parent_directory(script_dir, is_windows)
        if parent then
            candidates[#candidates + 1] = join_native(parent, "artifact-worker.json", is_windows)
        end
    end

    local manifest_path
    for _, candidate in ipairs(candidates) do
        if file_exists(candidate) then
            manifest_path = candidate
            break
        end
    end
    if not manifest_path then
        return {
            ok = false,
            error = "No artifact-worker.json manifest was found for this REAPER profile. Reinstall mcp-reaper for this profile.",
        }
    end

    local raw, read_err = read_file(manifest_path, 16 * 1024)
    if not raw then
        return { ok = false, error = "Could not read manifest " .. manifest_path .. ": " .. tostring(read_err) }
    end

    local ok_decode, manifest = pcall(json.decode, raw)
    if not ok_decode or not json.is_object(manifest) then
        return { ok = false, error = "Invalid JSON in " .. manifest_path .. "." }
    end

    if manifest.schema_version ~= 1
        or manifest.kind ~= "mcp-reaper-artifact-worker"
        or manifest.worker_protocol ~= 1 then
        return { ok = false, error = "Unsupported manifest schema or protocol in " .. manifest_path .. "." }
    end

    if not valid_relative_executable(manifest.path, is_windows) then
        return { ok = false, error = "Manifest executable path is invalid or unsafe: " .. tostring(manifest.path) }
    end

    if not json.is_object(manifest.owner) then
        return { ok = false, error = "Manifest owner metadata is missing." }
    end
    local owner_kind = manifest.owner.kind
    if installed then
        if owner_kind == "reaper-package" then
            if manifest.owner.name ~= "mcp-reaper" then
                return { ok = false, error = "Manifest reaper-package owner name is invalid." }
            end
        elseif owner_kind ~= "mcp-reaper-install" then
            return { ok = false, error = "Installed profile manifest has unexpected owner kind: " .. tostring(owner_kind) }
        end
    else
        if owner_kind ~= "package-archive" or manifest.owner.name ~= "mcp-reaper" then
            return { ok = false, error = "Archive manifest has unexpected owner metadata." }
        end
    end

    if not host_matches_target(manifest.target, env) then
        return {
            ok = false,
            error = "Installed binary target (" .. tostring(manifest.target) .. ") does not match this host architecture.",
        }
    end

    local manifest_dir = parent_directory(manifest_path, is_windows)
    if not manifest_dir then
        return { ok = false, error = "Could not determine manifest directory." }
    end
    local executable_path = join_native(manifest_dir, manifest.path, is_windows)
    if not file_exists(executable_path) then
        return {
            ok = false,
            error = "The mcp-reaper executable is missing at: " .. executable_path,
        }
    end
    if not is_windows and not is_executable(executable_path) then
        return {
            ok = false,
            error = "The mcp-reaper executable lacks execute permission: " .. executable_path,
        }
    end

    return {
        ok = true,
        executable = executable_path,
        manifest = manifest_path,
        record = manifest,
        target = manifest.target,
        version = manifest.bridge_version,
        installed = installed,
    }
end

local function build_mcp_config(executable_path, bridge_dir, env)
    local script_dir = ensure_trailing_separator((env and env.script_dir) or script_directory_from_debug(), windows)
    local json = load_json(script_dir or "", env)
    local server = '{"command":' .. json.quote(executable_path)
    if type(bridge_dir) == "string" and bridge_dir ~= "" then
        server = server .. ',"env":{"MCP_REAPER_BRIDGE_DIR":' .. json.quote(bridge_dir) .. '}'
    end
    server = server .. '}'
    return '{"mcpServers":{"reaper":' .. server .. '}}'
end

local b64_alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
local function base64_encode(data)
    local out = {}
    local len = #data
    for i = 1, len, 3 do
        local a = data:byte(i)
        local b = (i + 1 <= len) and data:byte(i + 1) or 0
        local c = (i + 2 <= len) and data:byte(i + 2) or 0
        local n = (a << 16) | (b << 8) | c
        out[#out + 1] = b64_alphabet:sub(((n >> 18) & 63) + 1, ((n >> 18) & 63) + 1)
        out[#out + 1] = b64_alphabet:sub(((n >> 12) & 63) + 1, ((n >> 12) & 63) + 1)
        out[#out + 1] = (i + 1 <= len) and b64_alphabet:sub(((n >> 6) & 63) + 1, ((n >> 6) & 63) + 1) or "="
        out[#out + 1] = (i + 2 <= len) and b64_alphabet:sub((n & 63) + 1, (n & 63) + 1) or "="
    end
    return table.concat(out)
end

local function write_pipe(command, text)
    local pipe = io.popen(command, "w")
    if not pipe then return false end
    local wrote = pipe:write(text)
    local closed = pipe:close()
    return wrote ~= nil and (closed == true or closed == 0)
end

local function copy_to_clipboard(text)
    if reaper and type(reaper.CF_SetClipboard) == "function" then
        local ok = pcall(reaper.CF_SetClipboard, text)
        if ok then return true end
    end
    if windows then
        if reaper and type(reaper.ExecProcess) == "function" then
            local b64 = base64_encode(text)
            local cmd = 'powershell -NoProfile -NonInteractive -WindowStyle Hidden -Command '
                .. '"[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String(\''
                .. b64 .. '\')) | Set-Clipboard"'
            local ok, reply = pcall(reaper.ExecProcess, cmd, 5000)
            if ok and type(reply) == "string" and reply:match("^0\r?\n") ~= nil then
                return true
            end
        end
        return false
    end
    local os_name = run_trimmed("uname -s 2>/dev/null")
    if os_name == "Darwin" then
        return write_pipe("LC_ALL=UTF-8 /usr/bin/pbcopy >/dev/null 2>&1", text)
    end
    local wayland = os.getenv("WAYLAND_DISPLAY")
    if wayland and wayland ~= "" then
        local has_wl = os.execute("command -v wl-copy >/dev/null 2>&1")
        if (has_wl == true or has_wl == 0) and write_pipe("wl-copy >/dev/null 2>&1", text) then
            return true
        end
    end
    local display = os.getenv("DISPLAY")
    if display and display ~= "" then
        local has_xclip = os.execute("command -v xclip >/dev/null 2>&1")
        if (has_xclip == true or has_xclip == 0) and write_pipe("xclip -selection clipboard >/dev/null 2>&1", text) then
            return true
        end
        local has_xsel = os.execute("command -v xsel >/dev/null 2>&1")
        if (has_xsel == true or has_xsel == 0) and write_pipe("xsel --clipboard --input >/dev/null 2>&1", text) then
            return true
        end
    end
    return false
end

local function run()
    local result = resolve()
    if not result.ok then
        if reaper and type(reaper.MB) == "function" then
            reaper.MB(result.error, "MCP REAPER: Show executable path", 0)
        elseif reaper and type(reaper.ShowConsoleMsg) == "function" then
            reaper.ShowConsoleMsg("mcp-reaper: " .. result.error .. "\n")
        end
        return result
    end

    local mcp_json = build_mcp_config(result.executable, os.getenv("MCP_REAPER_BRIDGE_DIR"))
    local copied = copy_to_clipboard(result.executable)
    local title = copied
        and "MCP REAPER: Executable path (copied to clipboard)"
        or "MCP REAPER: Executable path"
    if reaper and type(reaper.GetUserInputs) == "function" then
        reaper.GetUserInputs(
            title,
            2,
            "Executable path,MCP server JSON,extrawidth=420,separator=\n",
            result.executable .. "\n" .. mcp_json
        )
    end
    result.mcp_config = mcp_json
    result.copied = copied
    return result
end

if type(options) == "table" then
    return {
        resolve = resolve,
        build_mcp_config = build_mcp_config,
        base64_encode = base64_encode,
        run = run,
    }
end

run()
