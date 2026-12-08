-- Shared composition payload for RT-05. The exact same file is loaded by a
-- standalone ReaScript action, a managed native ReaScript, and (for the pure
-- data/cleanup portion) a cooperative Lua job. Launch wrappers only select the
-- output path and record cleanup; the payload digest therefore stays constant.

local function fail(message)
    error(message, 0)
end

local function escape(value)
    return '"' .. value:gsub('[%z\1-\31\\"]', function(byte)
        if byte == "\\" or byte == '"' then return "\\" .. byte end
        return string.format("\\u%04x", byte:byte())
    end) .. '"'
end

local function canonical(value)
    local kind = type(value)
    if kind == "nil" then return "null" end
    if kind == "boolean" then return value and "true" or "false" end
    if kind == "number" then
        if value ~= value or value == math.huge or value == -math.huge then
            fail("Canonical results cannot contain NaN or infinite values.")
        end
        if math.type(value) == "integer" then return tostring(value) end
        return (string.format("%.17g", value):gsub(",", "."))
    end
    if kind == "string" then
        if not utf8.len(value) then fail("Canonical text must be valid UTF-8.") end
        return escape(value)
    end
    if kind ~= "table" then fail("Unsupported canonical value type: " .. kind) end
    local count, sequence = 0, true
    for key in pairs(value) do
        count = count + 1
        if type(key) ~= "number" or key < 1 or key % 1 ~= 0 or key > #value then sequence = false end
    end
    if sequence and count == #value then
        local rows = {}
        for index = 1, #value do rows[index] = canonical(value[index]) end
        return "[" .. table.concat(rows, ",") .. "]"
    end
    local keys, rows = {}, {}
    for key in pairs(value) do
        if type(key) ~= "string" then fail("Canonical object keys must be strings.") end
        keys[#keys + 1] = key
    end
    table.sort(keys)
    for _, key in ipairs(keys) do rows[#rows + 1] = escape(key) .. ":" .. canonical(value[key]) end
    return "{" .. table.concat(rows, ",") .. "}"
end

local windows = package.config:sub(1, 1) == "\\"

local function replace_file(temporary, path)
    if os.rename(temporary, path) then return true end
    if not windows then return false end
    -- The Windows CRT rename refuses an existing destination. `move /Y` uses
    -- the same-volume MoveFileEx replacement, so readers never observe a
    -- missing or partially written journal.
    local function quote(value) return '"' .. value:gsub('"', '""') .. '"' end
    local ok = os.execute("cmd.exe /D /C move /Y " .. quote(temporary) .. " " .. quote(path) .. " >NUL")
    return ok == true or ok == 0
end

local function write(path, bytes)
    local file = assert(io.open(path .. ".tmp", "wb"))
    assert(file:write(bytes))
    assert(file:close())
    assert(replace_file(path .. ".tmp", path))
end

local function wire_integer(value)
    return {type = "integer", value = tostring(value)}
end

local function wire_string(value)
    return {type = "string", value = value}
end

local function graph(source)
    local alias = {type = "table", id = "graph", entries = {}}
    assert(source.self == source)
    alias.entries[1] = {key = wire_string("self"), value = {type = "ref", id = "graph"}}
    alias.entries[2] = {key = wire_string("bytes"), value = {type = "bytes", value = source.bytes:gsub(".", function(byte)
        return string.format("%02x", byte:byte())
    end)}}
    alias.entries[3] = {key = wire_string("note"), value = wire_string(source.note)}
    return alias
end

local api = _G.mcp
local output = (api and api.args and api.args[1]) or reaper.GetExtState("mcp-composition", "output")
if type(output) ~= "string" or output == "" then fail("The composition fixture requires an output path.") end
local mode = (api and api.args and api.args[2]) or reaper.GetExtState("mcp-composition", "mode")
if mode == "" then mode = "standalone" end
local lifecycle = (api and api.args and api.args[3]) or reaper.GetExtState("mcp-composition", "lifecycle")
local cooperative = api ~= nil and type(api.yield) == "function"
local track = lifecycle ~= "" and reaper.GetTrack(0, 0) or nil
local function effect(name)
    if track then reaper.GetSetMediaTrackInfo_String(track, "P_NAME", name, true) end
end
local function released()
    if lifecycle == "" then return true end
    local file = io.open(output .. ".release", "rb")
    if not file then return false end
    file:close()
    return true
end

local _, filename, section, command = reaper.get_action_context()
local source_path = debug.getinfo(1, "S").source:sub(2)
local previous_path = package.path
package.path = source_path:match("^(.*[/\\])") .. "?.lua;" .. previous_path
local loaded, module = pcall(require, "runtime-composition-module")
package.path = previous_path
assert(loaded, module)
local tuple, bytes, large, first, second = module()
assert(tuple.n == 3 and tuple[2] == nil and rawequal(first, second))
local payload = {
    action_context = {
        section_id = section or -1,
        command_positive = type(command) == "number" and command > 0,
        lua_source = type(filename) == "string" and filename:match("%.lua$") ~= nil,
    },
    data = {
        binary = {type = "bytes", value = bytes:gsub(".", function(byte) return string.format("%02x", byte:byte()) end)},
        tuple = {wire_integer(tuple[1]), {type = "nil"}, wire_integer(tuple[3])},
        above_2_53 = wire_integer(large),
        alias = graph(first),
    },
    startup = {
        app_version = reaper.GetAppVersion(),
        project_name = reaper.GetProjectName(0),
    },
    ui = {gfx_initialized = false, gfx_closed = false},
}

local observation = {
    mode = mode,
    action_section = section or -1,
    action_command = command or 0,
    action_filename = filename or "",
    action_command_positive = type(command) == "number" and command > 0,
    action_filename_lua = type(filename) == "string" and filename:match("%.lua$") ~= nil,
    gfx_started = false,
    gfx_closed = false,
    cleanup = "not_started",
}

local function publish(suffix)
    write(output .. suffix, canonical(payload))
    write(output .. suffix .. ".observation.json", canonical(observation))
end

local function cleanup()
    if observation.gfx_started and not observation.gfx_closed then
        gfx.quit()
        payload.ui.gfx_closed = true
        observation.gfx_closed = true
    end
    effect("Composition finalized")
    observation.cleanup = "observed"
    publish("")
    local file = io.open(output .. ".cleanup", "wb")
    if file then
        file:write("observed\n")
        file:close()
    end
end

if cooperative then
    -- Cooperative jobs share the bridge action context and cannot stand in for a
    -- native action identity or gfx lifecycle. Run only the pure-data/cleanup part.
    api.finally(cleanup)
    observation.cleanup = "registered"
    if lifecycle ~= "" then api.sleep(0) end
    effect("Composition running")
    publish(lifecycle == "" and "" or ".running")
    while not released() and not api.cancelled() do api.sleep(0.05) end
    return
end

local initialized = pcall(function()
    gfx.init("MCP composition fixture", 48, 48)
    gfx.set(1, 0, 0, 1)
    gfx.rect(0, 0, 16, 16)
    gfx.update()
end)
payload.ui.gfx_initialized = initialized
observation.gfx_started = initialized

local ticks = 0
reaper.atexit(cleanup)
if mode == "standalone" and reaper.set_action_options then reaper.set_action_options(6) end
local function loop()
    ticks = ticks + 1
    if mode == "standalone" and lifecycle == "cancel" then
        reaper.SetExtState("mcp-composition", "standalone-ticks", tostring(ticks), false)
    end
    if initialized then
        gfx.set(0, 1, 0, 1)
        gfx.rect(0, 0, 8 + ticks, 8 + ticks)
        gfx.update()
    end
    if ticks == 2 then
        effect("Composition running")
        if lifecycle ~= "" then publish(".running") end
    end
    if ticks >= 2 and released() then
        if initialized then gfx.quit() end
        payload.ui.gfx_closed = initialized
        observation.gfx_closed = initialized
        if lifecycle == "" then publish("") end
        return
    end
    reaper.defer(loop)
end
reaper.defer(loop)
