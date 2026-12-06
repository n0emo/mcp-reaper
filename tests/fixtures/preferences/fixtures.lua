-- Shared deterministic fixtures for scripts/test-preferences.py --offline.
-- Only the production preferences module may implement registry/codec/write rules.
local ROOT = (...)
local json = dofile(ROOT .. "/bridge/mcp_reaper_json.lua")
local M = {json = json}

local function check(condition, message)
    if not condition then error(message, 0) end
end
M.check = check

local common = {}
function common.finite(value)
    return type(value) == "number" and value == value and math.abs(value) < math.huge
end
function common.integer(value, minimum, maximum)
    return common.finite(value) and value % 1 == 0 and value >= minimum and value <= maximum
end
function common.utf8_string(value)
    local _, invalid = utf8.len(value)
    if not invalid then return value end
    local parts, cursor = {}, 1
    while invalid do
        parts[#parts + 1] = value:sub(cursor, invalid - 1) .. utf8.char(0xfffd)
        cursor = invalid + 1
        _, invalid = utf8.len(value, cursor)
    end
    parts[#parts + 1] = value:sub(cursor)
    return table.concat(parts)
end
M.common = common

local evidence_counter = 0
function M.evidence(tag)
    evidence_counter = evidence_counter + 1
    local seed = tostring(tag or "evidence") .. ":" .. evidence_counter
    local chunks = {}
    local value = 5381
    for index = 1, 32 do
        value = (value * 33 + seed:byte(((index - 1) % #seed) + 1)) % 4294967296
        chunks[index] = string.format("%08x", value)
    end
    return table.concat(chunks):sub(1, 64)
end

function M.modes(spec)
    local result = {}
    for _, mode in ipairs(spec or {}) do
        result[mode] = {
            evidence_ids = {M.evidence("mode-" .. mode)},
            activation = ({runtime = "unknown", persist = "restart_host"})[mode] or "unknown",
            durability = mode == "persist" and "restart_verified" or "not_requested",
        }
    end
    return result
end

function M.entry(spec)
    check(type(spec.key) == "string", "entry key required")
    local provider = spec.provider or "core"
    local backend
    local function setter(default)
        if spec.setter == nil then return default end
        if spec.setter == false then return json.null end
        return spec.setter
    end
    if provider == "sws" then
        backend = {
            provider = "sws",
            version = spec.version or "fixture",
            get = spec.get or "SNM_GetIntConfigVar",
            set = setter("SNM_SetIntConfigVar"),
            failure_sentinel = spec.failure_sentinel or "-101",
            global_only_evidence = {M.evidence("global-only")},
        }
        if spec.double then
            backend.get = "SNM_GetDoubleConfigVar"
            backend.set = setter("SNM_SetDoubleConfigVar")
            backend.failure_sentinel = spec.failure_sentinel or -1.5
        end
    else
        backend = {
            provider = "core",
            version = spec.version or "fixture",
            get = "get_config_var_string",
            set = setter("set_config_var_string"),
        }
    end
    return {
        key = spec.key,
        native_name = spec.native_name,
        label = spec.label or ("Fixture " .. spec.key),
        scope = "application",
        scope_evidence_ids = {M.evidence("scope")},
        read_evidence_ids = {M.evidence("read")},
        read_source = spec.read_source or "memory",
        type_spec = spec.type_spec,
        backend = backend,
        write_modes = M.modes(spec.modes or {"runtime"}),
    }
end

function M.registry(profile_id, inventory_revision, entries, revision)
    return {
        schema_version = 1,
        profile_id = profile_id,
        inventory_revision = inventory_revision,
        registry_revision = revision or "fixture-registry-1",
        entries = entries,
    }
end

function M.array(values)
    return json.array(values or {})
end

function M.env(opts)
    opts = opts or {}
    local backend = opts.backend
    local sequence = 0
    local env = {
        json = json,
        check = check,
        common = common,
        instance_id = opts.instance_id or "fixture-instance-a",
        session_id = opts.session_id or "fixture-session-a",
        new_id = opts.new_id or function()
            sequence = sequence + 1
            return "fixture-token-" .. sequence
        end,
        host = {
            ini_path = opts.ini_path or (backend and backend.ini_path) or "/tmp/disposable/./reaper.ini",
            profile_id = opts.profile_id or (backend and backend.profile_id) or "fixture-profile",
            inventory_revision = opts.inventory_revision or (backend and backend.inventory_revision)
                or "fixture-inventory-1",
        },
        registry = opts.registry,
        known_registry = opts.known_registry,
        backend = backend,
        native = backend,
    }
    env.counter = function() return sequence end
    return env
end

-- A compact, schema-valid registry containing one read-only key and every
-- codec/backend shape the offline runner needs. Tests select subsets by name.
function M.default_entries()
    return {
        M.entry({key = "fixture.boolean", native_name = "TEST_ONLY_bool",
            type_spec = {type = "boolean", false_text = "0", true_text = "1"},
            modes = {"runtime", "persist"}}),
        M.entry({key = "fixture.integer", native_name = "TEST_ONLY_integer",
            type_spec = {type = "integer", minimum = "-9223372036854775808", maximum = "9223372036854775807"},
            modes = {"runtime", "persist"}}),
        M.entry({key = "fixture.number", native_name = "TEST_ONLY_float",
            type_spec = {type = "number", minimum = -1.0e308, maximum = 1.0e308},
            modes = {"runtime", "persist"}}),
        M.entry({key = "fixture.string", native_name = "TEST_ONLY_text",
            type_spec = {type = "string", max_bytes = 16, allow_empty = true},
            modes = {"runtime", "persist"}}),
        M.entry({key = "fixture.enum", native_name = "TEST_ONLY_enum",
            type_spec = {type = "enum", choices = {
                {value = "alpha", host_text = "A"},
                {value = "beta", host_text = ""},
                {value = "gamma", host_text = "Γ"},
            }}, modes = {"runtime", "persist"}}),
        M.entry({key = "fixture.bit64", native_name = "TEST_ONLY_word",
            type_spec = {type = "bit_flag", width = 64, mask = "9223372036854775808", native_signed = false},
            modes = {"runtime", "persist"}}),
        M.entry({key = "fixture.signedbit64", native_name = "TEST_ONLY_signedword",
            type_spec = {type = "bit_flag", width = 64, mask = "9223372036854775808", native_signed = true},
            modes = {"runtime", "persist"}}),
        M.entry({key = "fixture.readonly", native_name = "TEST_ONLY_readonly",
            type_spec = {type = "integer", minimum = "0", maximum = "255"},
            setter = false, modes = {}}),
    }
end

return M
