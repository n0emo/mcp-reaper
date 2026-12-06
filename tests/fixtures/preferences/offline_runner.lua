-- Offline conformance runner for bridge/mcp_reaper_preferences.lua.
-- Usage: lua offline_runner.lua <repo-root> <module-path>
-- Prints one JSON document describing every case. The Python driver validates
-- the process and turns failures into a non-zero exit status.
local ROOT, MODULE_PATH = ...
assert(ROOT and MODULE_PATH, "runner requires repository root and module path")
local HERE = debug.getinfo(1, "S").source:match("^@(.*[/\\])") or "./"

local json = dofile(ROOT .. "/bridge/mcp_reaper_json.lua")
local fixtures = assert(loadfile(HERE .. "fixtures.lua"))(ROOT)
local fake = dofile(HERE .. "fake_backend.lua")
local check = fixtures.check

local NATIVE_LEAK = 0
-- Production code that ignores the injected backend must not accidentally pass.
_G.reaper = {
    get_ini_file = function() NATIVE_LEAK = NATIVE_LEAK + 1; return "/native/./reaper.ini" end,
    get_config_var_string = function(name) NATIVE_LEAK = NATIVE_LEAK + 1; return true, "7" end,
    set_config_var_string = function(name, value, mode) NATIVE_LEAK = NATIVE_LEAK + 1; return 1 end,
}

local function is_sequence(value)
    if type(value) ~= "table" then return false end
    local count = 0
    for key in pairs(value) do
        if type(key) ~= "number" or key % 1 ~= 0 or key < 1 then return false end
        count = count + 1
    end
    if count == 0 then return true end
    for index = 1, count do
        if value[index] == nil then return false end
    end
    return true
end

local function export(value)
    if value == json.null then return json.null end
    local kind = type(value)
    if kind ~= "table" then return value end
    if is_sequence(value) then
        local rows = json.array()
        for index = 1, #value do rows[index] = export(value[index]) end
        return rows
    end
    local result = {}
    for key, item in pairs(value) do result[key] = export(item) end
    return result
end

local function encode(value)
    local ok, text = pcall(function() return json.encode(export(value)) end)
    if ok then return text end
    return tostring(value)
end

local function same(left, right)
    if left == right then return true end
    if type(left) ~= "table" or type(right) ~= "table" then return false end
    for key, value in pairs(left) do
        if not same(value, right[key]) then return false end
    end
    for key in pairs(right) do
        if left[key] == nil then return false end
    end
    return true
end

local function contains(list, wanted)
    if type(list) ~= "table" then return false end
    for _, value in ipairs(list) do if value == wanted then return true end end
    return false
end

local function fail(message)
    error(message, 0)
end

local function eq(actual, expected, label)
    if not same(actual, expected) then
        fail((label or "value") .. ": expected " .. encode(expected) .. ", got " .. encode(actual))
    end
end

local function truthy(value, label)
    if not value then fail(label or "expected truthy value") end
end

local function falsy(value, label)
    if value then fail(label or "expected falsy value") end
end

local function length(value, expected, label)
    if #value ~= expected then
        fail((label or "length") .. ": expected " .. expected .. ", got " .. #value .. " in " .. encode(value))
    end
end

local function fields(result, expected, label)
    for key, value in pairs(expected) do
        if not same(result[key], value) then
            fail((label or "result") .. "." .. key .. ": expected " .. encode(value)
                .. ", got " .. encode(result[key]))
        end
    end
end

local function rejected(result, code, label)
    eq(result.status, "rejected", (label or "result") .. ".status")
    truthy(result.error, (label or "result") .. ".error")
    if code then eq(result.error.code, code, (label or "result") .. ".error.code") end
    truthy(type(result.error.message) == "string" and #result.error.message > 0,
        (label or "result") .. ".error.message")
end

local function error_one_of(result, codes, label)
    truthy(result.error, (label or "result") .. ".error")
    if not contains(codes, result.error.code) then
        fail((label or "result") .. ".error.code: expected one of " .. encode(codes)
            .. ", got " .. encode(result.error.code))
    end
end

local function call(instance, name, args, target)
    local handler = instance.handlers and instance.handlers[name] or instance[name]
    if type(handler) ~= "function" then
        fail("production module does not expose handler " .. name)
    end
    return pcall(handler, args, target)
end

local function ok_call(instance, name, args, target)
    local ok, result = call(instance, name, args, target)
    if not ok then fail(name .. " raised: " .. tostring(result)) end
    return result
end

local function target(env, extra)
    local value = {instance_id = env.instance_id}
    for key, item in pairs(extra or {}) do value[key] = item end
    return value
end

local function get(instance, env, key, target_value)
    return ok_call(instance, "get_preference", {key = key}, target_value or target(env))
end

local function set(instance, env, args, target_value)
    args.target = nil
    return ok_call(instance, "set_preference", args, target_value or target(env))
end

local function list(instance, env, args, target_value)
    return ok_call(instance, "list_preferences", args or {}, target_value or target(env))
end

local CONSTRUCTION_SEQUENCE = 0
local function new_id_generator(prefix)
    CONSTRUCTION_SEQUENCE = CONSTRUCTION_SEQUENCE + 1
    local count = 0
    local stem = (prefix or "fixture-instance") .. "-" .. CONSTRUCTION_SEQUENCE
    return function()
        count = count + 1
        return stem .. "-revision-" .. count
    end
end

local function make_env(opts)
    opts = opts or {}
    local backend = opts.backend or fake.new({
        values = opts.values or {
            TEST_ONLY_bool = "0",
            TEST_ONLY_integer = "42",
            TEST_ONLY_float = "1.5",
            TEST_ONLY_text = "text",
            TEST_ONLY_enum = "A",
            TEST_ONLY_word = "1",
            TEST_ONLY_signedword = "1",
            TEST_ONLY_readonly = "7",
            TEST_ONLY_sws = "5",
        },
        missing = opts.missing,
        scopes = opts.scopes,
        set_codes = opts.set_codes,
        set_mutates = opts.set_mutates,
        get_sequences = opts.get_sequences,
        get_throws = opts.get_throws,
        set_throws = opts.set_throws,
        sws_get_throws = opts.sws_get_throws,
        sws_set_throws = opts.sws_set_throws,
        sws = opts.sws or {ints = {TEST_ONLY_sws = 5}},
        projects = opts.projects,
        active_project = opts.active_project,
        project_values = opts.project_values,
        get_hook = opts.get_hook,
        set_hook = opts.set_hook,
        versions = opts.versions,
        provider_version = opts.provider_version,
        available = opts.available,
    })
    local entries = opts.entries or fixtures.default_entries()
    local registry = opts.registry or fixtures.registry(
        opts.profile_id or backend.profile_id,
        opts.inventory_revision or backend.inventory_revision,
        entries,
        opts.registry_revision or "fixture-registry-1")
    local env = fixtures.env({
        backend = backend,
        registry = registry,
        known_registry = opts.known_registry,
        instance_id = opts.instance_id or "fixture-instance-a",
        session_id = opts.session_id or "fixture-session-a",
        profile_id = opts.profile_id or backend.profile_id,
        inventory_revision = opts.inventory_revision or backend.inventory_revision,
        ini_path = opts.ini_path or backend.ini_path,
        new_id = opts.new_id or new_id_generator(opts.instance_id or "fixture-instance-a"),
    })
    env.context = env
    env.environment = env
    return env, backend, registry
end

local function surface(instance)
    if type(instance) ~= "table" then return nil end
    local handlers = instance.handlers or instance
    if type(handlers.list_preferences) == "function"
        and type(handlers.get_preference) == "function"
        and type(handlers.set_preference) == "function" then
        return instance
    end
    return nil
end

local function injection_probe(construct)
    local backend = fake.new({values = {TEST_INJECTION = "7"}})
    local registry = fixtures.registry("probe-profile", "probe-inventory", {
        fixtures.entry({key = "probe.injection", native_name = "TEST_INJECTION",
            type_spec = {type = "integer", minimum = "0", maximum = "9"}}),
    })
    local env, _ = make_env({backend = backend, registry = registry,
        instance_id = "probe-instance", session_id = "probe-session",
        profile_id = "probe-profile", inventory_revision = "probe-inventory"})
    local ok, instance = pcall(construct, env)
    if not ok or not surface(instance) then return false, ok and "no handler surface" or tostring(instance) end
    local called = pcall(function()
        local result = surface(instance).handlers and
            surface(instance).handlers.get_preference({key = "probe.injection"},
                {instance_id = "probe-instance"})
            or surface(instance).get_preference({key = "probe.injection"},
                {instance_id = "probe-instance"})
        assert(result.status == "ok", "probe read rejected: " .. encode(result))
        assert(result.observation.value.value == "7", "probe value mismatch: " .. encode(result))
    end)
    if not called then return false, "probe read failed" end
    if #backend.calls.get == 0 then return false, "backend injection was ignored" end
    if backend.calls.get[1].name ~= "TEST_INJECTION" then
        return false, "backend injection read the wrong native name"
    end
    if NATIVE_LEAK ~= 0 then return false, "production code read the global native stub" end
    return true, nil
end

local function load_module()
    local chunk, problem = loadfile(MODULE_PATH)
    if not chunk then return nil, "cannot load module: " .. tostring(problem) end
    local loaded_ok, module = pcall(chunk)
    if not loaded_ok then return nil, "module load raised: " .. tostring(module) end
    local attempts = {}
    if type(module) == "table" and type(module.new) == "function" then
        attempts[#attempts + 1] = {name = "module.new(environment)", fn = function(env) return module.new(env) end}
        attempts[#attempts + 1] = {name = "module.new(json,check,common,environment)", fn = function(env)
            return module.new(env.json, env.check, env.common, env)
        end}
        attempts[#attempts + 1] = {name = "module.new(json,check,common,host,backend,registry)",
            fn = function(env)
                return module.new(env.json, env.check, env.common, env.host, env.backend, env.registry)
            end}
    elseif type(module) == "function" then
        attempts[#attempts + 1] = {name = "module(environment)", fn = function(env) return module(env) end}
        attempts[#attempts + 1] = {name = "module(json,check,common,environment)", fn = function(env)
            return module(env.json, env.check, env.common, env)
        end}
    elseif type(module) == "table" and surface(module) then
        return nil, "module does not expose a constructor; see tests/fixtures/preferences/INJECTION-API.md"
    else
        return nil, "module did not return a table or constructor"
    end
    local problems = {}
    for _, attempt in ipairs(attempts) do
        local ok, accepted, detail = injection_probe(attempt.fn)
        if ok then
            return function(env)
                local built = attempt.fn(env)
                local normalized = surface(built)
                if not normalized then fail("constructor returned no handler surface") end
                return built
            end, nil
        end
        problems[#problems + 1] = attempt.name .. ": " .. tostring(detail)
    end
    -- Repeat once for the most informative constructor error.
    local ok, instance = pcall(attempts[1].fn, make_env())
    if not ok then problems[#problems + 1] = "constructor error: " .. tostring(instance) end
    return nil, "could not instantiate production module: " .. table.concat(problems, "; ")
end

local construct, load_problem = load_module()
if not construct then
    io.write(json.encode({
        ok = false,
        error = load_problem,
        cases = json.array({}),
    }), "\n")
    os.exit(2)
end

local tests = {}
local function test(name, fn)
    tests[#tests + 1] = {name = name, fn = fn}
end

local no_set, one_set

local function build(opts)
    local env, backend, registry = make_env(opts)
    local instance = construct(env)
    return instance, env, backend, registry
end

-- A malformed registry may be rejected either while constructing the module or
-- while selecting entries. Both are fail-closed; neither may reach a setter.
local function registry_rejected(opts, label)
    local env, backend = make_env(opts)
    local ok, instance = pcall(construct, env)
    if not ok then
        no_set(backend, label)
        return
    end
    local listed_ok, result = call(instance, "list_preferences", {}, target(env))
    if not listed_ok then
        no_set(backend, label)
        return
    end
    rejected(result, nil, label)
    no_set(backend, label)
end

-- Target/envelope failures may surface as typed rejections or as the existing
-- bridge transport error. Both must leave the native backend untouched.
local function rejected_or_raised(ok, result, label, code)
    if not ok then return end
    rejected(result, code or nil, label)
end

local function standard(opts)
    opts = opts or {}
    return build(opts)
end

no_set = function(backend, label)
    if #backend.calls.set ~= 0 then
        fail((label or "setter") .. " called " .. #backend.calls.set .. " time(s): "
            .. encode(backend.calls.set))
    end
    if #backend.calls.sws_set ~= 0 then
        fail((label or "SWS setter") .. " called " .. #backend.calls.sws_set .. " time(s)")
    end
end

one_set = function(backend, expected, label)
    length(backend.calls.set, 1, label or "setter count")
    fields(backend.calls.set[1], expected, label or "setter")
end

local function get_call_count(backend)
    return #backend.calls.get
end

-- ---------------------------------------------------------------------------
-- Registry and reads (PREF-01)
-- ---------------------------------------------------------------------------

test("injection_uses_the_fake_backend", function()
    local instance, env, backend = standard()
    local result = get(instance, env, "fixture.integer")
    eq(result.status, "ok", "status")
    eq(result.observation.value, {type = "integer", value = "42"}, "typed value")
    truthy(#backend.calls.get > 0, "fake getter must be called")
    eq(backend.calls.get[1].name, "TEST_ONLY_integer", "native name")
    eq(NATIVE_LEAK, 0, "native stub leak")
end)

test("shipped_registry_stays_empty_without_independent_evidence", function()
    local env = fixtures.env({backend = fake.new({values = {TEST_ONLY_bool = "0"}})})
    local instance = construct(env)
    local result = list(instance, env, {})
    eq(result.status, "ok")
    eq(result.total, 0)
    length(result.entries, 0)
    local read = get(instance, env, "fixture.boolean")
    rejected(read, "unknown_key", "the shipped registry does not contain fixture keys")
end)

test("empty_registry_lists_an_empty_page", function()
    local instance, env = build({registry = fixtures.registry("fixture-profile", "fixture-inventory-1", {}, "empty")})
    local result = list(instance, env, {})
    eq(result.status, "ok")
    eq(result.total, 0)
    length(result.entries, 0)
    eq(result.offset, 0)
    eq(result.next_offset, json.null)
    eq(result.inventory_revision, "fixture-inventory-1")
    fields(result.scope, {instance_id = env.instance_id, session_id = env.session_id,
        profile_id = "fixture-profile", registry_revision = result.scope.registry_revision})
end)

test("listing_is_sorted_and_filters_ascii_case_insensitively", function()
    local entries = {
        fixtures.entry({key = "k.zeta", native_name = "TEST_ONLY_k_zeta", label = "Zeta",
            type_spec = {type = "integer", minimum = "0", maximum = "10"}}),
        fixtures.entry({key = "k.alpha", native_name = "TEST_ONLY_k_alpha", label = "Alpha",
            type_spec = {type = "integer", minimum = "0", maximum = "10"}}),
        fixtures.entry({key = "k.beta", native_name = "TEST_ONLY_k_beta", label = "Béta",
            type_spec = {type = "integer", minimum = "0", maximum = "10"}}),
        fixtures.entry({key = "k.gamma", native_name = "TEST_ONLY_k_gamma", label = "Gamma São",
            type_spec = {type = "integer", minimum = "0", maximum = "10"}}),
    }
    local instance, env = build({entries = entries})
    local result = list(instance, env, {})
    eq({result.entries[1].key, result.entries[2].key, result.entries[3].key, result.entries[4].key},
        {"k.alpha", "k.beta", "k.gamma", "k.zeta"})
    eq(result.total, 4)
    local by_key = list(instance, env, {query = "K.ALP"})
    eq(by_key.total, 1)
    eq(by_key.entries[1].key, "k.alpha")
    local by_label = list(instance, env, {query = "Bét"})
    eq(by_label.total, 1, "non-ASCII bytes must match exactly")
    eq(by_label.entries[1].key, "k.beta")
    local no_label = list(instance, env, {query = "BÉT"})
    eq(no_label.total, 0, "ASCII case folding must not alter non-ASCII")
    local by_non_ascii = list(instance, env, {query = "São"})
    eq(by_non_ascii.total, 1)
    eq(by_non_ascii.entries[1].key, "k.gamma")
    local literal = list(instance, env, {query = "k."})
    eq(literal.total, 4)
    eq(literal.entries[1].key, "k.alpha")
end)

test("pagination_defaults_bounds_and_next_offset", function()
    local entries = {}
    for index = 1, 40 do
        entries[index] = fixtures.entry({key = string.format("page.%02d", index),
            native_name = string.format("TEST_ONLY_page_%02d", index),
            type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    end
    local instance, env = build({entries = entries})
    local first = list(instance, env, {})
    eq(first.offset, 0)
    eq(first.total, 40)
    length(first.entries, 32)
    eq(first.next_offset, 32)
    local second = list(instance, env, {offset = 32, expected_registry_revision = first.scope.registry_revision})
    length(second.entries, 8)
    eq(second.next_offset, json.null)
    local past = list(instance, env, {offset = 64, expected_registry_revision = first.scope.registry_revision})
    length(past.entries, 0)
    eq(past.total, 40)
    eq(past.next_offset, json.null)
    local limit = list(instance, env, {limit = 64})
    length(limit.entries, 40)
    local missing = list(instance, env, {offset = 1, limit = 1})
    rejected(missing, "registry_changed", "offset without revision")
    local bad_limit = list(instance, env, {limit = 0})
    rejected(bad_limit, nil, "limit zero")
    local too_large = list(instance, env, {limit = 65})
    rejected(too_large, nil, "limit above maximum")
    local bad_offset = list(instance, env, {offset = -1})
    rejected(bad_offset, nil, "negative offset")
    local bad_query = list(instance, env, {query = 7})
    rejected(bad_query, nil, "non-string query")
    local long_query = list(instance, env, {query = string.rep("a", 129)})
    rejected(long_query, nil, "oversized query")
end)

test("pagination_requires_same_query_and_scope", function()
    local entries = {}
    for index = 1, 10 do
        entries[index] = fixtures.entry({key = string.format("stable.%02d", index),
            native_name = string.format("TEST_ONLY_stable_%02d", index),
            type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    end
    local instance, env = build({entries = entries})
    local first = list(instance, env, {query = "stable", limit = 3})
    local revision = first.scope.registry_revision
    local changed_query = list(instance, env, {query = "01", offset = 3, expected_registry_revision = revision})
    rejected(changed_query, nil, "query changed between pages")
    local target_ok, changed_target = call(instance, "list_preferences", {query = "stable", offset = 3,
        expected_registry_revision = revision}, {instance_id = "another-instance"})
    rejected_or_raised(target_ok, changed_target, "target changed between pages")
    local normal = list(instance, env, {query = "stable", offset = 3, limit = 3,
        expected_registry_revision = revision})
    eq(normal.status, "ok")
    length(normal.entries, 3)
end)

test("registry_replacement_invalidates_old_pagination_revision", function()
    local env, backend = make_env()
    local first = list(construct(env), env, {limit = 1})
    local old_revision = first.scope.registry_revision
    local entries = fixtures.default_entries()
    entries[#entries + 1] = fixtures.entry({key = "fixture.added", native_name = "TEST_ONLY_added",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    local replacement_env = make_env({backend = backend, entries = entries,
        instance_id = env.instance_id, session_id = env.session_id,
        registry_revision = "replacement-registry"})
    local replacement = construct(replacement_env)
    local stale = list(replacement, replacement_env, {offset = 1, expected_registry_revision = old_revision})
    rejected(stale, "registry_changed", "replacement registry page")
end)

test("fail_closed_duplicate_keys_aliases_and_masks", function()
    local first = fixtures.entry({key = "duplicate.key", native_name = "TEST_ONLY_integer",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    local second = fixtures.entry({key = "duplicate.key", native_name = "TEST_ONLY_text",
        type_spec = {type = "string", max_bytes = 4, allow_empty = true}})
    registry_rejected({entries = {first, second}}, "duplicate key")

    local alias_a = fixtures.entry({key = "alias.a", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 64, mask = "1", native_signed = false}})
    local alias_b = fixtures.entry({key = "alias.b", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 64, mask = "1", native_signed = false}})
    registry_rejected({entries = {alias_a, alias_b}}, "duplicate alias")

    local disjoint_a = fixtures.entry({key = "alias.c", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 64, mask = "1", native_signed = false}})
    local disjoint_b = fixtures.entry({key = "alias.d", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 64, mask = "2", native_signed = false}})
    local disjoint_instance, disjoint_env = build({entries = {disjoint_a, disjoint_b}})
    local disjoint = list(disjoint_instance, disjoint_env, {})
    eq(disjoint.status, "ok")
    eq(disjoint.total, 2)

    local overlap_a = fixtures.entry({key = "alias.e", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 64, mask = "3", native_signed = false}})
    local overlap_b = fixtures.entry({key = "alias.f", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 64, mask = "2", native_signed = false}})
    registry_rejected({entries = {overlap_a, overlap_b}}, "overlapping masks")
end)

test("fail_closed_incompatible_read_sources_and_invalid_codecs", function()
    local memory = fixtures.entry({key = "read.memory", native_name = "TEST_ONLY_integer",
        read_source = "memory", type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    local ini = fixtures.entry({key = "read.ini", native_name = "TEST_ONLY_integer",
        read_source = "ini", type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    registry_rejected({entries = {memory, ini}}, "incompatible read sources")

    local boolean = fixtures.entry({key = "bad.boolean", native_name = "TEST_ONLY_bool",
        type_spec = {type = "boolean", false_text = "same", true_text = "same"}})
    registry_rejected({entries = {boolean}}, "identical boolean texts")

    local enum = fixtures.entry({key = "bad.enum", native_name = "TEST_ONLY_enum",
        type_spec = {type = "enum", choices = {
            {value = "a", host_text = "A"}, {value = "b", host_text = "A"}}}})
    registry_rejected({entries = {enum}}, "duplicate enum host text")

    local zero_mask = fixtures.entry({key = "bad.mask", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 8, mask = "0", native_signed = false}})
    registry_rejected({entries = {zero_mask}}, "zero mask")

    local multi_mask = fixtures.entry({key = "bad.mask2", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 8, mask = "3", native_signed = false}})
    registry_rejected({entries = {multi_mask}}, "multi-bit mask")

    local wide_mask = fixtures.entry({key = "bad.mask3", native_name = "TEST_ONLY_word",
        type_spec = {type = "bit_flag", width = 8, mask = "256", native_signed = false}})
    registry_rejected({entries = {wide_mask}}, "mask outside width")

    local inverted = fixtures.entry({key = "bad.range", native_name = "TEST_ONLY_integer",
        type_spec = {type = "integer", minimum = "10", maximum = "1"}})
    registry_rejected({entries = {inverted}}, "inverted range")

    local empty_string = fixtures.entry({key = "bad.string", native_name = "TEST_ONLY_text",
        type_spec = {type = "string", max_bytes = 0, allow_empty = true}})
    registry_rejected({entries = {empty_string}}, "zero string bound")
end)

test("registry_capacity_is_256", function()
    local entries = {}
    for index = 1, 256 do
        entries[index] = fixtures.entry({key = string.format("capacity.%03d", index),
            native_name = string.format("TEST_ONLY_capacity_%03d", index),
            type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    end
    local instance, env = build({entries = entries})
    local result = list(instance, env, {limit = 64})
    eq(result.status, "ok")
    eq(result.total, 256)
    entries[257] = fixtures.entry({key = "capacity.257", native_name = "TEST_ONLY_capacity_257",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    registry_rejected({entries = entries}, "257 entries")
end)

test("unknown_and_unavailable_keys_are_distinct", function()
    local instance, env, backend = standard()
    rejected(get(instance, env, "fixture.absent"), "unknown_key")
    no_set(backend)
    local unavailable = fake.new({available = {core_get = false, core_set = false,
        sws_int = false, sws_double = false}})
    local unavailable_env = make_env({backend = unavailable})
    local unavailable_instance = construct(unavailable_env)
    rejected(get(unavailable_instance, unavailable_env, "fixture.integer"), "provider_unavailable")
    local native_lookup = get(instance, env, "TEST_ONLY_integer")
    rejected(native_lookup, "unknown_key", "native name is not a registry key")
    local extra_ok, extra = call(instance, "list_preferences", {key = "fixture.integer"}, target(env))
    rejected_or_raised(extra_ok, extra, "list rejects unknown argument")
end)

test("known_key_outside_profile_reports_profile_mismatch", function()
    local foreign = fixtures.entry({key = "fixture.foreign", native_name = "TEST_ONLY_integer",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    local instance, env = build({known_registry = {
        schema_version = 1, profile_id = "other-profile", inventory_revision = "other-inventory",
        registry_revision = "foreign", entries = {foreign}}})
    rejected(get(instance, env, "fixture.foreign"), "profile_mismatch")
end)

test("successful_empty_matches_and_failed_empty_differ", function()
    local env, backend = make_env()
    backend.values.TEST_ONLY_text = ""
    local instance = construct(env)
    local ok_empty = get(instance, env, "fixture.string")
    eq(ok_empty.status, "ok")
    eq(ok_empty.observation.raw_text, "")
    eq(ok_empty.observation.value, {type = "string", value = ""})

    backend.missing.TEST_ONLY_text = true
    local failure = get(instance, env, "fixture.string")
    rejected(failure, "read_failed")
    eq(failure.error.message ~= nil, true)
end)

test("boolean_codec_requires_two_distinct_exact_strings", function()
    local instance, env, backend = standard()
    backend.values.TEST_ONLY_bool = "1"
    local yes = get(instance, env, "fixture.boolean")
    eq(yes.observation.value, {type = "boolean", value = true})
    eq(yes.observation.raw_text, "1")
    eq(yes.observation.raw_integer, json.null)
    backend.values.TEST_ONLY_bool = "0"
    local no = get(instance, env, "fixture.boolean")
    eq(no.observation.value, {type = "boolean", value = false})
    backend.values.TEST_ONLY_bool = "true"
    rejected(get(instance, env, "fixture.boolean"), "unrecognized_value")
    backend.values.TEST_ONLY_bool = ""
    rejected(get(instance, env, "fixture.boolean"), "unrecognized_value")
end)

test("signed_integer_requires_canonical_decimal_and_exact_range", function()
    local instance, env, backend = standard()
    local values = {
        {"42", "42"},
        {"-42", "-42"},
        {"0", "0"},
        {"9223372036854775807", "9223372036854775807"},
        {"-9223372036854775808", "-9223372036854775808"},
        {"9007199254740993", "9007199254740993"},
    }
    for _, row in ipairs(values) do
        backend.values.TEST_ONLY_integer = row[1]
        local observation = get(instance, env, "fixture.integer").observation
        eq(observation.value, {type = "integer", value = row[2]}, "canonical " .. row[1])
        eq(observation.raw_text, row[1])
        eq(observation.raw_integer, json.null)
    end
    for _, text in ipairs({"+1", "01", "-0", "1e2", " 1", "1 ", "0x10", "1.0", "9223372036854775808",
        "-9223372036854775809", ""}) do
        backend.values.TEST_ONLY_integer = text
        local result = get(instance, env, "fixture.integer")
        rejected(result, nil, "noncanonical integer " .. text)
    end
end)

test("float_codec_is_finite_canonical_and_rejects_negative_zero", function()
    local instance, env, backend = standard()
    for _, row in ipairs({{"1.5", 1.5}, {"-0.25", -0.25}, {"1e-300", 1e-300},
        {"0", 0}, {"-1e+308", -1e308}, {"1e+308", 1e308}}) do
        backend.values.TEST_ONLY_float = row[1]
        local observation = get(instance, env, "fixture.number").observation
        eq(observation.value, {type = "number", value = row[2]}, "number " .. row[1])
    end
    for _, text in ipairs({"-0", "-0.0", "nan", "NaN", "inf", "-inf", "1e309", "", " 1", "1,5"}) do
        backend.values.TEST_ONLY_float = text
        rejected(get(instance, env, "fixture.number"), nil, "invalid number " .. text)
    end
end)

test("string_codec_enforces_utf8_nul_emptiness_and_byte_bounds", function()
    local instance, env, backend = standard()
    local ok = get(instance, env, "fixture.string")
    eq(ok.observation.value, {type = "string", value = "text"})
    backend.values.TEST_ONLY_text = ""
    eq(get(instance, env, "fixture.string").observation.value, {type = "string", value = ""})
    backend.values.TEST_ONLY_text = "héllo"
    eq(get(instance, env, "fixture.string").observation.value.value, "héllo")
    backend.values.TEST_ONLY_text = string.rep("a", 17)
    rejected(get(instance, env, "fixture.string"), nil, "native text above max bytes")
    backend.values.TEST_ONLY_text = "a\0b"
    rejected(get(instance, env, "fixture.string"), "invalid_encoding", "embedded NUL")
    backend.values.TEST_ONLY_text = "\255"
    rejected(get(instance, env, "fixture.string"), "invalid_encoding", "invalid UTF-8")

    local no_empty = fixtures.entry({key = "fixture.noempty", native_name = "TEST_ONLY_text",
        type_spec = {type = "string", max_bytes = 8, allow_empty = false}})
    local no_instance, no_env = build({entries = {no_empty}})
    local no_backend = no_env.backend
    no_backend.values.TEST_ONLY_text = ""
    rejected(get(no_instance, no_env, "fixture.noempty"), "unrecognized_value")
end)

test("enum_codec_uses_unique_public_labels_and_host_texts", function()
    local instance, env, backend = standard()
    eq(get(instance, env, "fixture.enum").observation.value, {type = "enum", value = "alpha"})
    backend.values.TEST_ONLY_enum = ""
    eq(get(instance, env, "fixture.enum").observation.value, {type = "enum", value = "beta"})
    backend.values.TEST_ONLY_enum = "Γ"
    eq(get(instance, env, "fixture.enum").observation.value, {type = "enum", value = "gamma"})
    backend.values.TEST_ONLY_enum = "A "
    rejected(get(instance, env, "fixture.enum"), "unrecognized_value")
end)

test("bit_flag_normalizes_full_words_and_unsigned_high_bits", function()
    local instance, env, backend = standard()
    local words = {
        {"0", false, "0"},
        {"1", false, "1"},
        {"9223372036854775808", true, "9223372036854775808"},
        {"9223372036854775809", true, "9223372036854775809"},
        {"18446744073709551615", true, "18446744073709551615"},
    }
    for _, row in ipairs(words) do
        backend.values.TEST_ONLY_word = row[1]
        local observation = get(instance, env, "fixture.bit64").observation
        eq(observation.value, {type = "boolean", value = row[2]}, "bit " .. row[1])
        eq(observation.raw_text, row[1])
        eq(observation.raw_integer, row[3], "raw integer " .. row[1])
    end
    backend.values.TEST_ONLY_signedword = "-9223372036854775808"
    local signed = get(instance, env, "fixture.signedbit64").observation
    eq(signed.value, {type = "boolean", value = true})
    eq(signed.raw_integer, "9223372036854775808")
    eq(signed.raw_text, "-9223372036854775808")
    backend.values.TEST_ONLY_word = "-1"
    rejected(get(instance, env, "fixture.bit64"), nil, "negative unsigned word")
end)

test("bit_widths_8_16_32_keep_width_and_unsigned_magnitude", function()
    local u8 = fixtures.entry({key = "fixture.u8", native_name = "TEST_ONLY_u8",
        type_spec = {type = "bit_flag", width = 8, mask = "128", native_signed = false},
        modes = {"runtime"}})
    local u32 = fixtures.entry({key = "fixture.u32", native_name = "TEST_ONLY_u32",
        type_spec = {type = "bit_flag", width = 32, mask = "2147483648", native_signed = false},
        modes = {"runtime"}})
    local s32 = fixtures.entry({key = "fixture.s32", native_name = "TEST_ONLY_s32",
        type_spec = {type = "bit_flag", width = 32, mask = "2147483648", native_signed = true},
        modes = {"runtime"}})
    local instance, env, backend = build({entries = {u8, u32, s32},
        values = {TEST_ONLY_u8 = "129", TEST_ONLY_u32 = "2147483649",
            TEST_ONLY_s32 = "-2147483648"}})
    local eight = get(instance, env, "fixture.u8").observation
    eq(eight.value, {type = "boolean", value = true})
    eq(eight.raw_integer, "129")
    local thirty_two = get(instance, env, "fixture.u32").observation
    eq(thirty_two.value, {type = "boolean", value = true})
    eq(thirty_two.raw_integer, "2147483649")
    local signed = get(instance, env, "fixture.s32").observation
    eq(signed.value, {type = "boolean", value = true})
    eq(signed.raw_integer, "2147483648")
    eq(signed.raw_text, "-2147483648")

    local clear = set(instance, env, {key = "fixture.u8", mode = "runtime",
        value = {type = "boolean", value = false}, expected_revision = eight.revision})
    eq(clear.status, "applied")
    eq(clear.observed.raw_integer, "1", "only the registered bit is cleared")
    eq(backend.calls.set[1].value, "1")
end)

test("sws_registry_requires_sentinel_and_global_only_evidence", function()
    local missing_sentinel = fixtures.entry({key = "fixture.sws.missing_sentinel",
        native_name = "TEST_ONLY_sws", provider = "sws",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}, modes = {"runtime"}})
    missing_sentinel.backend.failure_sentinel = nil
    registry_rejected({entries = {missing_sentinel}}, "missing SWS sentinel")

    local missing_scope = fixtures.entry({key = "fixture.sws.missing_scope",
        native_name = "TEST_ONLY_sws", provider = "sws",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}, modes = {"runtime"}})
    missing_scope.backend.global_only_evidence = {}
    registry_rejected({entries = {missing_scope}}, "missing global-only evidence")

    local collision = fixtures.entry({key = "fixture.sws.collision",
        native_name = "TEST_ONLY_sws", provider = "sws",
        type_spec = {type = "integer", minimum = "-101", maximum = "10"},
        failure_sentinel = "-101", modes = {"runtime"}})
    registry_rejected({entries = {collision}}, "sentinel inside the registered range")
end)

test("list_offset_bounds_and_key_patterns_are_enforced", function()
    local instance, env = standard()
    rejected(list(instance, env, {offset = 257}), nil, "offset above schema maximum")
    rejected(get(instance, env, "Not.A.Key"), nil, "uppercase key")
    rejected(get(instance, env, ""), nil, "empty key")
    rejected(get(instance, env, string.rep("a", 97)), nil, "oversized key")
end)

test("pagination_session_replacement_invalidates_revision", function()
    local env = make_env()
    local first = list(construct(env), env, {limit = 2})
    local new_session = make_env({backend = env.backend, instance_id = env.instance_id,
        session_id = "fixture-session-pagination", registry = env.registry})
    local replacement = construct(new_session)
    local stale = list(replacement, new_session, {offset = 2,
        expected_registry_revision = first.scope.registry_revision})
    rejected(stale, "registry_changed")
end)

test("observation_tokens_follow_the_full_native_tuple", function()
    local instance, env, backend = standard()
    backend.values.TEST_ONLY_word = "1"
    local first = get(instance, env, "fixture.bit64")
    local again = get(instance, env, "fixture.bit64")
    eq(first.observation.revision, again.observation.revision, "same tuple keeps token")
    eq(first.observation.value, again.observation.value)
    backend.values.TEST_ONLY_word = "2"
    local unrelated = get(instance, env, "fixture.bit64")
    eq(unrelated.observation.value, first.observation.value, "decoded bit is unchanged")
    if unrelated.observation.revision == first.observation.revision then
        fail("unrelated native bit change must mint a new revision")
    end
    backend.values.TEST_ONLY_word = "1"
    local returned = get(instance, env, "fixture.bit64")
    if returned.observation.revision == first.observation.revision then
        fail("A->B->A must not restore the original token")
    end
    backend.values.TEST_ONLY_bool = "0"
    local bool_first = get(instance, env, "fixture.boolean")
    backend.values.TEST_ONLY_bool = "00"
    rejected(get(instance, env, "fixture.boolean"), nil, "format variant is not a valid value")
    backend.values.TEST_ONLY_bool = "0"
    local bool_again = get(instance, env, "fixture.boolean")
    eq(bool_first.observation.revision, bool_again.observation.revision,
        "unchanged valid tuple keeps token")
end)

test("scope_identity_changes_invalidate_tokens", function()
    local env = make_env()
    local first = get(construct(env), env, "fixture.integer")
    local base = first.observation.revision

    local new_session = make_env({backend = env.backend, instance_id = env.instance_id,
        session_id = "fixture-session-b", registry = env.registry})
    local session_read = get(construct(new_session), new_session, "fixture.integer")
    if session_read.observation.revision == base then fail("new session reused a token") end

    local relocated = make_env({backend = env.backend, instance_id = env.instance_id,
        session_id = env.session_id, ini_path = "/tmp/another-profile/reaper.ini",
        registry = env.registry})
    local ini_read = get(construct(relocated), relocated, "fixture.integer")
    if ini_read.observation.revision == base then fail("changed INI identity reused a token") end

    local profile = make_env({backend = env.backend, instance_id = env.instance_id,
        session_id = env.session_id, profile_id = "fixture-profile-2",
        entries = fixtures.default_entries(), registry_revision = "registry-profile-2"})
    local profile_read = get(construct(profile), profile, "fixture.integer")
    if profile_read.observation.revision == base then fail("changed profile reused a token") end

    local entries = fixtures.default_entries()
    entries[#entries + 1] = fixtures.entry({key = "fixture.extra", native_name = "TEST_ONLY_extra_a",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    local changed = make_env({backend = env.backend, instance_id = env.instance_id,
        session_id = env.session_id, entries = entries, registry_revision = "registry-2"})
    local changed_read = get(construct(changed), changed, "fixture.integer")
    if changed_read.observation.revision == base then fail("changed registry reused a token") end
end)

test("same_instance_identity_and_registry_tuples_change_tokens", function()
    local env = make_env()
    local instance = construct(env)
    local first = get(instance, env, "fixture.integer")
    local original_ini = env.host.ini_path
    env.host.ini_path = "/tmp/other-profile/reaper.ini"
    local relocated = get(instance, env, "fixture.integer")
    if relocated.observation.revision == first.observation.revision then
        fail("a changed canonical INI identity reused the token")
    end
    env.host.ini_path = original_ini
    local returned = get(instance, env, "fixture.integer")
    eq(returned.status, "ok")
    local stale_write = set(instance, env, {key = "fixture.integer", mode = "runtime",
        value = {type = "integer", value = "43"}, expected_revision = relocated.observation.revision})
    rejected(stale_write, "stale_revision", "guard from the previous INI identity")
    no_set(env.backend)

    local replacement = fixtures.registry(env.host.profile_id, env.host.inventory_revision,
        fixtures.default_entries(), "same-instance-replacement")
    env.registry = replacement
    local changed = get(instance, env, "fixture.integer")
    if changed.observation.revision == returned.observation.revision then
        fail("a replaced registry reused the observation token")
    end
    local page = list(instance, env, {limit = 1})
    local old_revision = first.scope.registry_revision
    local stale_page = list(instance, env, {offset = 1, expected_registry_revision = old_revision})
    rejected(stale_page, "registry_changed")
end)

test("two_instances_and_two_projects_do_not_cross", function()
    local first = fake.new({name = "first", values = {TEST_ONLY_integer = "1"}})
    local second = fake.new({name = "second", values = {TEST_ONLY_integer = "2"}})
    local first_env, _ = make_env({backend = first, instance_id = "instance-one"})
    local second_env, _ = make_env({backend = second, instance_id = "instance-two"})
    local first_instance, second_instance = construct(first_env), construct(second_env)
    local first_read = get(first_instance, first_env, "fixture.integer")
    local second_read = get(second_instance, second_env, "fixture.integer")
    eq(first_read.observation.value.value, "1")
    eq(second_read.observation.value.value, "2")
    if first_read.observation.revision == second_read.observation.revision then
        fail("different instances shared a token")
    end
    local wrong_ok, wrong_target = call(first_instance, "get_preference", {key = "fixture.integer"},
        {instance_id = "instance-two"})
    rejected_or_raised(wrong_ok, wrong_target, "cross-instance read")
    local project_ok, wrong_project = call(first_instance, "get_preference", {key = "fixture.integer"},
        {instance_id = "instance-one", project_id = "project-1"})
    rejected_or_raised(project_ok, wrong_project, "project target on instance preference")
    local list_ok, list_project = call(first_instance, "list_preferences", {},
        {instance_id = "instance-one", project_id = "project-1"})
    rejected_or_raised(list_ok, list_project, "project target on preference listing")
    eq(first.active_project, "project-1")
    eq(second.active_project, "project-1")
    eq(first.project_switches, 0)
    eq(second.project_switches, 0)
    eq(first.project_mutations, 0)
    local first_before = first:snapshot()
    local second_before = second:snapshot()
    ok_call(first_instance, "list_preferences", {}, {instance_id = "instance-one"})
    ok_call(second_instance, "list_preferences", {}, {instance_id = "instance-two"})
    eq(first:snapshot().active_project, first_before.active_project)
    eq(second:snapshot().active_project, second_before.active_project)
end)

test("read_only_entries_expose_no_write_modes", function()
    local instance, env = standard()
    local result = get(instance, env, "fixture.readonly")
    eq(result.status, "ok")
    length(result.observation.supported_modes, 0)
    local write = set(instance, env, {key = "fixture.readonly", mode = "runtime",
        value = {type = "integer", value = "8"}, expected_revision = result.observation.revision})
    rejected(write, "unsupported_mode")
    eq(write.dispatched, false)
    no_set(env.backend)
end)

-- ---------------------------------------------------------------------------
-- Guarded writes (PREF-02)
-- ---------------------------------------------------------------------------

local function write_setup(opts)
    opts = opts or {}
    local instance, env, backend = standard(opts)
    local key = opts.key or "fixture.boolean"
    local before = get(instance, env, key)
    return instance, env, backend, before
end

local function boolean_value(value)
    return {type = "boolean", value = value}
end

test("write_rejects_unknown_unavailable_and_profile_mismatch_without_setter", function()
    local instance, env, backend = standard()
    local before = get(instance, env, "fixture.boolean")
    local unknown = set(instance, env, {key = "fixture.absent", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    rejected(unknown, "unknown_key")
    eq(unknown.dispatched, false)

    local unavailable = fake.new({available = {core_get = false, core_set = false,
        sws_int = false, sws_double = false}})
    local unavailable_env = make_env({backend = unavailable})
    local unavailable_instance = construct(unavailable_env)
    local unavailable_write = set(unavailable_instance, unavailable_env, {key = "fixture.boolean",
        mode = "runtime", value = boolean_value(true), expected_revision = "anything"})
    rejected(unavailable_write, "provider_unavailable")
    eq(unavailable_write.dispatched, false)
    no_set(unavailable)

    local foreign = fixtures.entry({key = "fixture.foreign", native_name = "TEST_ONLY_bool",
        type_spec = {type = "boolean", false_text = "0", true_text = "1"}})
    local mismatch_env = make_env({known_registry = fixtures.registry("other", "other", {foreign})})
    local mismatch_instance = construct(mismatch_env)
    local mismatch = set(mismatch_instance, mismatch_env, {key = "fixture.foreign", mode = "runtime",
        value = boolean_value(true), expected_revision = "anything"})
    rejected(mismatch, "profile_mismatch")
    eq(mismatch.dispatched, false)
    no_set(backend)
end)

test("write_rejects_invalid_mode_type_range_encoding_and_mask_before_dispatch", function()
    local entries = fixtures.default_entries()
    entries[#entries + 1] = fixtures.entry({key = "fixture.limited", native_name = "TEST_ONLY_limited",
        type_spec = {type = "integer", minimum = "-100", maximum = "100"}})
    local instance, env, backend = write_setup({entries = entries})
    backend.values.TEST_ONLY_limited = "0"
    local revisions = {}
    local function revision_for(key)
        if not revisions[key] then
            local observation = get(instance, env, key)
            eq(observation.status, "ok", "admission baseline " .. key)
            revisions[key] = observation.observation.revision
        end
        return revisions[key]
    end
    local cases = {
        {key = "fixture.boolean", mode = "invalid", value = boolean_value(true), code = "unsupported_mode"},
        {key = "fixture.boolean", mode = nil, value = boolean_value(true), code = "unsupported_mode"},
        {key = "fixture.integer", mode = "runtime", value = boolean_value(true), code = "type_mismatch"},
        {key = "fixture.boolean", mode = "runtime", value = {type = "integer", value = "1"}, code = "type_mismatch"},
        {key = "fixture.limited", mode = "runtime", value = {type = "integer", value = "101"}, code = "out_of_range"},
        {key = "fixture.integer", mode = "runtime", value = {type = "integer", value = "9223372036854775808"}, code = "invalid_encoding"},
        {key = "fixture.integer", mode = "runtime", value = {type = "integer", value = "+1"}, code = "invalid_encoding"},
        {key = "fixture.integer", mode = "runtime", value = {type = "integer", value = "01"}, code = "invalid_encoding"},
        {key = "fixture.integer", mode = "runtime", value = {type = "integer", value = "-0"}, code = "invalid_encoding"},
        {key = "fixture.number", mode = "runtime", value = {type = "number", value = -0.0}, code = "invalid_encoding"},
        {key = "fixture.string", mode = "runtime", value = {type = "string", value = "a\0b"}, code = "invalid_encoding"},
        {key = "fixture.string", mode = "runtime", value = {type = "string", value = "\255"}, code = "invalid_encoding"},
        {key = "fixture.enum", mode = "runtime", value = {type = "enum", value = "delta"}, code = nil},
        {key = "fixture.readonly", mode = "runtime", value = {type = "integer", value = "8"}, code = "unsupported_mode"},
    }
    for index, row in ipairs(cases) do
        local args = {key = row.key, mode = row.mode, value = row.value,
            expected_revision = revision_for(row.key)}
        local ok, result = call(instance, "set_preference", args, target(env))
        rejected_or_raised(ok, result, "invalid write " .. index, row.code)
        if ok then eq(result.dispatched, false, "invalid write " .. index .. ".dispatched") end
    end
    no_set(backend)
end)

test("write_rejects_stale_missing_and_mismatched_guards_without_setter", function()
    local instance, env, backend, before = write_setup()
    local revision = before.observation.revision
    local stale = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = "stale-token"})
    rejected(stale, "stale_revision")
    eq(stale.dispatched, false)

    local missing = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true)})
    rejected(missing, "stale_revision")
    eq(missing.dispatched, false)

    local other_key = get(instance, env, "fixture.integer")
    local crossed = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = other_key.observation.revision})
    rejected(crossed, "stale_revision")
    eq(crossed.dispatched, false)

    local wrong_ok, wrong_target = call(instance, "set_preference",
        {key = "fixture.boolean", mode = "runtime", value = boolean_value(true),
            expected_revision = revision}, {instance_id = "some-other-instance"})
    rejected_or_raised(wrong_ok, wrong_target, "cross-instance write")
    if wrong_ok then eq(wrong_target.dispatched, false) end

    local project_ok, project_target = call(instance, "set_preference",
        {key = "fixture.boolean", mode = "runtime", value = boolean_value(true),
            expected_revision = revision},
        {instance_id = env.instance_id, project_id = "project-1"})
    rejected_or_raised(project_ok, project_target, "project-target write")
    if project_ok then eq(project_target.dispatched, false) end
    no_set(backend)
end)

test("write_rejects_missing_or_nonstring_revisions_without_setter", function()
    local instance, env, backend, before = write_setup()
    local numeric = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = 7})
    rejected(numeric, "stale_revision")
    eq(numeric.dispatched, false)
    local empty = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = ""})
    rejected(empty, "stale_revision")
    eq(empty.dispatched, false)
    local no_value = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        expected_revision = before.observation.revision})
    rejected(no_value, nil)
    eq(no_value.dispatched, false)
    local no_mode = set(instance, env, {key = "fixture.boolean",
        value = boolean_value(true), expected_revision = before.observation.revision})
    rejected(no_mode, nil)
    eq(no_mode.dispatched, false)
    no_set(backend)
end)

test("write_rejects_extra_raw_envelope_fields_without_setter", function()
    local instance, env, backend, before = write_setup()
    local revision = before.observation.revision
    local extra_ok, extra = call(instance, "set_preference", {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = revision, native_name = "TEST_ONLY_bool"},
        target(env))
    rejected_or_raised(extra_ok, extra, "native_name override")
    if extra_ok then eq(extra.dispatched, false) end
    local nested_ok, nested_target = call(instance, "set_preference",
        {target = {instance_id = env.instance_id}, key = "fixture.boolean", mode = "runtime",
            value = boolean_value(true), expected_revision = revision}, target(env))
    rejected_or_raised(nested_ok, nested_target, "nested target")
    if nested_ok then eq(nested_target.dispatched, false) end
    local shape_ok, bad_value_shape = call(instance, "set_preference",
        {key = "fixture.boolean", mode = "runtime",
            value = {type = "boolean", value = true, extra = 1}, expected_revision = revision},
        target(env))
    rejected_or_raised(shape_ok, bad_value_shape, "extra value field")
    if shape_ok then eq(bad_value_shape.dispatched, false) end
    no_set(backend)
end)

test("runtime_boolean_change_applies_with_independent_host_and_readback", function()
    local instance, env, backend, before = write_setup()
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "applied")
    eq(result.previous.value, {type = "boolean", value = false})
    eq(result.requested, {type = "boolean", value = true})
    eq(result.observed.value, {type = "boolean", value = true})
    eq(result.host, {provider = "core", return_code = 1})
    eq(result.persistence, "not_requested")
    eq(result.effective_state, "unknown")
    eq(result.possibly_changed, true)
    eq(result.scope, before.scope)
    eq(result.key, "fixture.boolean")
    eq(result.mode, "runtime")
    one_set(backend, {name = "TEST_ONLY_bool", value = "1", persist = 0})
    eq(#backend.calls.get >= 2, true, "compare and verify reads")
    eq(backend.active_project, "project-1")
    eq(backend.project_mutations, 0)
    eq(backend.project_switches, 0)
    eq(backend.project_values["project-1"], {})
    eq(backend.project_values["project-2"], {})
end)

test("runtime_boolean_same_value_is_unchanged_without_dispatch", function()
    local instance, env, backend, before = write_setup({values = {TEST_ONLY_bool = "1"}})
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "unchanged")
    eq(result.host, json.null)
    eq(result.observed.revision, before.observation.revision)
    eq(result.persistence, "not_requested")
    eq(result.possibly_changed, false)
    no_set(backend)
end)

test("persist_same_value_dispatches_with_both_modes_and_acknowledgement", function()
    local instance, env, backend, before = write_setup({values = {TEST_ONLY_bool = "1"}})
    local result = set(instance, env, {key = "fixture.boolean", mode = "persist",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "applied")
    eq(result.persistence, "acknowledged")
    eq(result.host, {provider = "core", return_code = 1})
    eq(result.possibly_changed, true)
    one_set(backend, {name = "TEST_ONLY_bool", value = "1", persist = 1})
end)

test("bit_flag_write_preserves_every_unrelated_bit", function()
    local instance, env, backend, before = write_setup({key = "fixture.bit64",
        values = {TEST_ONLY_word = "1", TEST_ONLY_bool = "0"}})
    local result = set(instance, env, {key = "fixture.bit64", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "applied")
    eq(result.observed.raw_integer, "9223372036854775809")
    one_set(backend, {name = "TEST_ONLY_word", value = "9223372036854775809", persist = 0})

    local current = get(instance, env, "fixture.bit64")
    local cleared = set(instance, env, {key = "fixture.bit64", mode = "runtime",
        value = boolean_value(false), expected_revision = current.observation.revision})
    eq(cleared.status, "applied")
    eq(cleared.observed.raw_integer, "1", "unrelated low bit remains")
end)

test("signed_bit_flag_uses_canonical_native_representation", function()
    local instance, env, backend, before = write_setup({key = "fixture.signedbit64",
        values = {TEST_ONLY_signedword = "0"}})
    local high = set(instance, env, {key = "fixture.signedbit64", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(high.status, "applied")
    eq(high.observed.raw_text, "-9223372036854775808")
    eq(high.observed.raw_integer, "9223372036854775808")
    eq(backend.calls.set[1].value, "-9223372036854775808")

    local before_clear = get(instance, env, "fixture.signedbit64")
    local clear = set(instance, env, {key = "fixture.signedbit64", mode = "runtime",
        value = boolean_value(false), expected_revision = before_clear.observation.revision})
    eq(clear.status, "applied")
    eq(clear.observed.raw_text, "0")
    eq(clear.observed.raw_integer, "0")
end)

test("preflight_unrelated_bit_change_is_stale_and_never_dispatches", function()
    local instance, env, backend, before = write_setup({key = "fixture.bit64",
        values = {TEST_ONLY_word = "1"}})
    backend.values.TEST_ONLY_word = "2"
    local result = set(instance, env, {key = "fixture.bit64", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    rejected(result, "stale_revision")
    eq(result.dispatched, false)
    no_set(backend)
end)

test("postflight_unrelated_bit_change_is_uncertain_not_applied", function()
    local instance, env, backend, before = write_setup({key = "fixture.bit64",
        values = {TEST_ONLY_word = "0"}})
    backend.set_hook = function(name, value, mode, state)
        -- Preserve the requested high bit and flip low bit 1.
        state.values[name] = "9223372036854775810"
    end
    local result = set(instance, env, {key = "fixture.bit64", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.possibly_changed, true)
    eq(result.effective_state, "unknown")
    eq(result.error.code, "readback_mismatch")
    truthy(result.observed, "retained observation")
    eq(result.observed.value, {type = "boolean", value = true})
    eq(#backend.calls.set, 1, "no retry")
end)

test("postflight_nonmatching_valid_value_is_uncertain", function()
    local instance, env, backend, before = write_setup({values = {TEST_ONLY_bool = "1"}})
    backend.set_hook = function(name, value, mode, state)
        state.values[name] = "1" -- valid value, but not the requested one
    end
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(false), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.observed.value, {type = "boolean", value = true})
    eq(result.error.code, "readback_mismatch")
    eq(result.possibly_changed, true)
    eq(#backend.calls.set, 1)
end)

test("preflight_and_postflight_getter_exceptions_never_apply", function()
    local instance, env, backend, before = write_setup()
    backend.get_throws.TEST_ONLY_bool = true
    local preflight = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    rejected(preflight, "read_failed")
    eq(preflight.dispatched, false)
    no_set(backend)

    local second_env, second_backend = make_env()
    local second_instance = construct(second_env)
    local second_before = get(second_instance, second_env, "fixture.boolean")
    second_backend.get_sequences.TEST_ONLY_bool = {
        {true, "0"},
        {throws = "verification read exploded"},
    }
    local postflight = set(second_instance, second_env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = second_before.observation.revision})
    eq(postflight.status, "uncertain")
    eq(postflight.observed, json.null)
    eq(postflight.error.code, "readback_failed")
    eq(postflight.possibly_changed, true)
    eq(#second_backend.calls.set, 1)
end)

test("non_integer_core_return_is_undocumented_and_never_retried", function()
    local instance, env, backend, before = write_setup()
    backend.set_codes.TEST_ONLY_bool = "acknowledged"
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.host, {provider = "core", return_code = 0})
    error_one_of(result, {"ambiguous_outcome", "native_rejected"})
    eq(#backend.calls.set, 1)
end)

test("sws_sentinel_collision_version_and_setter_failure_disable_the_backend", function()
    local sws = fixtures.entry({key = "fixture.sws", native_name = "TEST_ONLY_sws",
        provider = "sws", type_spec = {type = "integer", minimum = "-100", maximum = "100"},
        failure_sentinel = "-101", modes = {"runtime"}})
    local collision_env = make_env({entries = {sws}, sws = {ints = {TEST_ONLY_sws = -101}}})
    local collision = construct(collision_env)
    rejected(get(collision, collision_env, "fixture.sws"), "read_failed")

    local foreign_sws = fixtures.entry({key = "fixture.sws", native_name = "TEST_ONLY_sws",
        provider = "sws", version = "required-provider", type_spec = {type = "integer",
            minimum = "-100", maximum = "100"}, failure_sentinel = "-101", modes = {"runtime"}})
    local version_env = make_env({entries = {foreign_sws}, sws = {ints = {TEST_ONLY_sws = 5}}})
    local versioned = construct(version_env)
    rejected(get(versioned, version_env, "fixture.sws"), "provider_unavailable")

    local setter_env = make_env({entries = {sws}, sws = {ints = {TEST_ONLY_sws = 5},
        set_int_result = {TEST_ONLY_sws = false}}})
    local setter = construct(setter_env)
    local before = get(setter, setter_env, "fixture.sws")
    local result = set(setter, setter_env, {key = "fixture.sws", mode = "runtime",
        value = {type = "integer", value = "6"}, expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.host, {provider = "sws", success = false})
    eq(#setter_env.backend.calls.sws_set, 1)
    eq(#setter_env.backend.calls.set, 0, "no core fallback after SWS dispatch")
end)

test("postflight_readback_mismatch_and_unchanged_are_uncertain", function()
    local instance, env, backend, before = write_setup()
    backend.set_mutates.TEST_ONLY_bool = false
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.host, {provider = "core", return_code = 1})
    eq(result.error.code, "readback_mismatch")
    eq(result.possibly_changed, true)
    eq(#backend.calls.set, 1)
end)

test("native_false_and_undocumented_codes_after_change_are_uncertain", function()
    local instance, env, backend, before = write_setup()
    backend.set_codes.TEST_ONLY_bool = 0
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.host, {provider = "core", return_code = 0})
    eq(result.observed.value, {type = "boolean", value = true})
    error_one_of(result, {"native_rejected", "ambiguous_outcome"})
    eq(#backend.calls.set, 1)

    local second_env, second_backend = make_env()
    local second_instance = construct(second_env)
    local second_before = get(second_instance, second_env, "fixture.boolean")
    second_backend.set_codes.TEST_ONLY_bool = 7
    local undocumented = set(second_instance, second_env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = second_before.observation.revision})
    eq(undocumented.status, "uncertain")
    eq(undocumented.host, {provider = "core", return_code = 7})
    error_one_of(undocumented, {"native_rejected", "ambiguous_outcome"})
    eq(#second_backend.calls.set, 1)
end)

test("project_scope_return_quarantines_the_key_and_retains_mutation", function()
    local instance, env, backend, before = write_setup({
        values = {TEST_ONLY_bool = "0"},
        scopes = {TEST_ONLY_bool = "project"},
    })
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.error.code, "scope_mismatch")
    eq(result.host, {provider = "core", return_code = 2})
    eq(result.possibly_changed, true)
    eq(backend.project_mutations, 1, "fake host actually changed the project")
    eq(backend.project_values["project-1"].TEST_ONLY_bool, "1")
    eq(#backend.calls.set, 1)
    local after = get(instance, env, "fixture.boolean")
    rejected(after, nil, "quarantined read")
    local write_again = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(false), expected_revision = result.observed and result.observed.revision or "anything"})
    rejected(write_again, nil, "quarantined write")
    eq(#backend.calls.set, 1, "quarantine must not retry")

    local next_session = make_env({backend = backend, instance_id = env.instance_id,
        session_id = "fixture-session-after-quarantine", registry = env.registry})
    local fresh = construct(next_session)
    local fresh_read = get(fresh, next_session, "fixture.boolean")
    eq(fresh_read.status, "ok", "a new session clears the live-session quarantine")
    eq(fresh_read.observation.value, {type = "boolean", value = false})
end)

test("setter_exceptions_before_and_after_mutation_are_uncertain", function()
    local instance, env, backend, before = write_setup()
    backend.set_throws.TEST_ONLY_bool = true
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.host.provider, "core")
    truthy(result.host.exception, "host exception")
    eq(result.possibly_changed, true)
    error_one_of(result, {"native_rejected", "ambiguous_outcome"})
    eq(#backend.calls.set, 1, "no retry after exception")

    local second_env, second_backend = make_env()
    local second_instance = construct(second_env)
    local second_before = get(second_instance, second_env, "fixture.boolean")
    second_backend.set_hook = function(name, value, mode, state)
        state.values[name] = value
        error("raised after mutation", 0)
    end
    local after = set(second_instance, second_env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = second_before.observation.revision})
    eq(after.status, "uncertain")
    eq(after.observed.value, {type = "boolean", value = true})
    eq(after.possibly_changed, true)
    eq(#second_backend.calls.set, 1)
end)

test("deleted_or_unreadable_key_after_dispatch_is_uncertain", function()
    local instance, env, backend, before = write_setup()
    backend.set_hook = function(name, value, mode, state)
        state.values[name] = value
        state.missing[name] = true
    end
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    eq(result.observed, json.null)
    eq(result.error.code, "readback_failed")
    eq(result.possibly_changed, true)
    eq(#backend.calls.set, 1)
end)

test("uncertain_outcome_invalidates_the_old_write_guard", function()
    local instance, env, backend, before = write_setup()
    backend.set_codes.TEST_ONLY_bool = 0
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "uncertain")
    backend.set_codes.TEST_ONLY_bool = nil
    backend.values.TEST_ONLY_bool = "0"
    local retry = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    rejected(retry, "stale_revision")
    eq(retry.dispatched, false)
    eq(#backend.calls.set, 1, "no retry with an uncertain guard")
    local fresh = get(instance, env, "fixture.boolean")
    if fresh.observation.revision == before.observation.revision then
        fail("a retained guard must be minted again after uncertain dispatch")
    end
end)

test("external_writer_between_observations_is_stale", function()
    local instance, env, backend, before = write_setup()
    backend.values.TEST_ONLY_bool = "1"
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(false), expected_revision = before.observation.revision})
    rejected(result, "stale_revision")
    eq(result.dispatched, false)
    no_set(backend)
end)

test("missing_backend_on_write_and_sws_modes_are_disqualified", function()
    local sws = fixtures.entry({key = "fixture.sws.persist", native_name = "TEST_ONLY_sws",
        provider = "sws", type_spec = {type = "integer", minimum = "-100", maximum = "100"},
        failure_sentinel = "-101", modes = {"runtime", "persist"}})
    local env = make_env({entries = {sws}})
    local built, instance = pcall(construct, env)
    if not built then return end
    local read_ok, read = call(instance, "get_preference", {key = "fixture.sws.persist"}, target(env))
    if read_ok and read.status == "ok" then
        local result = set(instance, env, {key = "fixture.sws.persist", mode = "persist",
            value = {type = "integer", value = "6"}, expected_revision = read.observation.revision})
        rejected(result, "unsupported_mode")
        eq(result.dispatched, false)
        no_set(env.backend)
    elseif read_ok then
        rejected(read, nil, "malformed SWS persist registry must fail closed")
    end
    no_set(env.backend)
end)

test("sws_runtime_write_uses_typed_backend_and_minimal_surface", function()
    local sws = fixtures.entry({key = "fixture.sws", native_name = "TEST_ONLY_sws",
        provider = "sws", type_spec = {type = "integer", minimum = "-100", maximum = "100"},
        failure_sentinel = "-101", modes = {"runtime"}})
    local env = make_env({entries = {sws}, sws = {ints = {TEST_ONLY_sws = 5}}})
    local built, instance = pcall(construct, env)
    if not built then return end
    local backend = env.backend
    local read_ok, before = call(instance, "get_preference", {key = "fixture.sws"}, target(env))
    if not read_ok or before.status ~= "ok" then
        -- An exact-version SWS fallback is optional. Its absence must not fall
        -- back to a different backend or perform a trial write.
        no_set(backend)
        return
    end
    local result = set(instance, env, {key = "fixture.sws", mode = "runtime",
        value = {type = "integer", value = "6"}, expected_revision = before.observation.revision})
    if result.status == "applied" then
        eq(result.host, {provider = "sws", success = true})
        eq(result.observed.value, {type = "integer", value = "6"})
        eq(#backend.calls.sws_set, 1)
        eq(#backend.calls.set, 0)
    else
        -- A readable runtime entry without a setter must reject rather than
        -- fall back to the core setter.
        rejected(result, "unsupported_mode")
        eq(result.dispatched, false)
        eq(#backend.calls.set, 0)
    end
end)

test("persistence_activation_and_effective_state_are_independent", function()
    local instance, env, backend, before = write_setup()
    local runtime = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(runtime.persistence, "not_requested")
    eq(runtime.effective_state, "unknown")
    eq(runtime.activation, "unknown")

    local next_read = get(instance, env, "fixture.boolean")
    local persist = set(instance, env, {key = "fixture.boolean", mode = "persist",
        value = boolean_value(false), expected_revision = next_read.observation.revision})
    eq(persist.persistence, "acknowledged")
    eq(persist.effective_state, "unknown")
    eq(persist.activation, "restart_host")
    eq(persist.possibly_changed, true)
end)

test("no_global_write_mode_two_or_three_or_project_mutation", function()
    local instance, env, backend, before = write_setup()
    local result = set(instance, env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    eq(result.status, "applied")
    for _, row in ipairs(backend.calls.set) do
        if row.persist ~= 0 and row.persist ~= 1 then
            fail("core setter received disallowed mode " .. tostring(row.persist))
        end
        if row.active_project ~= "project-1" then fail("preference write switched projects") end
    end
    eq(backend.active_project, "project-1")
    eq(backend.project_switches, 0)
    eq(backend.project_mutations, 0)
end)

test("registry_and_session_replacement_invalidate_write_guards", function()
    local env, backend = make_env()
    local instance = construct(env)
    local before = get(instance, env, "fixture.boolean")
    local entries = fixtures.default_entries()
    entries[#entries + 1] = fixtures.entry({key = "fixture.extra", native_name = "TEST_ONLY_extra_b",
        type_spec = {type = "integer", minimum = "0", maximum = "10"}})
    local replacement_env = make_env({backend = backend, entries = entries,
        instance_id = env.instance_id, session_id = env.session_id,
        registry_revision = "registry-replaced"})
    local replacement = construct(replacement_env)
    local stale = set(replacement, replacement_env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    rejected(stale, nil, "registry replacement")
    no_set(backend)

    local session_env = make_env({backend = backend, instance_id = env.instance_id,
        session_id = "fixture-session-new", registry = env.registry})
    local session_instance = construct(session_env)
    local session_stale = set(session_instance, session_env, {key = "fixture.boolean", mode = "runtime",
        value = boolean_value(true), expected_revision = before.observation.revision})
    rejected(session_stale, "stale_revision")
    no_set(backend)
end)

test("integer_and_string_range_boundaries_never_round", function()
    local integer = fixtures.entry({key = "fixture.range", native_name = "TEST_ONLY_integer",
        type_spec = {type = "integer", minimum = "-5", maximum = "5"}, modes = {"runtime"}})
    local instance, env = build({entries = {integer}})
    local before = get(instance, env, "fixture.range")
    local ok_low = set(instance, env, {key = "fixture.range", mode = "runtime",
        value = {type = "integer", value = "-5"}, expected_revision = before.observation.revision})
    eq(ok_low.status, "applied")
    local next_read = get(instance, env, "fixture.range")
    local ok_high = set(instance, env, {key = "fixture.range", mode = "runtime",
        value = {type = "integer", value = "5"}, expected_revision = next_read.observation.revision})
    eq(ok_high.status, "applied")
    local next_next = get(instance, env, "fixture.range")
    for _, text in ipairs({"-6", "6", "5.5", "0x5"}) do
        local result = set(instance, env, {key = "fixture.range", mode = "runtime",
            value = {type = "integer", value = text}, expected_revision = next_next.observation.revision})
        rejected(result, nil, "out of range " .. text)
        eq(result.dispatched, false)
    end
    eq(#env.backend.calls.set, 2)

    local text = fixtures.entry({key = "fixture.bounded", native_name = "TEST_ONLY_text",
        type_spec = {type = "string", max_bytes = 4, allow_empty = false}, modes = {"runtime"}})
    local text_instance, text_env = build({entries = {text}})
    local text_before = get(text_instance, text_env, "fixture.bounded")
    for _, value in ipairs({"", "abcde", "a\0b"}) do
        local result = set(text_instance, text_env, {key = "fixture.bounded", mode = "runtime",
            value = {type = "string", value = value}, expected_revision = text_before.observation.revision})
        rejected(result, nil, "bounded text " .. encode(value))
        eq(result.dispatched, false)
    end
    local valid = set(text_instance, text_env, {key = "fixture.bounded", mode = "runtime",
        value = {type = "string", value = "abcd"}, expected_revision = text_before.observation.revision})
    eq(valid.status, "applied")
end)

test("boolean_enum_empty_host_text_and_negative_zero_are_distinct", function()
    local instance, env, backend = standard()
    local enum_before = get(instance, env, "fixture.enum")
    local empty_enum = set(instance, env, {key = "fixture.enum", mode = "runtime",
        value = {type = "enum", value = "beta"}, expected_revision = enum_before.observation.revision})
    eq(empty_enum.status, "applied")
    eq(backend.calls.set[1].value, "", "enum maps to exact empty host text")
    eq(empty_enum.observed.value, {type = "enum", value = "beta"})

    local number_before = get(instance, env, "fixture.number")
    local negative_zero = set(instance, env, {key = "fixture.number", mode = "runtime",
        value = {type = "number", value = 0.0}, expected_revision = number_before.observation.revision})
    eq(negative_zero.status, "applied")
    local formatted = backend.calls.set[#backend.calls.set].value
    if formatted:sub(1, 1) == "-" then fail("positive zero must not be formatted with a sign") end
end)

test("read_source_and_supported_modes_are_reported_not_selected_by_caller", function()
    local instance, env, backend = standard()
    local result = get(instance, env, "fixture.boolean")
    eq(result.observation.provider, "core")
    eq(result.observation.read_source, "memory")
    length(result.observation.supported_modes, 2)
    truthy(contains(result.observation.supported_modes, "runtime"))
    truthy(contains(result.observation.supported_modes, "persist"))
    local provider_ok, requested_provider = call(instance, "set_preference",
        {key = "fixture.boolean", mode = "runtime", value = boolean_value(true),
            expected_revision = result.observation.revision, provider = "sws"}, target(env))
    rejected_or_raised(provider_ok, requested_provider, "provider override")
    if provider_ok then eq(requested_provider.dispatched, false) end
    no_set(backend)
end)

-- ---------------------------------------------------------------------------
-- Runner
-- ---------------------------------------------------------------------------

local failures = {}
for _, entry in ipairs(tests) do
    local ok, problem = pcall(entry.fn)
    if not ok then
        failures[#failures + 1] = {name = entry.name, error = tostring(problem)}
    end
end

local rows = json.array()
for _, entry in ipairs(tests) do
    rows[#rows + 1] = {name = entry.name, passed = true}
end
for _, failure in ipairs(failures) do
    for _, row in ipairs(rows) do
        if row.name == failure.name then row.passed = false; row.error = failure.error end
    end
end
io.write(json.encode({
    ok = #failures == 0,
    total = #tests,
    passed = #tests - #failures,
    failed = #failures,
    native_leak = NATIVE_LEAK,
    cases = rows,
}), "\n")
if #failures > 0 then os.exit(1) end
