local check, common, resources = ...
local adapters = {}
local names = {}
local max_buffer_size = 262144
local accessor_kind, fast_string_kind = "reaper.audio_accessor", "sws.fast_string"
local blocked = {}

-- Provider descriptors are reviewed bindings, not a list of arbitrary callable names.
-- A descriptor only enables the exactly-shaped operation it names. Manifests and help
-- declarations never create one of these records.
local descriptor_definitions = {}

local function exports(functions, provider)
    for _, name in ipairs(functions) do
        local value = provider and provider[name] or reaper[name]
        if type(value) ~= "function" then return false end
    end
    return true
end

local function bind(spec, functions)
    for _, name in ipairs(functions) do names[name] = spec end
    return functions
end

local function integer(value, minimum, maximum)
    if type(value) == "number" then
        value = math.type(value) == "integer" and value or math.tointeger(value)
    end
    return type(value) == "number" and math.type(value) == "integer"
        and value >= minimum and value <= maximum
end

-- Compare a product without ever creating an overflowing intermediate value.
local function bounded_product(factors, limit)
    check(integer(limit, 0, 0x7fffffffffffffff), "Invalid buffer unit limit.")
    local product = 1
    for _, factor in ipairs(factors) do
        check(integer(factor, 0, 0x7fffffffffffffff), "Buffer capacity factors must be nonnegative integers.")
        if product ~= 0 then
            check(factor <= limit // product, "The buffer capacity exceeds the adapter limit.")
            product = product * factor
        end
    end
    return product
end

local function safe_length(value)
    if type(value) ~= "number" then return end
    local number = math.type(value) == "integer" and value or math.tointeger(value)
    return type(number) == "number" and math.type(number) == "integer" and number >= 0 and number or nil
end

local function reaper_array(value)
    local metatable = type(value) == "userdata" and getmetatable(value)
        or type(value) == "table" and getmetatable(value)
    return metatable ~= nil and metatable.__name == "reaper.array" and safe_length(#value)
end

local function required_capacity(spec, input)
    local required = spec.required_capacity
    if required.kind == "constant" then return required.value end
    if required.kind == "input_length" then
        local value = input[required.arg]
        check(type(value) == "string", "The adapter requires an explicit input string.")
        return #value
    end
    check(required.kind == "product", "Unsupported buffer capacity rule.")
    local factors = {}
    for index, arg in ipairs(required.factors) do
        local value = input[arg]
        check(integer(value, 0, 0x7fffffffffffffff), "Buffer capacity arguments must be nonnegative integers.")
        factors[index] = value
    end
    return bounded_product(factors, spec.maximum_units)
end

local function pending_capacity(spec, input)
    local capacity = spec.capacity
    if capacity.kind == "length_of_buffer" then
        local buffer = input[spec.buffer_arg]
        if spec.storage == "lua_string" then
            check(type(buffer) == "string", "The adapter requires a Lua string buffer.")
            check(#buffer <= spec.maximum_units, "The supplied string exceeds the adapter's byte limit.")
            return #buffer
        elseif spec.storage == "reaper_array" then
            check(reaper_array(buffer), "The adapter requires a reaper.array buffer.")
            return safe_length(#buffer)
        end
        check(buffer ~= nil, "The adapter requires a provider object buffer.")
        return safe_length(#buffer) or 0
    end
    check(capacity.kind == "provider_length", "Unsupported provider capacity rule.")
    check(type(reaper[capacity.api]) == "function", "The provider length query is unavailable.")
    local value = reaper[capacity.api](input[capacity.resource_arg])
    check(integer(value, 0, spec.maximum_units), "The provider returned an invalid buffer length.")
    return value
end

-- Runs before any native data operation, allocation or wire copy. A violation must
-- therefore leave the provider call count at zero.
local function preflight_buffer(spec, input)
    local required = required_capacity(spec, input)
    check(required <= spec.maximum_units, "The requested buffer exceeds the adapter's maximum unit count.")
    local available = pending_capacity(spec, input)
    check(available >= required, "The supplied buffer is smaller than the operation requires.")
    if spec.storage == "reaper_array" then
        check(reaper_array(input[spec.buffer_arg]), "The adapter requires a reaper.array buffer.")
    elseif spec.storage == "lua_string" then
        local value = input[spec.buffer_arg]
        check(type(value) == "string", "The adapter requires a Lua string buffer.")
        if spec.nul_policy == "reject_embedded" then
            check(not value:find("\0", 1, true), "The adapter rejects embedded NUL bytes.")
        end
        check(#value <= spec.maximum_units, "The supplied string exceeds the adapter's byte limit.")
    else
        check(input[spec.buffer_arg] ~= nil, "The adapter requires a provider object buffer.")
    end
    return required, available
end

local function public(spec)
    return {id = spec.id, provider = spec.provider, kind = spec.kind}
end

local accessor = {id = "audio_accessor", provider = "reaper", kind = "ownership"}
local samples = {id = "audio_accessor_samples", provider = "reaper", kind = "buffer"}
bind(accessor, {"CreateTakeAudioAccessor", "CreateTrackAudioAccessor", "DestroyAudioAccessor",
    "GetAudioAccessorStartTime", "GetAudioAccessorEndTime", "GetAudioAccessorHash",
    "AudioAccessorStateChanged", "AudioAccessorUpdate", "AudioAccessorValidateState"})
names.GetAudioAccessorSamples = samples

local fast_string = {id = "sws_fast_string", provider = "sws", kind = "ownership"}
local fast_string_buffer = {id = "sws_fast_string_buffer", provider = "sws", kind = "buffer"}
bind(fast_string, {"SNM_CreateFastString", "SNM_DeleteFastString"})
bind(fast_string_buffer, {"SNM_GetFastString", "SNM_GetFastStringLength", "SNM_SetFastString"})
local fast_string_exports = {"SNM_CreateFastString", "SNM_DeleteFastString", "SNM_GetFastString",
    "SNM_GetFastStringLength", "SNM_SetFastString"}

local lifecycle = {id = "native_reascript", provider = "reaper", kind = "callback"}
bind(lifecycle, {"defer", "runloop", "atexit"})
local imgui = {id = "reaimgui_size_callback", provider = "reaimgui", kind = "callback"}
bind(imgui, {"ImGui_CreateFunctionFromEEL", "ImGui_SetNextWindowSizeConstraints"})
local imgui_exports = {"ImGui_CreateContext", "ImGui_ConfigFlags_NoSavedSettings", "ImGui_CreateFunctionFromEEL",
    "ImGui_ValidatePtr", "ImGui_Attach", "ImGui_Detach", "ImGui_SetNextWindowSize",
    "ImGui_SetNextWindowSizeConstraints", "ImGui_Function_GetValue", "ImGui_Begin", "ImGui_End"}

local function descriptor(definition)
    descriptor_definitions[#descriptor_definitions + 1] = definition
    return definition
end

local audio_descriptor = descriptor({
    schema_version = 1,
    adapter_id = "audio_accessor",
    provider_id = "reaper",
    provider_version = "runtime",
    profile_id = "runtime",
    inventory_revision = "runtime",
    required_exports = {
        "CreateTakeAudioAccessor", "CreateTrackAudioAccessor", "DestroyAudioAccessor",
        "ValidatePtr2", "GetTrackGUID", "GetSetMediaItemTakeInfo_String",
        "GetSetMediaItemInfo_String", "GetMediaItemTake_Item", "TakeIsMIDI", "GetMediaItemTake_Source",
        "GetAudioAccessorSamples", "GetAudioAccessorHash",
    },
    resource_kind = accessor_kind,
    lifetime_scope = "bridge_project",
    resource = {
        ownership = "owned",
        constructors = {
            {api = "CreateTakeAudioAccessor", return_slot = 1, owner_arg = 1},
            {api = "CreateTrackAudioAccessor", return_slot = 1, owner_arg = 1},
        },
        validator = {kind = "project_owner_guid", native_owner_type = "MediaTrack*"},
        destroy = {api = "DestroyAudioAccessor", resource_arg = 1},
        cleanup_order = "detach_then_destroy_once",
    },
    buffers = {
        {
            api = "GetAudioAccessorSamples", direction = "out", storage = "reaper_array", unit = "elements",
            buffer_arg = 6, capacity = {kind = "length_of_buffer"},
            required_capacity = {kind = "product", factors = {5, 3}},
            maximum_units = max_buffer_size, nul_policy = "not_applicable",
        },
        {
            api = "GetAudioAccessorHash", direction = "out", storage = "lua_string", unit = "bytes",
            buffer_arg = 2, capacity = {kind = "length_of_buffer"},
            required_capacity = {kind = "constant", value = 0},
            maximum_units = 128, nul_policy = "reject_embedded",
        },
    },
    callback = nil,
    evidence_ids = {},
})

local sample_descriptor = descriptor({
    schema_version = 1,
    adapter_id = "audio_accessor_samples",
    provider_id = "reaper",
    provider_version = "runtime",
    profile_id = "runtime",
    inventory_revision = "runtime",
    required_exports = audio_descriptor.required_exports,
    resource_kind = accessor_kind,
    lifetime_scope = "bridge_project",
    resource = audio_descriptor.resource,
    buffers = {audio_descriptor.buffers[1]},
    callback = nil,
    evidence_ids = {},
})

local sws_descriptor = descriptor({
    schema_version = 1,
    adapter_id = "sws_fast_string",
    provider_id = "sws",
    provider_version = "runtime",
    profile_id = "runtime",
    inventory_revision = "runtime",
    required_exports = fast_string_exports,
    resource_kind = fast_string_kind,
    lifetime_scope = "bridge_project",
    resource = {
        ownership = "owned",
        constructors = {{api = "SNM_CreateFastString", return_slot = 1, owner_arg = 1}},
        validator = {kind = "exclusive_bridge_ownership", invalidation = "only_via_destructor"},
        destroy = {api = "SNM_DeleteFastString", resource_arg = 1},
        cleanup_order = "detach_then_destroy_once",
    },
    buffers = {
        {
            api = "SNM_GetFastString", direction = "out", storage = "lua_string", unit = "bytes",
            buffer_arg = 1, capacity = {kind = "provider_length", api = "SNM_GetFastStringLength", resource_arg = 1},
            required_capacity = {kind = "constant", value = 0},
            maximum_units = max_buffer_size, nul_policy = "reject_embedded",
        },
        {
            api = "SNM_SetFastString", direction = "in", storage = "lua_string", unit = "bytes",
            buffer_arg = 2, capacity = {kind = "length_of_buffer"},
            required_capacity = {kind = "input_length", arg = 2},
            maximum_units = max_buffer_size, nul_policy = "reject_embedded",
        },
    },
    callback = nil,
    evidence_ids = {},
})

local imgui_descriptor = descriptor({
    schema_version = 1,
    adapter_id = "reaimgui_size_callback",
    provider_id = "reaimgui",
    provider_version = "runtime",
    profile_id = "runtime",
    inventory_revision = "runtime",
    required_exports = imgui_exports,
    resource_kind = "reaimgui.function",
    lifetime_scope = "native_script",
    resource = {
        ownership = "borrowed",
        constructors = {{api = "ImGui_CreateFunctionFromEEL", return_slot = 1, owner_arg = 1}},
        validator = {kind = "provider_predicate", api = "ImGui_ValidatePtr"},
        cleanup_order = "detach_then_expire_without_destruction",
    },
    buffers = {},
    callback = {
        execution_state = "owner_native_reascript",
        register_api = "ImGui_Attach",
        callback_arg = 2,
        retain = {"callback", "context"},
        deregister = {kind = "api", api = "ImGui_Detach", resource_arg = 2},
        invocation_probe = "fixture_invocation",
        error_probe = "fixture_failure",
        quiescence_probe = "fixture_detached",
        release_order = "deregister_observe_quiescence_release",
        on_unconfirmed_detach = "retain_until_provider_or_process_shutdown",
    },
    evidence_ids = {},
})

local function fields(value, allowed, label)
    check(type(value) == "table", label .. " must be a table.")
    for key in pairs(value) do
        check(allowed[key], label .. " contains an unknown field: " .. tostring(key))
    end
end

local function text(value, limit, label, pattern)
    check(type(value) == "string" and #value >= 1 and #value <= limit
        and not value:find("%z"), label .. " is invalid.")
    if pattern then check(value:match(pattern), label .. " is invalid.") end
    return value
end

local function list(value, minimum, maximum, label)
    check(type(value) == "table" and #value >= minimum and #value <= maximum, label .. " is invalid.")
    return value
end

local function unique(values, label)
    local seen = {}
    for _, value in ipairs(values) do
        local key = type(value) == "table" and tostring(value) or value
        if type(value) == "table" then
            key = table.concat({tostring(value.api), tostring(value.return_slot), tostring(value.owner_arg),
                tostring(value.buffer_arg), tostring(value.resource_arg)}, ":")
        end
        check(not seen[key], label .. " contains a duplicate.")
        seen[key] = true
    end
end

local function descriptor_error(message)
    error(message, 0)
end

local function check_api(name, export_set, provider, label)
    text(name, 128, label, "^[A-Za-z_][A-Za-z0-9_.]*$")
    check(export_set[name], label .. " is not declared by required_exports: " .. name)
    local source = provider and provider[name] or reaper[name]
    check(type(source) == "function", label .. " is not exported by the installed provider: " .. name)
end

-- Validate a packaged descriptor against a compiled implementation. `environment`
-- may be the real provider table, or a test fixture with the same shape. An optional
-- `signatures` map records ordered argument and result counts for slot checks.
function adapters.validate_descriptor(value, environment)
    environment = environment or {}
    local provider = environment.exports or reaper
    local internal = environment.internal == true
    fields(value, {
        schema_version = true, adapter_id = true, provider_id = true, provider_version = true,
        profile_id = true, inventory_revision = true, required_exports = true, resource_kind = true,
        lifetime_scope = true, resource = true, buffers = true, callback = true, evidence_ids = true,
    }, "Provider descriptor")
    check(value.schema_version == 1, "Provider descriptor schema_version must be 1.")
    text(value.adapter_id, 128, "adapter_id", "^[A-Za-z0-9_.-]+$")
    text(value.provider_id, 128, "provider_id", "^[A-Za-z0-9_.-]+$")
    text(value.provider_version, 96, "provider_version")
    text(value.profile_id, 128, "profile_id", "^[A-Za-z0-9_.:-]+$")
    text(value.inventory_revision, 512, "inventory_revision")
    text(value.resource_kind, 128, "resource_kind", "^[A-Za-z0-9_.-]+$")
    check(value.lifetime_scope == "bridge_project" or value.lifetime_scope == "bridge_job"
        or value.lifetime_scope == "native_script", "Invalid lifetime_scope.")

    local export_set = {}
    for _, name in ipairs(list(value.required_exports, 1, 128, "required_exports")) do
        text(name, 128, "required export", "^[A-Za-z_][A-Za-z0-9_.]*$")
        check(not export_set[name], "required_exports contains a duplicate.")
        check(type(provider[name]) == "function", "required_exports names a missing provider export: " .. name)
        export_set[name] = true
    end

    check(type(value.resource) == "table", "Provider resource must be an object.")
    local resource = value.resource
    local ownership = resource.ownership
    check(ownership == "owned" or ownership == "borrowed", "Unsupported resource ownership.")
    fields(resource, {ownership = true, constructors = true, validator = true, destroy = true,
        cleanup_order = true}, "Provider resource")
    local constructors = list(resource.constructors, 1, 32, "constructors")
    unique(constructors, "constructors")
    local constructor_keys = {}
    for _, constructor in ipairs(constructors) do
        fields(constructor, {api = true, return_slot = true, owner_arg = true}, "Constructor")
        check_api(constructor.api, export_set, provider, "Constructor API")
        check(integer(constructor.return_slot, 1, 256), "Constructor return_slot is invalid.")
        check(constructor.owner_arg == nil or integer(constructor.owner_arg, 1, 256),
            "Constructor owner_arg is invalid.")
        local key = constructor.api .. ":" .. constructor.return_slot .. ":" .. tostring(constructor.owner_arg)
        check(not constructor_keys[key], "A constructor is declared more than once.")
        constructor_keys[key] = true
    end

    check(type(resource.validator) == "table", "A provider resource requires a validator.")
    local validator = resource.validator
    if validator.kind == "provider_predicate" then
        fields(validator, {kind = true, api = true}, "Provider validator")
        check_api(validator.api, export_set, provider, "Validator API")
    elseif validator.kind == "project_owner_guid" then
        fields(validator, {kind = true, native_owner_type = true}, "Provider validator")
        text(validator.native_owner_type, 128, "native_owner_type", "^[A-Za-z_][A-Za-z0-9_]*%*$")
    elseif validator.kind == "exclusive_bridge_ownership" then
        fields(validator, {kind = true, invalidation = true}, "Provider validator")
        check(validator.invalidation == "only_via_destructor", "Invalid ownership invalidation.")
        check(ownership == "owned", "Exclusive ownership must be an owned resource.")
    else
        descriptor_error("Unsupported provider validator.")
    end

    if ownership == "owned" then
        check(type(resource.destroy) == "table", "An owned resource requires a destructor.")
        fields(resource.destroy, {api = true, resource_arg = true}, "Provider destructor")
        check_api(resource.destroy.api, export_set, provider, "Destructor API")
        check(integer(resource.destroy.resource_arg, 1, 256), "Destructor resource_arg is invalid.")
        check(resource.cleanup_order == "detach_then_destroy_once", "An owned resource must destroy once.")
    else
        check(resource.destroy == nil, "A borrowed resource cannot declare a destructor.")
        check(resource.cleanup_order == "detach_then_expire_without_destruction",
            "A borrowed resource expires without destruction.")
    end

    local buffers = list(value.buffers, 0, 32, "buffers")
    local buffer_keys = {}
    local signatures = environment.signatures or {}
    for _, buffer in ipairs(buffers) do
        fields(buffer, {api = true, direction = true, storage = true, unit = true, buffer_arg = true,
            capacity = true, required_capacity = true, maximum_units = true, nul_policy = true}, "Buffer")
        check_api(buffer.api, export_set, provider, "Buffer API")
        check(buffer.direction == "in" or buffer.direction == "out" or buffer.direction == "in_out",
            "Invalid buffer direction.")
        check(buffer.storage == "reaper_array" or buffer.storage == "lua_string"
            or buffer.storage == "provider_object", "Invalid buffer storage.")
        check(buffer.unit == "bytes" or buffer.unit == "elements" or buffer.unit == "sample_frames",
            "Invalid buffer unit.")
        check(integer(buffer.buffer_arg, 1, 256), "Buffer arg is invalid.")
        check(integer(buffer.maximum_units, 1, max_buffer_size), "Buffer maximum_units is invalid.")
        check(buffer.nul_policy == "binary_allowed" or buffer.nul_policy == "reject_embedded"
            or buffer.nul_policy == "not_applicable", "Invalid buffer NUL policy.")
        local key = buffer.api .. ":" .. buffer.buffer_arg
        check(not buffer_keys[key], "The same buffer argument is declared more than once for " .. buffer.api .. ".")
        buffer_keys[key] = true
        check(type(buffer.capacity) == "table" and (buffer.capacity.kind == "length_of_buffer"
            or buffer.capacity.kind == "provider_length"), "Invalid buffer capacity rule.")
        if buffer.capacity.kind == "provider_length" then
            fields(buffer.capacity, {kind = true, api = true, resource_arg = true}, "Buffer capacity")
            check_api(buffer.capacity.api, export_set, provider, "Provider length API")
            check(integer(buffer.capacity.resource_arg, 1, 256), "Provider length resource_arg is invalid.")
        else
            fields(buffer.capacity, {kind = true}, "Buffer capacity")
        end
        check(type(buffer.required_capacity) == "table", "Buffer required_capacity is invalid.")
        if buffer.required_capacity.kind == "input_length" then
            fields(buffer.required_capacity, {kind = true, arg = true}, "Buffer required capacity")
            check(integer(buffer.required_capacity.arg, 1, 256), "Buffer input_length arg is invalid.")
        elseif buffer.required_capacity.kind == "product" then
            fields(buffer.required_capacity, {kind = true, factors = true}, "Buffer required capacity")
            local factors = list(buffer.required_capacity.factors, 1, 4, "Buffer capacity factors")
            unique(factors, "Buffer capacity factors")
            for _, factor in ipairs(factors) do check(integer(factor, 1, 256), "Buffer factor is invalid.") end
        elseif buffer.required_capacity.kind == "constant" then
            fields(buffer.required_capacity, {kind = true, value = true}, "Buffer required capacity")
            check(integer(buffer.required_capacity.value, 0, max_buffer_size), "Buffer constant is invalid.")
        else
            descriptor_error("Unsupported required capacity rule.")
        end
        local signature = signatures[buffer.api]
        if signature then
            check(buffer.buffer_arg <= signature.parameters, "Buffer slot is outside " .. buffer.api .. ".")
            if buffer.required_capacity.kind == "input_length" then
                check(buffer.required_capacity.arg <= signature.parameters, "Capacity slot is outside " .. buffer.api .. ".")
            elseif buffer.required_capacity.kind == "product" then
                for _, arg in ipairs(buffer.required_capacity.factors) do
                    check(arg <= signature.parameters, "Capacity factor slot is outside " .. buffer.api .. ".")
                end
            end
        end
    end

    local callback_value = value.callback
    -- JSON null decodes to the shared empty marker. A real callback descriptor is
    -- never empty, so an empty table is the null form here.
    if type(callback_value) == "table" and next(callback_value) == nil then callback_value = nil end
    if callback_value ~= nil then
        check(value.lifetime_scope == "native_script", "A callback descriptor must be a native-script lifecycle.")
        check(type(callback_value) == "table", "Callback descriptor must be an object or null.")
        local callback = callback_value
        fields(callback, {execution_state = true, register_api = true, callback_arg = true, retain = true,
            deregister = true, invocation_probe = true, error_probe = true, quiescence_probe = true,
            release_order = true, on_unconfirmed_detach = true}, "Callback")
        check(callback.execution_state == "owner_native_reascript", "Callbacks must run in the native owner.")
        check_api(callback.register_api, export_set, provider, "Callback registration API")
        check(integer(callback.callback_arg, 1, 256), "Callback arg is invalid.")
        local retained = list(callback.retain, 1, 3, "Callback retained values")
        unique(retained, "Callback retained values")
        for _, item in ipairs(retained) do
            check(item == "callback" or item == "context" or item == "user_data", "Unknown retained callback value.")
        end
        check(type(callback.deregister) == "table", "Callback deregistration is required.")
        if callback.deregister.kind == "api" then
            fields(callback.deregister, {kind = true, api = true, resource_arg = true}, "Callback deregistration")
            check_api(callback.deregister.api, export_set, provider, "Callback deregistration API")
            check(integer(callback.deregister.resource_arg, 1, 256), "Callback deregistration slot is invalid.")
        elseif callback.deregister.kind == "provider_one_shot" then
            fields(callback.deregister, {kind = true, completion_probe = true}, "Callback deregistration")
            text(callback.deregister.completion_probe, 128, "Callback completion probe", "^[A-Za-z0-9_.-]+$")
        else
            descriptor_error("Unsupported callback deregistration.")
        end
        text(callback.invocation_probe, 128, "Callback invocation probe", "^[A-Za-z0-9_.-]+$")
        text(callback.error_probe, 128, "Callback error probe", "^[A-Za-z0-9_.-]+$")
        text(callback.quiescence_probe, 128, "Callback quiescence probe", "^[A-Za-z0-9_.-]+$")
        check(callback.release_order == "deregister_observe_quiescence_release", "Invalid callback release order.")
        check(callback.on_unconfirmed_detach == "retain_until_provider_or_process_shutdown",
            "Unconfirmed callback detach must retain the owner.")
    end

    local evidence = list(value.evidence_ids, internal and 0 or 1, 128, "evidence_ids")
    for _, identifier in ipairs(evidence) do
        check(type(identifier) == "string" and #identifier == 64 and identifier:match("^[0-9a-f]+$"),
            "Evidence IDs must be lowercase SHA-256 values.")
    end
    if environment.adapter_id then
        check(value.adapter_id == environment.adapter_id, "Descriptor adapter_id does not match the compiled adapter.")
    end
    if environment.provider_id then
        check(value.provider_id == environment.provider_id, "Descriptor provider_id does not match the provider.")
    end
    if environment.provider_version and not internal then
        check(value.provider_version == environment.provider_version,
            "Descriptor provider_version does not match the installed provider.")
    end
    if environment.profile_id then
        check(value.profile_id == environment.profile_id, "Descriptor profile_id does not match the profile.")
    end
    if environment.inventory_revision then
        check(value.inventory_revision == environment.inventory_revision,
            "Descriptor inventory_revision does not match the installed inventory.")
    end
    if environment.signatures then
        local signature = environment.signatures.constructor
        if signature and constructors[1] then
            check(constructors[1].return_slot <= signature.results, "Constructor return slot is outside the signature.")
            check(constructors[1].owner_arg == nil or constructors[1].owner_arg <= signature.parameters,
                "Constructor owner slot is outside the signature.")
        end
        if resource.destroy and environment.signatures[resource.destroy.api] then
            local destroy = environment.signatures[resource.destroy.api]
            check(resource.destroy.resource_arg <= destroy.parameters, "Destructor slot is outside the signature.")
        end
    end
    return value
end

local function signatures_for()
    return {
        CreateTakeAudioAccessor = {parameters = 1, results = 1},
        CreateTrackAudioAccessor = {parameters = 1, results = 1},
        DestroyAudioAccessor = {parameters = 1, results = 0},
        GetAudioAccessorSamples = {parameters = 6, results = 1},
        GetAudioAccessorHash = {parameters = 2, results = 1},
        SNM_CreateFastString = {parameters = 1, results = 1},
        SNM_DeleteFastString = {parameters = 1, results = 0},
        SNM_GetFastString = {parameters = 1, results = 1},
        SNM_GetFastStringLength = {parameters = 1, results = 1},
        SNM_SetFastString = {parameters = 2, results = 1},
        ImGui_CreateFunctionFromEEL = {parameters = 1, results = 1},
        ImGui_Detach = {parameters = 2, results = 0},
        ImGui_Attach = {parameters = 2, results = 0},
        constructor = {parameters = 1, results = 1},
    }
end

local function missing_exports(required, provider)
    local missing = {}
    for _, name in ipairs(required) do
        if type((provider or reaper)[name]) ~= "function" then missing[#missing + 1] = name end
    end
    return missing
end

-- An honest blocked record for a provider that is absent from this installation.
-- A caller must not promote this into qualification evidence.
function adapters.inspect_provider(provider_id, required_exports, provider)
    local missing = missing_exports(required_exports or {}, provider)
    return {provider_id = provider_id, status = #missing == 0 and "available" or "blocked",
        missing_exports = missing}
end

local function validate_local(definition, provider_name)
    local provider = reaper
    local required = definition.required_exports
    if provider_name == "sws" then required = fast_string_exports end
    if provider_name == "reaimgui" then required = imgui_exports end
    local missing = missing_exports(required, provider)
    if #missing > 0 then
        blocked[definition.adapter_id] = "Provider unavailable; missing exports: " .. table.concat(missing, ", ")
        return false
    end
    local ok, problem = pcall(adapters.validate_descriptor, definition, {
        internal = true, exports = provider, signatures = signatures_for(),
        adapter_id = definition.adapter_id, provider_id = definition.provider_id,
    })
    if not ok then
        blocked[definition.adapter_id] = tostring(problem)
        return false
    end
    return true
end

for _, definition in ipairs(descriptor_definitions) do
    validate_local(definition, definition.provider_id)
end

function adapters.callback_available()
    return exports(imgui_exports)
end

-- Preserve the shipped one-shot callback, but record each lifecycle transition in
-- the managed script's private observation journal. The native wrapper supplies
-- mcp.observe_callback; a standalone copy simply leaves the hook nil.
adapters.callback_source = [==[
local function observe(event, fields)
    if mcp and mcp.observe_callback then mcp.observe_callback(event, fields) end
end
local calls, detached, attached, failure = 0, false, false, nil
local context, callback
local function detach_once()
    if not attached then return end
    attached = false
    local ok, problem = pcall(function()
        if reaper.ImGui_ValidatePtr(context, "ImGui_Context*")
            and reaper.ImGui_ValidatePtr(callback, "ImGui_Function*") then
            reaper.ImGui_Detach(context, callback)
        end
    end)
    if not ok then failure = tostring(problem) end
    detached = true
    observe("detached_once", {ok = ok})
    return ok
end
local ok, problem = xpcall(function()
    reaper.atexit(function()
        detach_once()
        observe("exit_guard", {detached = detached, calls = calls, failure = failure})
    end)
    context = reaper.ImGui_CreateContext("MCP size callback", reaper.ImGui_ConfigFlags_NoSavedSettings())
    callback = reaper.ImGui_CreateFunctionFromEEL([[
        calls += 1;
        DesiredSize.x = 260;
    ]])
    observe("constructed", {context_retained = context ~= nil, callback_retained = callback ~= nil})
    -- Treat registration as possibly effective before the native call so the exit
    -- guard still attempts the one proven safe detach if the provider throws.
    attached = true
    reaper.ImGui_Attach(context, callback)
    observe("registered", {callback_arg = 2})
    reaper.ImGui_SetNextWindowSize(context, 240, 104)
    reaper.ImGui_SetNextWindowSizeConstraints(context, 80, 80, 320, 200, callback)
    if reaper.ImGui_Begin(context, "MCP size callback") then reaper.ImGui_End(context) end
    calls = reaper.ImGui_Function_GetValue(callback, "calls")
    observe("invoked", {calls = calls})
    reaper.ImGui_SetNextWindowSize(context, 240, 104)
    reaper.ImGui_SetNextWindowSizeConstraints(context, 80, 80, 320, 200, callback)
    if reaper.ImGui_Begin(context, "MCP size callback") then reaper.ImGui_End(context) end
    local before = reaper.ImGui_Function_GetValue(callback, "calls")
    if before > calls then calls = before; observe("invoked_again", {calls = calls}) end
    if not detach_once() then error(failure or "ReaImGui callback detach failed.", 0) end
    local after_detach = reaper.ImGui_Function_GetValue(callback, "calls")
    -- Repeated native frames after the detach must not invoke the retained callback.
    reaper.ImGui_SetNextWindowSize(context, 240, 104)
    if reaper.ImGui_Begin(context, "MCP size callback") then reaper.ImGui_End(context) end
    local quiescent = reaper.ImGui_Function_GetValue(callback, "calls")
    observe("quiescent_after_detach", {before = after_detach, after = quiescent,
        unchanged = quiescent == after_detach})
    assert(calls >= 1, "ReaImGui did not invoke the size callback.")
    assert(quiescent == after_detach, "ReaImGui invoked the callback after detach.")
    observe("completed", {calls = calls, detached = detached})
end, function(err) return debug.traceback(tostring(err), 2) end)
if not ok then
    detach_once()
    observe("failed", {error = tostring(problem):sub(1, 512), detached = detached})
    error(problem, 0)
end
]==]

function adapters.describe(namespace, name)
    return namespace == "reaper" and names[name] and public(names[name]) or nil
end

-- Rich metadata stays internal so the shipped describe_api response is unchanged.
function adapters.coverage()
    local output = {}
    for index, definition in ipairs(descriptor_definitions) do
        output[index] = {adapter_id = definition.adapter_id, provider_id = definition.provider_id,
            resource_kind = definition.resource_kind, lifetime_scope = definition.lifetime_scope,
            blocked = blocked[definition.adapter_id] or nil,
            buffers = #definition.buffers, callback = definition.callback ~= nil}
    end
    return output
end

function adapters.status()
    local result = {}
    for identifier, reason in pairs(blocked) do result[identifier] = reason end
    return result
end

-- The parent runtime may bind a reviewed compiled descriptor here after checking the
-- installed inventory. It is not a generic API allow-list.
function adapters.register_descriptor(definition, environment)
    adapters.validate_descriptor(definition, environment or {internal = false})
    descriptor_definitions[#descriptor_definitions + 1] = definition
    blocked[definition.adapter_id] = nil
    return definition
end

local function require_args(inputs, count)
    check(inputs.n == count, "The provider adapter requires exactly " .. count .. " wire arguments.")
end

local function fast_text(value)
    check(type(value) == "string" and #value <= max_buffer_size and not value:find("\0", 1, true),
        "SWS fast strings must contain at most 262144 bytes without NUL.")
end

local function create_accessor(project, name, callback, inputs, created)
    require_args(inputs, 1)
    check(type(reaper.DestroyAudioAccessor) == "function", "REAPER did not export the audio accessor destructor.")
    local take = name == "CreateTakeAudioAccessor"
    local owner, native = inputs[1], take and "MediaItem_Take*" or "MediaTrack*"
    check(type(owner) == "userdata" and reaper.ValidatePtr2(project.pointer, owner, native),
        "The audio accessor requires a valid target-project owner handle.")
    local function guid()
        if not take then return reaper.GetTrackGUID(owner) end
        local available, value = reaper.GetSetMediaItemTakeInfo_String(owner, "GUID", "", false)
        return available and value or nil
    end
    local expected = guid()
    check(expected, "REAPER did not supply the audio accessor owner's GUID.")
    local parent = take and reaper.GetMediaItemTake_Item(owner)
    if take then
        check(parent and not reaper.TakeIsMIDI(owner) and reaper.GetMediaItemTake_Source(owner),
            "An audio accessor requires a sampled-audio take.")
        local has_parent_guid, parent_guid = reaper.GetSetMediaItemInfo_String(parent, "GUID", "", false)
        check(has_parent_guid and parent_guid, "REAPER did not supply the audio accessor owner's parent item GUID.")
    end
    return function()
        -- Re-read every owner observation immediately before acquisition as well as
        -- during each later use and sweep.
        check(reaper.ValidatePtr2(project.pointer, owner, native) and guid() == expected
            and (not take or reaper.GetMediaItemTake_Item(owner) == parent),
            "The audio accessor owner changed before acquisition.")
        local value = callback(owner)
        check(value, "REAPER could not create the audio accessor.")
        return (resources.own(project, value, reaper.DestroyAudioAccessor, function()
            return reaper.ValidatePtr2(project.pointer, owner, native) and guid() == expected
                and (not take or reaper.GetMediaItemTake_Item(owner) == parent)
        end, created, false, accessor_kind))
    end
end

local function dispose(entry)
    return function()
        local problem = resources.dispose(entry)
        check(not problem, problem)
    end
end

local function audio_samples(input, callback)
    require_args(input, 6)
    local rate, channels, position, frames, buffer = table.unpack(input, 2, 6)
    check(common.integer(rate, 1000, 768000) and common.integer(channels, 1, 64)
        and common.finite(position) and common.integer(frames, 1, max_buffer_size),
        "Invalid audio sample rate, channels, position or frame count.")
    local required = bounded_product({frames, channels}, max_buffer_size)
    check(reaper_array(buffer) and #buffer >= required,
        "The reaper.array buffer must hold frames × channels samples.")
    return function(...)
        local status = callback(...)
        check(status == 0 or status == 1, "REAPER returned an undocumented audio accessor sample status.")
        return status
    end
end

local function audio_hash(input)
    require_args(input, 2)
    check(type(input[2]) == "string" and #input[2] <= 128 and not input[2]:find("\0", 1, true),
        "The audio accessor hash requires a string buffer of at most 128 bytes.")
end

local function fast_string_length(handle)
    local value = reaper.SNM_GetFastStringLength(handle)
    check(integer(value, 0, max_buffer_size), "SWS returned an invalid fast-string length.")
    return value
end

function adapters.prepare(namespace, name, project, callback, input, created)
    local spec = adapters.describe(namespace, name)
    if spec and (spec.id == accessor.id or spec.id == samples.id) then
        if name == "CreateTakeAudioAccessor" or name == "CreateTrackAudioAccessor" then
            return create_accessor(project, name, callback, input, created)
        end
        local entry = resources.provider_owned(project, input[1], accessor_kind)
        if name == "GetAudioAccessorSamples" then
            return audio_samples(input, callback)
        elseif name == "GetAudioAccessorHash" then
            audio_hash(input)
        else
            require_args(input, 1)
            if name == "DestroyAudioAccessor" then return dispose(entry) end
        end
    elseif spec and (spec.id == fast_string.id or spec.id == fast_string_buffer.id) then
        check(exports(fast_string_exports), "The installed SWS extension does not export the full fast-string adapter.")
        require_args(input, name == "SNM_SetFastString" and 2 or 1)
        if name == "SNM_CreateFastString" then
            fast_text(input[1])
            return function()
                local value = callback(input[1])
                check(value, "SWS could not allocate a fast string.")
                return (resources.own(project, value, reaper.SNM_DeleteFastString, nil, created, false, fast_string_kind))
            end
        end
        local entry = resources.provider_owned(project, input[1], fast_string_kind)
        if name == "SNM_DeleteFastString" then return dispose(entry) end
        if name == "SNM_SetFastString" then
            fast_text(input[2])
            check(fast_string_length(input[1]) <= max_buffer_size, "The SWS fast string exceeds the bridge buffer limit.")
        end
        if name == "SNM_GetFastString" then
            local length = fast_string_length(input[1])
            check(length <= max_buffer_size, "The SWS fast string exceeds the bridge buffer limit.")
            return function(...)
                local value = callback(...)
                check(type(value) == "string" and #value == length and #value <= max_buffer_size,
                    "SWS returned a truncated or ambiguous fast string.")
                check(not value:find("\0", 1, true), "SWS returned an embedded NUL in a text fast string.")
                return value
            end
        end
    end
    return callback
end

-- Exposed for offline contract tests and for a future reviewed provider binding.
adapters.preflight_buffer = preflight_buffer
adapters.bounded_product = bounded_product
adapters.descriptors = descriptor_definitions

return adapters
