-- Independent offline regressions for the preference review ledger P1/P2.
--
-- Run from any directory:
--   lua tests/fixtures/preferences-independent/sws_bit_regression.lua <repo-root>
--
-- This file deliberately uses its own tiny fake backend. It does not import or
-- modify tests/fixtures/preferences/ and never contacts REAPER.

local ROOT = assert(arg[1], "usage: lua sws_bit_regression.lua <repo-root>")
local json = assert(dofile(ROOT .. "/bridge/mcp_reaper_json.lua"))
local module = assert(dofile(ROOT .. "/bridge/mcp_reaper_preferences.lua"))

local function check(condition, message)
    if not condition then error(message or "assertion failed", 0) end
end

local function copy(value)
    if type(value) ~= "table" then return value end
    local result = {}
    for key, item in pairs(value) do result[key] = copy(item) end
    return result
end

local function evidence()
    return string.rep("a", 64)
end

local function runtime_modes()
    return {
        runtime = {
            evidence_ids = {evidence()},
            activation = "unknown",
            durability = "not_requested",
        },
    }
end

local function sws_bit_entry(spec)
    return {
        key = spec.key,
        native_name = spec.native_name,
        label = "Independent SWS bit regression",
        scope = "application",
        scope_evidence_ids = {evidence()},
        read_evidence_ids = {evidence()},
        read_source = "memory",
        type_spec = {
            type = "bit_flag",
            width = spec.width,
            mask = spec.mask,
            native_signed = spec.native_signed,
        },
        backend = {
            provider = "sws",
            version = "fixture",
            get = "SNM_GetIntConfigVar",
            set = "SNM_SetIntConfigVar",
            failure_sentinel = spec.sentinel,
            global_only_evidence = {evidence()},
        },
        write_modes = runtime_modes(),
    }
end

local function new_backend(values, sentinel_values)
    local backend = {
        ini_path = "/tmp/disposable/./reaper.ini",
        profile_id = "independent-profile",
        inventory_revision = "independent-inventory",
        provider_version = "fixture-7.86",
        values = copy(values or {}),
        sws_ints = copy(sentinel_values or {}),
        calls = {get = {}, set = {}, sws_get = {}, sws_set = {}},
        available = {core_get = true, core_set = true, sws_int = true, sws_double = true},
    }

    function backend:get_config_var_string(name)
        self.calls.get[#self.calls.get + 1] = {name = name}
        local value = self.values[name]
        if value == nil then return false, "" end
        return true, tostring(value)
    end

    function backend:set_config_var_string(name, value, persist)
        self.calls.set[#self.calls.set + 1] = {name = name, value = value, persist = persist}
        self.values[name] = value
        return 1
    end

    function backend:sws_get_int_config_var(name, sentinel)
        self.calls.sws_get[#self.calls.sws_get + 1] = {name = name}
        local value = self.sws_ints[name]
        if value == nil then return sentinel end
        return value
    end

    function backend:sws_set_int_config_var(name, value)
        self.calls.sws_set[#self.calls.sws_set + 1] = {name = name, value = value}
        self.sws_ints[name] = value
        return true
    end

    function backend:sws_get_double_config_var(_name, sentinel)
        return sentinel
    end

    function backend:sws_set_double_config_var() return true end
    function backend:get_ini_file() return self.ini_path end
    function backend:version() return self.provider_version end
    return backend
end

local function build(entries, values, sentinel_values)
    local backend = new_backend(values, sentinel_values)
    local sequence = 0
    local environment = {
        json = json,
        check = check,
        common = {},
        instance_id = "independent-instance",
        session_id = "independent-session",
        new_id = function()
            sequence = sequence + 1
            return "independent-revision-" .. sequence
        end,
        registry = {
            schema_version = 1,
            profile_id = backend.profile_id,
            inventory_revision = backend.inventory_revision,
            registry_revision = "independent-registry-1",
            entries = entries,
        },
        host = {
            ini_path = backend.ini_path,
            profile_id = backend.profile_id,
            inventory_revision = backend.inventory_revision,
            providers = {
                core = {version = backend.provider_version, available = true},
                sws = {version = backend.provider_version, available = true},
            },
        },
        backend = backend,
    }
    local instance = module.new(environment)
    return instance, environment, backend, {instance_id = environment.instance_id}
end

local function get(instance, target, key)
    return instance.handlers.get_preference({key = key}, target)
end

local function set(instance, target, key, value, revision)
    return instance.handlers.set_preference({
        key = key,
        mode = "runtime",
        value = {type = "boolean", value = value},
        expected_revision = revision,
    }, target)
end

local function list(instance, target)
    return instance.handlers.list_preferences({}, target)
end

local tests = {}
local function test(name, callback)
    tests[#tests + 1] = {name = name, callback = callback}
end

local function applied_signed_case(width, mask, sentinel, expected_native, expected_raw)
    local name = "TEST_ONLY_SWS_" .. width
    local entry = sws_bit_entry({key = "regression.signed" .. width,
        native_name = name, width = width, mask = mask, native_signed = true, sentinel = sentinel})
    local instance, _, backend, target = build({entry}, {}, {[name] = 0})
    local before = get(instance, target, entry.key)
    check(before.status == "ok", "signed " .. width .. " baseline: " .. json.encode(before))
    local result = set(instance, target, entry.key, true, before.observation.revision)
    check(result.status == "applied", "signed " .. width .. " status: " .. json.encode(result))
    check(#backend.calls.sws_set == 1, "signed " .. width .. " SWS setter count")
    check(backend.calls.sws_set[1].value == expected_native,
        "signed " .. width .. " native value: " .. tostring(backend.calls.sws_set[1].value))
    check(result.observed.raw_integer == expected_raw,
        "signed " .. width .. " raw_integer: " .. tostring(result.observed.raw_integer))
    check(result.observed.value.value == true, "signed " .. width .. " public bit")
    check(#backend.calls.set == 0, "signed " .. width .. " core setter not used")
end

test("sws_signed8_bitflag_setter_uses_signed_native", function()
    applied_signed_case(8, "128", "128", -128, "128")
end)

test("sws_signed16_bitflag_setter_uses_signed_native", function()
    applied_signed_case(16, "32768", "32768", -32768, "32768")
end)

test("sws_signed32_bitflag_setter_uses_signed_native", function()
    applied_signed_case(32, "2147483648", "2147483648", -2147483648, "2147483648")
end)

test("sws_unsigned8_bitflag_setter_keeps_unsigned_magnitude", function()
    local entry = sws_bit_entry({key = "regression.unsigned8", native_name = "TEST_ONLY_SWS_U8",
        width = 8, mask = "128", native_signed = false, sentinel = "-1"})
    local instance, _, backend, target = build({entry}, {}, {TEST_ONLY_SWS_U8 = 0})
    local before = get(instance, target, entry.key)
    check(before.status == "ok", "unsigned8 baseline")
    local result = set(instance, target, entry.key, true, before.observation.revision)
    check(result.status == "applied", "unsigned8 status: " .. json.encode(result))
    check(backend.calls.sws_set[1].value == 128, "unsigned8 native value")
    check(result.observed.raw_integer == "128", "unsigned8 raw_integer")
end)

local function sentinel_case(width, native_signed, mask, sentinel, accepted)
    local entry = sws_bit_entry({key = "regression.sentinel", native_name = "TEST_ONLY_SWS_SENTINEL",
        width = width, mask = mask, native_signed = native_signed, sentinel = sentinel})
    local instance, _, _, target = build({entry})
    local result = list(instance, target)
    if accepted then
        check(result.status == "ok", "sentinel accepted " .. width .. "/" .. tostring(native_signed))
    else
        check(result.status == "rejected",
            "sentinel rejected " .. width .. "/" .. tostring(native_signed) .. ": " .. json.encode(result))
    end
end

test("sws_bitflag_sentinel_width8_signed_domain", function()
    sentinel_case(8, true, "128", "-1", false)
    sentinel_case(8, true, "128", "127", false)
    sentinel_case(8, true, "128", "128", true)
    sentinel_case(8, true, "128", "-129", true)
end)

test("sws_bitflag_sentinel_width8_unsigned_domain", function()
    sentinel_case(8, false, "128", "255", false)
    sentinel_case(8, false, "128", "0", false)
    sentinel_case(8, false, "128", "256", true)
    sentinel_case(8, false, "128", "-1", true)
end)

test("sws_bitflag_sentinel_width16_domains", function()
    sentinel_case(16, true, "32768", "-1", false)
    sentinel_case(16, true, "32768", "32767", false)
    sentinel_case(16, true, "32768", "32768", true)
    sentinel_case(16, false, "32768", "65535", false)
    sentinel_case(16, false, "32768", "65536", true)
end)

test("sws_bitflag_sentinel_width32_domains", function()
    sentinel_case(32, true, "2147483648", "-1", false)
    sentinel_case(32, true, "2147483648", "2147483647", false)
    sentinel_case(32, true, "2147483648", "2147483648", true)
    sentinel_case(32, false, "2147483648", "4294967295", false)
    sentinel_case(32, false, "2147483648", "4294967296", true)
end)

test("sws_bitflag_width64_has_no_representable_sentinel", function()
    sentinel_case(64, true, "9223372036854775808", "0", false)
    sentinel_case(64, true, "9223372036854775808", "-1", false)
    sentinel_case(64, false, "9223372036854775808", "0", false)
    sentinel_case(64, false, "9223372036854775808", "-1", false)
end)

local failures = {}
for _, entry in ipairs(tests) do
    local ok, problem = pcall(entry.callback)
    if ok then
        print("PASS " .. entry.name)
    else
        failures[#failures + 1] = entry.name .. ": " .. tostring(problem)
        print("FAIL " .. entry.name .. ": " .. tostring(problem))
    end
end

if #failures > 0 then
    io.stderr:write(string.format("%d/%d independent preference regressions failed\n",
        #failures, #tests))
    os.exit(1)
end
print(string.format("%d/%d independent preference regressions passed", #tests, #tests))
