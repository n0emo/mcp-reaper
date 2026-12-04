local json, check, common = ...
local globals = _G
local max_source_bytes = 262144
local max_values_bytes = 262144
local max_depth = 12
local max_entries = 4096
local max_returns = 64
local max_log_bytes = 16384
local max_error_bytes = 8192
local max_label_bytes = 128
local null = assert(json.null, "The Lua executor requires JSON null support.")
local array_marker = {__metatable = "mcp.array"}
local get_actual_metatable = debug.getmetatable
local default_print = print
local permitted = {source = true, args = true, source_name = true, expected_revision = true,
    undo_label = true, instruction_limit = true}

local function valid_text(value, min_bytes, max_bytes)
    return type(value) == "string" and #value >= min_bytes and #value <= max_bytes and utf8.len(value)
end

local function validate_label(value, field)
    if value == nil then return end
    check(valid_text(value, 1, max_label_bytes) and not value:find("[%z\1-\31\127]"),
        field .. " must contain 1–128 UTF-8 bytes without control characters.")
end

local function import_arg(value, depth, lua_null)
    local kind = type(value)
    if rawequal(value, null) then return lua_null end
    if kind == "boolean" or common.finite(value) then return value end
    if kind == "string" then
        check(valid_text(value, 0, max_values_bytes), "Lua argument strings must contain at most 262144 UTF-8 bytes.")
        return value
    end
    local is_array = json.is_array(value)
    check(is_array or json.is_object(value), "Invalid JSON Lua argument.")
    check(depth < max_depth, "Lua arguments can nest at most 12 containers deep.")
    local imported, count = {}, 0
    for key, entry in pairs(value) do
        count = count + 1
        check(count <= max_entries, "Each Lua argument container can have at most 4096 entries.")
        imported[key] = import_arg(entry, depth + 1, lua_null)
    end
    return is_array and setmetatable(imported, array_marker) or imported
end

local function bounded_text(value, limit)
    -- Read only enough source to fill the limit, including a possible final UTF-8 character.
    local clean = common.utf8_string(value:sub(1, limit + 4))
    if #clean <= limit then return clean, #value > limit end
    local boundary = utf8.offset(clean, 0, limit + 1)
    return clean:sub(1, boundary - 1), true
end

local function diagnostic(problem)
    local kind = type(problem)
    if kind == "string" then return problem end
    if kind == "number" or kind == "boolean" or kind == "nil" then return "Lua error: " .. tostring(problem) end
    return "Lua raised an error object of type " .. kind .. "."
end

local function log_capture()
    local parts, size, truncated, active = {}, 0, false, true
    local function append(value)
        if truncated then return end
        local kept, clipped = bounded_text(value, max_log_bytes - size)
        parts[#parts + 1] = kept
        size = size + #kept
        truncated = clipped
    end
    local function print_to_log(...)
        if not active then return default_print(...) end
        for index = 1, select("#", ...) do
            if index > 1 then append("\t") end
            append(tostring((select(index, ...))))
        end
        append("\n")
    end
    local function finish()
        active = false
        return table.concat(parts), truncated
    end
    return print_to_log, finish
end

local function make_array(values)
    if values == nil then values = {} end
    check(type(values) == "table", "mcp.array expects a table.")
    if rawequal(get_actual_metatable(values), array_marker) then return values end
    return setmetatable(values, array_marker)
end

local function call_environment(args, capture_print, lua_null)
    local env = setmetatable({args = args, print = capture_print,
        mcp = {null = lua_null, array = make_array}}, {__index = globals})
    env._G = env
    env.load = function(source, name, mode, target)
        if target == nil then target = env end
        return load(source, name, mode, target)
    end
    env.loadfile = function(path, mode, target)
        if target == nil then target = env end
        return loadfile(path, mode, target)
    end
    env.dofile = function(path)
        local chunk, problem = loadfile(path, nil, env)
        if not chunk then error(problem, 2) end
        return chunk()
    end
    return env
end

local function convert_returns(returned, lua_null)
    check(returned.n <= max_returns, "Lua returned more than 64 values.")
    local values, visiting, bytes_left = json.array(), {}, max_values_bytes

    local function count_bytes(bytes)
        bytes_left = bytes_left - bytes
        check(bytes_left >= 0, "Encoded Lua return values exceed 262144 bytes.")
    end

    local function convert(value, depth)
        if value == nil or rawequal(value, lua_null) then
            count_bytes(4)
            return null
        end
        local kind = type(value)
        if kind == "boolean" then
            count_bytes(value and 4 or 5)
            return value
        end
        if kind == "number" then
            check(common.finite(value), "Lua return numbers must be finite.")
            count_bytes(1)
            return value
        end
        if kind == "string" then
            count_bytes(2 + #value)
            check(utf8.len(value), "Lua return strings and object keys must be valid UTF-8.")
            return value
        end
        check(kind == "table", "A Lua return value has unsupported type " .. kind .. ".")
        check(depth < max_depth, "Lua return values can nest at most 12 containers deep.")
        check(not visiting[value], "Lua return values contain a cycle.")
        visiting[value] = true
        count_bytes(2)
        local out, count, last = {}, 0, 0
        local is_array = rawequal(get_actual_metatable(value), array_marker)
        local is_object = false
        for key, entry in next, value do
            if count > 0 then count_bytes(1) end
            count = count + 1
            check(count <= max_entries, "Each Lua return container can have at most 4096 entries.")
            if type(key) == "string" then
                is_object = true
                check(not is_array, "Lua return tables cannot mix array and object keys.")
                convert(key, depth + 1)
                count_bytes(1)
            else
                is_array = true
                check(not is_object and common.integer(key, 1, max_entries),
                    "Lua return tables require either string keys or contiguous one-based integer keys.")
                last = math.max(last, key)
            end
            out[key] = convert(entry, depth + 1)
        end
        visiting[value] = nil
        if is_array then
            check(count == last, "Lua return arrays cannot be sparse. Use mcp.null for empty slots.")
            return json.array(out)
        end
        return out
    end

    count_bytes(2 + math.max(0, returned.n - 1))
    for index = 1, returned.n do values[index] = convert(returned[index], 0) end
    -- The traversal bounds allocation before encoding. The exact check includes string escapes and number formatting.
    check(#json.encode(values) <= max_values_bytes, "Encoded Lua return values exceed 262144 bytes.")
    return values
end

local enum_projects = reaper.EnumProjects
local get_master = reaper.GetMasterTrack
local get_track_guid = reaper.GetTrackGUID
local checkpoint_undo = reaper.Undo_OnStateChangeEx2
local begin_undo = reaper.Undo_BeginBlock2
local end_undo = reaper.Undo_EndBlock2
local get_hook = debug.gethook
local set_hook = debug.sethook
local running_thread = coroutine.running
local pack = table.pack

local function project_still_open(project, master_guid)
    local index = 0
    while true do
        local candidate = enum_projects(index)
        if not candidate then return false end
        if candidate == project then
            local master = get_master(candidate)
            return master and get_track_guid(master) == master_guid
        end
        index = index + 1
    end
end

local function result_revision()
    local ok, revision = pcall(function()
        local project = enum_projects(-1)
        if project then return common.project_revision(project) end
    end)
    if ok then return revision end
end

local function execute_lua(project, request)
    check(json.is_object(request), "Expected a Lua execution request object.")
    for key in pairs(request) do check(permitted[key], "Unknown Lua execution argument " .. key .. ".") end
    local source, args, label, limit = request.source, request.args, request.undo_label, request.instruction_limit
    check(valid_text(source, 1, max_source_bytes) and not source:find("\0", 1, true),
        "Lua source must contain 1–262144 UTF-8 bytes without NUL.")
    local lua_null = setmetatable({}, {__metatable = "mcp.null"})
    if args == nil then args = {} end
    args = import_arg(args, 0, lua_null)
    validate_label(request.source_name, "source_name")
    validate_label(label, "undo_label")
    check(limit == nil or common.integer(limit, 1000, 50000000),
        "instruction_limit must be an integer from 1000 through 50000000.")
    common.check_revision(project, request.expected_revision, false)

    local capture_print, finish_log = log_capture()
    local env = call_environment(args, capture_print, lua_null)
    local chunk, compile_error = load(source, "=" .. (request.source_name or "MCP execute_lua"), "t", env)
    if not chunk then
        return {status = "compile_error", started = false, values = json.array(), log = "", log_truncated = false,
            error = bounded_text(compile_error, max_error_bytes), revision = result_revision()}
    end

    local thread = running_thread()
    local previous_hook, previous_mask, previous_count = get_hook(thread)
    local can_restore_hook = previous_hook == nil or type(previous_hook) == "function"
    check(not limit or can_restore_hook, "Cannot install an instruction budget over a native debug hook.")
    local master_guid
    if label then
        master_guid = get_track_guid(get_master(project))
        checkpoint_undo(project, "Prior project changes", -1, -1)
        begin_undo(project)
    end

    local exhausted, returned = false, nil
    common.invalidate_revision()
    local ok, failure = pcall(function()
        if limit then
            set_hook(thread, function()
                exhausted = true
                set_hook(thread)
                error("Lua instruction limit exceeded.", 0)
            end, "", limit)
        end
        returned = pack(chunk())
    end)

    local cleanup_error
    if can_restore_hook then
        local restored, problem = pcall(set_hook, thread, previous_hook, previous_mask, previous_count)
        if not restored then cleanup_error = "Could not restore the Lua debug hook. " .. diagnostic(problem) end
    end
    if label then
        local ended, problem = pcall(function()
            if project_still_open(project, master_guid) then end_undo(project, label, -1) end
        end)
        if not ended then
            cleanup_error = (cleanup_error and cleanup_error .. "\n" or "") .. "Could not finish the undo block. " .. diagnostic(problem)
        end
    end

    local log, log_truncated = finish_log()
    local result = {status = "ok", started = true, values = json.array(), log = log, log_truncated = log_truncated,
        revision = result_revision()}
    if not ok or exhausted or cleanup_error then
        local message = not ok and diagnostic(failure) or (exhausted and "Lua instruction limit exceeded." or nil)
        if cleanup_error then message = (message and message .. "\n" or "") .. cleanup_error end
        result.status = "runtime_error"
        result.error = bounded_text(message, max_error_bytes)
    else
        local converted, values = pcall(convert_returns, returned, lua_null)
        if converted then
            result.values = values
        else
            result.status = "result_error"
            result.error = bounded_text(diagnostic(values), max_error_bytes)
        end
    end
    return result
end

return {execute_lua = execute_lua}
