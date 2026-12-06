-- Instance-scoped REAPER application preference registry and guarded writer.
--
-- The shipped registry is empty. This module implements the version-1
-- fail-closed contract from schemas/planned/preferences/*.json and
-- docs/plans/runtime-preferences.md. Production code creates one instance with:
--
--   local preferences = dofile(source_directory .. "mcp_reaper_preferences.lua")
--   local instance = preferences.new({
--       json = json, check = check, common = common,
--       instance_id = instance_id, session_id = session_id, new_id = new_id,
--       registry = preference_registry,
--       host = function() return {ini_path = ..., profile_id = ...,
--           inventory_revision = ..., providers = ...} end,
--   })
--
-- Tests may inject `backend`/`native` and a registry table directly. No MCP
-- tool accepts a native name, backend, registry or project target.

local module = {}

local UINT32 = 4294967296
local INT64_MIN_TEXT = "-9223372036854775808"
local INT64_MAX_TEXT = "9223372036854775807"

local function is_finite(value)
    return type(value) == "number" and value == value and math.abs(value) < math.huge
end

local function is_negative_zero(value)
    return value == 0 and 1 / value == -math.huge
end

local function parse_canonical_int64(text)
    if type(text) ~= "string" or #text < 1 or #text > 20 then return nil end
    if not (text == "0" or text:match("^%-?[1-9][0-9]*$")) then return nil end
    local value = tonumber(text)
    if math.type(value) ~= "integer" then return nil end
    return value
end

local function parse_uint_limbs(text)
    if type(text) ~= "string" or #text < 1 or #text > 20 then return nil end
    if not (text == "0" or text:match("^[1-9][0-9]*$")) then return nil end
    local hi, lo = 0, 0
    for index = 1, #text do
        local digit = text:byte(index) - 48
        local product = lo * 10 + digit
        local carry = product // UINT32
        lo = product % UINT32
        if hi > (UINT32 - 1 - carry) // 10 then return nil end
        hi = hi * 10 + carry
    end
    return hi, lo
end

local function limbs_from_word(word)
    local lo = word & 0xffffffff
    local hi = (word >> 32) & 0xffffffff
    return hi, lo
end

local function word_from_limbs(hi, lo)
    return hi * UINT32 + lo
end

local function format_uint(hi, lo)
    if hi == 0 and lo == 0 then return "0" end
    local digits = {}
    while hi ~= 0 or lo ~= 0 do
        local quotient_hi = hi // 10
        local remainder = hi - quotient_hi * 10
        local combined = remainder * UINT32 + lo
        local quotient_lo = combined // 10
        local digit = combined - quotient_lo * 10
        digits[#digits + 1] = string.char(48 + digit)
        hi, lo = quotient_hi, quotient_lo
    end
    local first, last = 1, #digits
    while first < last do
        digits[first], digits[last] = digits[last], digits[first]
        first, last = first + 1, last - 1
    end
    return table.concat(digits)
end

local function format_number(value)
    return (string.format("%.17g", value):gsub(",", "."))
end

local function parse_host_number(text)
    if type(text) ~= "string" or text == "" or #text > 64 then return nil end
    local cursor = 1
    if text:sub(cursor, cursor) == "-" then cursor = cursor + 1 end
    local first = text:sub(cursor, cursor)
    if first == "0" then
        cursor = cursor + 1
    elseif first:match("[1-9]") then
        cursor = cursor + 1
        while text:sub(cursor, cursor):match("[0-9]") do cursor = cursor + 1 end
    else
        return nil
    end
    if text:sub(cursor, cursor) == "." then
        cursor = cursor + 1
        local start = cursor
        while text:sub(cursor, cursor):match("[0-9]") do cursor = cursor + 1 end
        if cursor == start then return nil end
    end
    local exponent = text:sub(cursor, cursor)
    if exponent == "e" or exponent == "E" then
        cursor = cursor + 1
        local sign = text:sub(cursor, cursor)
        if sign == "+" or sign == "-" then cursor = cursor + 1 end
        local start = cursor
        while text:sub(cursor, cursor):match("[0-9]") do cursor = cursor + 1 end
        if cursor == start then return nil end
    end
    if cursor <= #text then return nil end
    local value = tonumber(text)
    if not is_finite(value) or is_negative_zero(value) then return nil end
    if value == 0 and text:sub(1, 1) == "-" then return nil end
    return value
end

local function valid_utf8_text(value, maximum, allow_empty)
    if type(value) ~= "string" or #value > maximum then return false end
    if not allow_empty and value == "" then return false end
    if value:find("\0", 1, true) then return false end
    return utf8.len(value) ~= nil
end

local function mask_info(width, mask_text)
    local hi, lo = parse_uint_limbs(mask_text)
    if not hi then return nil end
    if width < 64 then
        if hi ~= 0 or lo > (1 << width) - 1 then return nil end
        local word = lo
        if word == 0 or (word & (word - 1)) ~= 0 then return nil end
        for bit = 0, width - 1 do
            if word & (1 << bit) ~= 0 then
                return {hi = 0, lo = lo, word = word, bit = bit}
            end
        end
        return nil
    end
    local word = word_from_limbs(hi, lo)
    if word == 0 or (word & (word - 1)) ~= 0 then return nil end
    for bit = 0, 63 do
        if word & (1 << bit) ~= 0 then
            return {hi = hi, lo = lo, word = word, bit = bit}
        end
    end
    return nil
end

local function parse_bit_word(spec, text)
    if spec.native_signed then
        local value = parse_canonical_int64(text)
        if not value then return nil end
        if spec.width < 64 then
            local limit = 1 << (spec.width - 1)
            if value < -limit or value > limit - 1 then return nil end
            local word = value < 0 and value + (1 << spec.width) or value
            return word, format_uint(0, word)
        end
        local hi, lo = limbs_from_word(value)
        return value, format_uint(hi, lo)
    end
    local hi, lo = parse_uint_limbs(text)
    if not hi then return nil end
    if spec.width < 64 then
        if hi ~= 0 or lo > (1 << spec.width) - 1 then return nil end
        return lo, format_uint(0, lo)
    end
    return word_from_limbs(hi, lo), format_uint(hi, lo)
end

local function bit_text(spec, word)
    if spec.native_signed then
        if spec.width == 64 then return tostring(word) end
        local limit = 1 << spec.width
        local unsigned = word & (limit - 1)
        local sign = 1 << (spec.width - 1)
        return tostring(unsigned >= sign and unsigned - limit or unsigned)
    end
    local hi, lo = limbs_from_word(word)
    if spec.width < 64 then return format_uint(0, word & ((1 << spec.width) - 1)) end
    return format_uint(hi, lo)
end

local function bit_value(spec, word)
    return (word & spec._mask_word) ~= 0
end

local function with_bit(spec, word, enabled)
    local cleared = word & ~spec._mask_word
    if enabled then return cleared | spec._mask_word end
    return cleared
end

-- SWS integer setters receive one signed native integer. A sub-64 signed bit
-- word is stored internally as an unsigned magnitude for public readback, so
-- convert it to the signed canonical value at the setter boundary.
local function bit_native_integer(spec, word)
    if spec.width == 64 then return word end
    local limit = 1 << spec.width
    local unsigned = word & (limit - 1)
    if not spec.native_signed then return unsigned end
    local sign = 1 << (spec.width - 1)
    return unsigned >= sign and unsigned - limit or unsigned
end

-- An SWS failure sentinel must be demonstrably outside every valid native
-- word for the registered width and signedness. The full 64-bit domain is
-- every Lua integer, so no representable SWS sentinel can prove failure there.
local function bit_sentinel_problem(spec, sentinel)
    if spec.width == 64 then
        return "SWS bit_flag width 64 has no representable failure sentinel outside the native domain"
    end
    local minimum, maximum
    if spec.native_signed then
        local limit = 1 << (spec.width - 1)
        minimum, maximum = -limit, limit - 1
    else
        minimum, maximum = 0, (1 << spec.width) - 1
    end
    if sentinel >= minimum and sentinel <= maximum then
        return "SWS sentinel collides with the qualified bit_flag native domain"
    end
end

local function fnv1a64(bytes)
    local hash = 0xcbf29ce484222325
    for index = 1, #bytes do
        hash = (hash ~ bytes:byte(index)) * 0x100000001b3
    end
    return string.format("%016x", hash)
end

local function binary_double(value)
    local packed = string.pack(">d", value)
    return (packed:gsub(".", function(byte) return string.format("%02x", byte:byte()) end))
end

local function canonical_path(path, resource_path)
    if type(path) ~= "string" or path == "" then return nil end
    local windows = package.config:sub(1, 1) == "\\"
    local normalized = path:gsub("\\", "/")
    local prefix
    if normalized:match("^%a:/") then
        prefix = normalized:sub(1, 2):lower()
        normalized = normalized:sub(3)
    elseif normalized:sub(1, 2) == "//" then
        prefix = "//"
        normalized = normalized:sub(3)
    elseif normalized:sub(1, 1) == "/" then
        prefix = "/"
        normalized = normalized:sub(2)
    else
        if type(resource_path) ~= "string" or resource_path == "" then return nil end
        local base = canonical_path(resource_path)
        if not base then return nil end
        return canonical_path(base .. "/" .. normalized)
    end
    local parts = {}
    for segment in normalized:gmatch("[^/]+") do
        if segment == "." then
            -- skip
        elseif segment == ".." then
            if #parts > 0 then table.remove(parts) end
        else
            parts[#parts + 1] = segment
        end
    end
    local result = prefix .. table.concat(parts, "/")
    if windows then result = result:lower() end
    return result
end

local function truncate_message(message)
    if type(message) ~= "string" or message == "" then return "Preference request rejected." end
    if #message <= 1024 then return message end
    return message:sub(1, 1024)
end

local function deep_same(left, right)
    if left == right then return true end
    if type(left) ~= "table" or type(right) ~= "table" then return false end
    for key, value in pairs(left) do
        if not deep_same(value, right[key]) then return false end
    end
    for key in pairs(right) do
        if left[key] == nil then return false end
    end
    return true
end

function module.new(environment)
    assert(type(environment) == "table", "Preference environment must be a table.")
    local json = assert(environment.json, "Preference environment requires mcp_reaper_json.")
    local check = environment.check
    local common = environment.common
    local instance_id = environment.instance_id
    local session_id = environment.session_id
    local new_id = environment.new_id
    local sequence = 0
    local fallback_new_id = function()
        sequence = sequence + 1
        return "preference-token-" .. sequence
    end
    if type(new_id) ~= "function" then new_id = fallback_new_id end

    local function is_null(value)
        return value == json.null
    end

    local function is_array(value)
        if json.is_array(value) then return true end
        if type(value) ~= "table" or value == json.null then return false end
        local count = 0
        for key in pairs(value) do
            if math.type(key) ~= "integer" or key < 1 then return false end
            count = count + 1
        end
        if count == 0 then return true end
        for index = 1, count do if value[index] == nil then return false end end
        return true
    end

    local function as_array(value)
        local result = json.array()
        if type(value) == "table" then
            for index = 1, #value do result[index] = value[index] end
        end
        return result
    end

    local function object(value)
        return json.is_object(value)
    end

    local function valid_evidence_ids(value)
        if not is_array(value) then return false end
        if #value < 1 or #value > 128 then return false end
        local seen = {}
        for _, item in ipairs(value) do
            if type(item) ~= "string" or #item ~= 64 or not item:match("^[0-9a-f]+$") then return false end
            if seen[item] then return false end
            seen[item] = true
        end
        return true
    end

    local function valid_profile_id(value)
        return type(value) == "string" and #value >= 1 and #value <= 160
            and value:match("^[A-Za-z0-9][A-Za-z0-9_.:/-]*$") ~= nil
    end

    local function validate_type_spec(raw)
        if not object(raw) then return nil, "type_spec must be an object" end
        local kind = raw.type
        if kind == "boolean" then
            for key in pairs(raw) do
                if key ~= "type" and key ~= "false_text" and key ~= "true_text" then
                    return nil, "unexpected boolean type field"
                end
            end
            if not valid_utf8_text(raw.false_text, 4096, true) then return nil, "invalid false_text" end
            if not valid_utf8_text(raw.true_text, 4096, true) then return nil, "invalid true_text" end
            if raw.false_text == raw.true_text then return nil, "boolean texts must be distinct" end
            return {type = "boolean", false_text = raw.false_text, true_text = raw.true_text}
        elseif kind == "integer" then
            for key in pairs(raw) do
                if key ~= "type" and key ~= "minimum" and key ~= "maximum" then
                    return nil, "unexpected integer type field"
                end
            end
            local minimum = parse_canonical_int64(raw.minimum)
            local maximum = parse_canonical_int64(raw.maximum)
            if not minimum or not maximum or minimum > maximum then return nil, "invalid integer range" end
            return {type = "integer", minimum = raw.minimum, maximum = raw.maximum,
                _minimum = minimum, _maximum = maximum}
        elseif kind == "number" then
            for key in pairs(raw) do
                if key ~= "type" and key ~= "minimum" and key ~= "maximum" then
                    return nil, "unexpected number type field"
                end
            end
            if not is_finite(raw.minimum) or not is_finite(raw.maximum)
                or is_negative_zero(raw.minimum) or is_negative_zero(raw.maximum)
                or raw.minimum > raw.maximum then
                return nil, "invalid number range"
            end
            return {type = "number", minimum = raw.minimum, maximum = raw.maximum,
                _minimum = raw.minimum, _maximum = raw.maximum}
        elseif kind == "string" then
            for key in pairs(raw) do
                if key ~= "type" and key ~= "max_bytes" and key ~= "allow_empty" then
                    return nil, "unexpected string type field"
                end
            end
            if math.type(raw.max_bytes) ~= "integer" or raw.max_bytes < 1 or raw.max_bytes > 4096 then
                return nil, "invalid string byte bound"
            end
            if type(raw.allow_empty) ~= "boolean" then return nil, "invalid allow_empty" end
            return {type = "string", max_bytes = raw.max_bytes, allow_empty = raw.allow_empty}
        elseif kind == "enum" then
            for key in pairs(raw) do
                if key ~= "type" and key ~= "choices" then return nil, "unexpected enum type field" end
            end
            if not is_array(raw.choices) or #raw.choices < 1 or #raw.choices > 128 then
                return nil, "invalid enum choices"
            end
            local choices, labels, hosts = json.array(), {}, {}
            for _, choice in ipairs(raw.choices) do
                if not object(choice) then return nil, "invalid enum choice" end
                for key in pairs(choice) do
                    if key ~= "value" and key ~= "host_text" then return nil, "unexpected enum choice field" end
                end
                if not valid_utf8_text(choice.value, 128, false) then return nil, "invalid enum label" end
                if not valid_utf8_text(choice.host_text, 4096, true) then return nil, "invalid enum host text" end
                if labels[choice.value] or hosts[choice.host_text] then return nil, "duplicate enum value" end
                labels[choice.value], hosts[choice.host_text] = true, true
                choices[#choices + 1] = {value = choice.value, host_text = choice.host_text}
            end
            return {type = "enum", choices = choices}
        elseif kind == "bit_flag" then
            for key in pairs(raw) do
                if key ~= "type" and key ~= "width" and key ~= "mask" and key ~= "native_signed" then
                    return nil, "unexpected bit_flag type field"
                end
            end
            local width = raw.width
            if width ~= 8 and width ~= 16 and width ~= 32 and width ~= 64 then
                return nil, "invalid bit width"
            end
            if type(raw.native_signed) ~= "boolean" then return nil, "invalid native_signed" end
            local mask = mask_info(width, raw.mask)
            if not mask then return nil, "invalid bit mask" end
            return {type = "bit_flag", width = width, mask = raw.mask, native_signed = raw.native_signed,
                _mask_word = mask.word, _mask_bit = mask.bit, _width = width}
        end
        return nil, "unsupported type"
    end

    local function validate_write_modes(raw, backend)
        if not object(raw) then return nil, "write_modes must be an object" end
        local modes = {}
        for key in pairs(raw) do
            if key ~= "runtime" and key ~= "persist" then return nil, "unsupported write mode" end
        end
        for _, mode in ipairs({"runtime", "persist"}) do
            local value = raw[mode]
            if value ~= nil then
                if not object(value) then return nil, "invalid " .. mode .. " mode" end
                for key in pairs(value) do
                    if key ~= "evidence_ids" and key ~= "activation" and key ~= "durability" then
                        return nil, "unexpected write mode field"
                    end
                end
                if not valid_evidence_ids(value.evidence_ids) then return nil, "invalid write evidence" end
                local activations = {immediate = true, reopen_window = true, restart_subsystem = true,
                    restart_host = true, unknown = true}
                if not activations[value.activation] then return nil, "invalid activation" end
                if mode == "runtime" and value.durability ~= "not_requested" then
                    return nil, "runtime durability must be not_requested"
                end
                if mode == "persist" and value.durability ~= "restart_verified" then
                    return nil, "persist durability must be restart_verified"
                end
                modes[mode] = {evidence_ids = as_array(value.evidence_ids), activation = value.activation,
                    durability = value.durability}
            end
        end
        if is_null(backend.set) or backend.set == false then
            if next(modes) ~= nil then return nil, "read-only backend cannot declare write modes" end
        end
        if backend.provider == "sws" and modes.persist then
            return nil, "SWS writes are runtime-only"
        end
        return modes
    end

    local function validate_backend(raw)
        if not object(raw) then return nil, "backend must be an object" end
        local provider = raw.provider
        if provider == "core" then
            for key in pairs(raw) do
                if key ~= "provider" and key ~= "version" and key ~= "get" and key ~= "set" then
                    return nil, "unexpected core backend field"
                end
            end
            if type(raw.version) ~= "string" or #raw.version < 1 or #raw.version > 96 then
                return nil, "invalid core backend version"
            end
            if raw.get ~= "get_config_var_string" then return nil, "invalid core getter" end
            local set = raw.set
            if set == false or set == nil or is_null(set) then set = json.null
            elseif set ~= "set_config_var_string" then return nil, "invalid core setter" end
            return {provider = "core", version = raw.version, get = raw.get, set = set}
        elseif provider == "sws" then
            for key in pairs(raw) do
                if key ~= "provider" and key ~= "version" and key ~= "get" and key ~= "set"
                    and key ~= "failure_sentinel" and key ~= "global_only_evidence" then
                    return nil, "unexpected SWS backend field"
                end
            end
            if type(raw.version) ~= "string" or #raw.version < 1 or #raw.version > 96 then
                return nil, "invalid SWS backend version"
            end
            if not valid_evidence_ids(raw.global_only_evidence) then
                return nil, "invalid SWS global-only evidence"
            end
            local getter, setter, sentinel
            if raw.get == "SNM_GetIntConfigVar" then
                getter, setter = "SNM_GetIntConfigVar", "SNM_SetIntConfigVar"
                sentinel = parse_canonical_int64(raw.failure_sentinel)
                if not sentinel then return nil, "invalid SWS integer sentinel" end
            elseif raw.get == "SNM_GetDoubleConfigVar" then
                getter, setter = "SNM_GetDoubleConfigVar", "SNM_SetDoubleConfigVar"
                sentinel = raw.failure_sentinel
                if not is_finite(sentinel) or is_negative_zero(sentinel) then
                    return nil, "invalid SWS double sentinel"
                end
            else
                return nil, "invalid SWS getter"
            end
            local set = raw.set
            if set == false or set == nil or is_null(set) then set = json.null
            elseif set ~= setter then return nil, "invalid SWS setter" end
            return {provider = "sws", version = raw.version, get = getter, set = set,
                failure_sentinel = raw.failure_sentinel, _failure_sentinel = sentinel,
                global_only_evidence = as_array(raw.global_only_evidence),
                _int = getter == "SNM_GetIntConfigVar"}
        end
        return nil, "unsupported backend provider"
    end

    local function validate_entry(raw)
        if not object(raw) then return nil, "entry must be an object" end
        local allowed = {key = true, native_name = true, label = true, scope = true,
            scope_evidence_ids = true, read_evidence_ids = true, read_source = true,
            type_spec = true, backend = true, write_modes = true}
        for key in pairs(raw) do
            if not allowed[key] then return nil, "unexpected entry field" end
        end
        if type(raw.key) ~= "string" or #raw.key < 1 or #raw.key > 96
            or not raw.key:match("^[a-z][a-z0-9_.-]*$") then
            return nil, "invalid stable key"
        end
        if type(raw.native_name) ~= "string" or #raw.native_name < 1 or #raw.native_name > 128
            or not raw.native_name:match("^[A-Za-z_][A-Za-z0-9_.]*$") then
            return nil, "invalid native name"
        end
        if not valid_utf8_text(raw.label, 256, false) then return nil, "invalid label" end
        if raw.scope ~= "application" then return nil, "unsupported scope" end
        if not valid_evidence_ids(raw.scope_evidence_ids) then return nil, "invalid scope evidence" end
        if not valid_evidence_ids(raw.read_evidence_ids) then return nil, "invalid read evidence" end
        if raw.read_source ~= "memory" and raw.read_source ~= "ini" and raw.read_source ~= "unknown" then
            return nil, "invalid read source"
        end
        local type_spec, type_problem = validate_type_spec(raw.type_spec)
        if not type_spec then return nil, type_problem end
        local backend, backend_problem = validate_backend(raw.backend)
        if not backend then return nil, backend_problem end
        if backend.provider == "sws" then
            if backend._int and type_spec.type ~= "integer" and type_spec.type ~= "bit_flag" then
                return nil, "SWS integer backend cannot serve this type"
            end
            if not backend._int and type_spec.type ~= "number" then
                return nil, "SWS double backend cannot serve this type"
            end
            if type_spec.type == "integer" then
                local sentinel = backend._failure_sentinel
                if sentinel >= type_spec._minimum and sentinel <= type_spec._maximum then
                    return nil, "SWS sentinel collides with the qualified range"
                end
            elseif type_spec.type == "number" then
                local sentinel = backend._failure_sentinel
                if sentinel >= type_spec._minimum and sentinel <= type_spec._maximum then
                    return nil, "SWS sentinel collides with the qualified range"
                end
            elseif type_spec.type == "bit_flag" then
                local problem = bit_sentinel_problem(type_spec, backend._failure_sentinel)
                if problem then return nil, problem end
            end
        end
        local modes, mode_problem = validate_write_modes(raw.write_modes, backend)
        if not modes then return nil, mode_problem end
        return {key = raw.key, native_name = raw.native_name, label = raw.label, scope = raw.scope,
            scope_evidence_ids = as_array(raw.scope_evidence_ids),
            read_evidence_ids = as_array(raw.read_evidence_ids), read_source = raw.read_source,
            type_spec = type_spec, backend = backend, write_modes = modes}
    end

    local function public_entry(entry)
        local type_spec = {}
        for key, value in pairs(entry.type_spec) do
            if key:sub(1, 1) ~= "_" then type_spec[key] = value end
        end
        if type_spec.choices then type_spec.choices = as_array(type_spec.choices) end
        local backend = {}
        for key, value in pairs(entry.backend) do
            if key:sub(1, 1) ~= "_" then backend[key] = value end
        end
        if backend.global_only_evidence then backend.global_only_evidence = as_array(backend.global_only_evidence) end
        if backend.set == nil then backend.set = json.null end
        local modes = {}
        for _, mode in ipairs({"runtime", "persist"}) do
            if entry.write_modes[mode] then
                modes[mode] = {evidence_ids = as_array(entry.write_modes[mode].evidence_ids),
                    activation = entry.write_modes[mode].activation,
                    durability = entry.write_modes[mode].durability}
            end
        end
        return {key = entry.key, native_name = entry.native_name, label = entry.label,
            scope = entry.scope, scope_evidence_ids = as_array(entry.scope_evidence_ids),
            read_evidence_ids = as_array(entry.read_evidence_ids), read_source = entry.read_source,
            type_spec = type_spec, backend = backend, write_modes = modes}
    end

    local function same_mode_shape(left, right)
        for _, mode in ipairs({"runtime", "persist"}) do
            local a, b = left[mode], right[mode]
            if (a == nil) ~= (b == nil) then return false end
            if a and (a.activation ~= b.activation or a.durability ~= b.durability) then return false end
        end
        return true
    end

    local function validate_registry(raw)
        if not object(raw) then return nil, "registry must be an object" end
        local allowed = {schema_version = true, profile_id = true, inventory_revision = true,
            registry_revision = true, entries = true}
        for key in pairs(raw) do
            if not allowed[key] then return nil, "unexpected registry field" end
        end
        if raw.schema_version ~= 1 then return nil, "unsupported registry schema version" end
        if not valid_profile_id(raw.profile_id) then return nil, "invalid registry profile" end
        if type(raw.inventory_revision) ~= "string" or #raw.inventory_revision < 1
            or #raw.inventory_revision > 512 then
            return nil, "invalid inventory revision"
        end
        if type(raw.registry_revision) ~= "string" or #raw.registry_revision < 1
            or #raw.registry_revision > 512 then
            return nil, "invalid registry revision"
        end
        if not is_array(raw.entries) or #raw.entries > 256 then
            return nil, "registry entries must contain at most 256 rows"
        end
        local entries, by_key, groups = {}, {}, {}
        for index, item in ipairs(raw.entries) do
            local entry, problem = validate_entry(item)
            if not entry then
                return nil, string.format("entry %d: %s", index, problem)
            end
            if by_key[entry.key] then return nil, "duplicate stable key" end
            by_key[entry.key] = entry
            entries[#entries + 1] = entry
            groups[entry.native_name] = groups[entry.native_name] or {}
            table.insert(groups[entry.native_name], entry)
        end
        for native, group in pairs(groups) do
            if #group > 1 then
                local first = group[1]
                if first.type_spec.type == "bit_flag" then
                    for index = 2, #group do
                        local other = group[index]
                        if other.type_spec.type ~= "bit_flag"
                            or other.type_spec.width ~= first.type_spec.width
                            or other.type_spec.native_signed ~= first.type_spec.native_signed
                            or other.read_source ~= first.read_source
                            or not deep_same(other.backend, first.backend) then
                            return nil, "conflicting aliases for one native name"
                        end
                        for prior = 1, index - 1 do
                            if (group[prior].type_spec._mask_word & other.type_spec._mask_word) ~= 0 then
                                return nil, "overlapping bit masks for one native name"
                            end
                        end
                    end
                else
                    for index = 2, #group do
                        local other = group[index]
                        if other.type_spec.type ~= first.type_spec.type
                            or other.read_source ~= first.read_source
                            or other.scope ~= first.scope
                            or not deep_same(other.type_spec, first.type_spec)
                            or not deep_same(other.backend, first.backend)
                            or not same_mode_shape(other.write_modes, first.write_modes) then
                            return nil, "conflicting aliases for one native name"
                        end
                    end
                end
            end
        end
        local ordered = {}
        for key in pairs(by_key) do ordered[#ordered + 1] = key end
        table.sort(ordered)
        return {schema_version = 1, profile_id = raw.profile_id,
            inventory_revision = raw.inventory_revision, registry_revision = raw.registry_revision,
            entries = entries, by_key = by_key, ordered = ordered}
    end

    local function default_registry()
        local source = debug.getinfo(1, "S").source
        local directory = source:match("^@(.*[/\\])") or "./"
        local ok, value = pcall(dofile, directory .. "mcp_reaper_preference_registry.lua")
        if ok and type(value) == "table" then return value end
        return nil
    end

    local function registry_value()
        local value = environment.registry
        if type(value) == "function" then
            local ok, result = pcall(value)
            if not ok then return nil end
            value = result
        end
        if value == nil then value = default_registry() end
        return value
    end

    local function native_backend()
        local api = {available = {}}
        local native = rawget(_G, "reaper")
        if type(native) ~= "table" then return api end
        if type(native.get_config_var_string) == "function" then
            api.get_config_var_string = function(_, name) return native.get_config_var_string(name) end
            api.available.core_get = true
        end
        if type(native.set_config_var_string) == "function" then
            api.set_config_var_string = function(_, name, value, mode)
                return native.set_config_var_string(name, value, mode)
            end
            api.available.core_set = true
        end
        if type(native.SNM_GetIntConfigVar) == "function" then
            api.sws_get_int_config_var = function(_, name, sentinel)
                return native.SNM_GetIntConfigVar(name, sentinel)
            end
            api.available.sws_int = true
        end
        if type(native.SNM_SetIntConfigVar) == "function" then
            api.sws_set_int_config_var = function(_, name, value)
                return native.SNM_SetIntConfigVar(name, value)
            end
        end
        if type(native.SNM_GetDoubleConfigVar) == "function" then
            api.sws_get_double_config_var = function(_, name, sentinel)
                return native.SNM_GetDoubleConfigVar(name, sentinel)
            end
            api.available.sws_double = true
        end
        if type(native.SNM_SetDoubleConfigVar) == "function" then
            api.sws_set_double_config_var = function(_, name, value)
                return native.SNM_SetDoubleConfigVar(name, value)
            end
        end
        if type(native.get_ini_file) == "function" then
            api.get_ini_file = function() return native.get_ini_file() end
        end
        if type(native.GetResourcePath) == "function" then
            api.get_resource_path = function() return native.GetResourcePath() end
        end
        return api
    end

    local backend = environment.backend or environment.native
    if backend == nil then backend = native_backend() end
    assert(type(backend) == "table", "Preference backend must be a table.")

    local function backend_method(names)
        for _, name in ipairs(names) do
            if type(backend[name]) == "function" then return name end
        end
    end

    local function provider_version(provider, host)
        if type(backend.version) == "function" then
            local ok, value = pcall(backend.version, backend, provider)
            if ok and type(value) == "string" and value ~= "" then return value end
            ok, value = pcall(backend.version, provider)
            if ok and type(value) == "string" and value ~= "" then return value end
        end
        local providers = host and host.providers
        if type(providers) == "table" then
            local row = providers[provider]
            if type(row) == "string" then return row end
            if type(row) == "table" and type(row.version) == "string" and row.version ~= "" then
                return row.version
            end
        end
        return nil
    end

    local function resolve_host(registry)
        local source = environment.host
        if type(source) == "function" then
            local ok, value = pcall(source)
            if not ok or type(value) ~= "table" then return nil, "The host preference profile is unavailable." end
            source = value
        elseif type(source) ~= "table" then
            source = {}
        end
        local ini_path = source.ini_path
        if ini_path == nil or is_null(ini_path) then
            if type(backend.get_ini_file) == "function" then
                local ok, value = pcall(backend.get_ini_file, backend)
                if ok and type(value) == "string" and value ~= "" then ini_path = value end
            end
        end
        local profile_id = source.profile_id
        if profile_id == nil or is_null(profile_id) or profile_id == "" then
            profile_id = backend.profile_id
        end
        if profile_id == nil or is_null(profile_id) or profile_id == "" then profile_id = registry.profile_id end
        local inventory_revision = source.inventory_revision
        if inventory_revision == nil or is_null(inventory_revision) or inventory_revision == "" then
            inventory_revision = backend.inventory_revision
        end
        if inventory_revision == nil or is_null(inventory_revision) or inventory_revision == "" then
            inventory_revision = registry.inventory_revision
        end
        if type(ini_path) ~= "string" or ini_path == "" then
            return nil, "The active REAPER INI identity is unavailable."
        end
        if type(profile_id) ~= "string" or profile_id == "" then
            return nil, "The preference profile identity is unavailable."
        end
        if type(inventory_revision) ~= "string" or inventory_revision == "" then
            return nil, "The preference inventory revision is unavailable."
        end
        local resource_path = source.resource_path
        if resource_path == nil and type(backend.get_resource_path) == "function" then
            local ok, value = pcall(backend.get_resource_path, backend)
            if ok then resource_path = value end
        end
        local providers = source.providers
        if providers == nil and type(environment.providers) == "table" then providers = environment.providers end
        return {ini_path = ini_path, canonical_ini = canonical_path(ini_path, resource_path) or ini_path,
            profile_id = profile_id, inventory_revision = inventory_revision,
            providers = type(providers) == "table" and providers or {}}
    end

    local function method_available(flag, names)
        local declared
        if type(backend.available) == "table" then declared = backend.available[flag] end
        if declared == false then return false end
        local name = backend_method(names)
        if not name then return false end
        return true
    end

    local function version_matches(required, actual)
        if type(actual) ~= "string" or actual == "" then return false end
        if actual == required then return true end
        local suffix = actual:sub(#required + 1)
        return suffix:match("^%-%d") ~= nil and actual:sub(1, #required) == required
    end

    local function provider_available(entry, need_write, host)
        local provider = entry.backend.provider
        local actual = provider_version(provider, host)
        if not version_matches(entry.backend.version, actual) then return false end
        local providers = host and host.providers
        if type(providers) == "table" then
            local row = providers[provider]
            if type(row) == "table" and row.available == false then return false end
        end
        -- host.providers is normalized later; version() is the authoritative
        -- provider qualification source when supplied by the backend.
        if provider == "core" then
            if not method_available("core_get", {"get_config_var_string"}) then return false end
            if need_write and not method_available("core_set", {"set_config_var_string"}) then return false end
        elseif provider == "sws" then
            if entry.backend._int then
                if not method_available("sws_int", {"sws_get_int_config_var", "sws_int"}) then return false end
                if need_write and not method_available("sws_int", {"sws_set_int_config_var", "sws_set_int"}) then
                    return false
                end
            else
                if not method_available("sws_double", {"sws_get_double_config_var", "sws_double"}) then
                    return false
                end
                if need_write and not method_available("sws_double",
                    {"sws_set_double_config_var", "sws_set_double"}) then
                    return false
                end
            end
        else
            return false
        end
        return true
    end

    local function same_value(left, right)
        return deep_same(left, right)
    end

    local function stable(value, output)
        if value == json.null then output[#output + 1] = "null"; return end
        local kind = type(value)
        if kind == "string" then output[#output + 1] = json.quote(value)
        elseif kind == "boolean" then output[#output + 1] = value and "true" or "false"
        elseif kind == "number" then
            if math.type(value) == "integer" then output[#output + 1] = tostring(value)
            else output[#output + 1] = format_number(value) end
        elseif kind == "table" then
            if is_array(value) then
                output[#output + 1] = "["
                for index = 1, #value do
                    if index > 1 then output[#output + 1] = "," end
                    stable(value[index], output)
                end
                output[#output + 1] = "]"
            else
                local keys = {}
                for key in pairs(value) do keys[#keys + 1] = key end
                table.sort(keys)
                output[#output + 1] = "{"
                for index, key in ipairs(keys) do
                    if index > 1 then output[#output + 1] = "," end
                    output[#output + 1] = json.quote(tostring(key))
                    output[#output + 1] = ":"
                    stable(value[key], output)
                end
                output[#output + 1] = "}"
            end
        else
            output[#output + 1] = json.quote("<" .. kind .. ">")
        end
    end

    local function state_revision(registry, host, selected)
        local output = {"preference-registry-v1"}
        stable({profile_id = registry.profile_id, inventory_revision = registry.inventory_revision,
            registry_revision = registry.registry_revision, schema_version = registry.schema_version,
            host = {instance_id = instance_id, session_id = session_id, profile_id = host.profile_id,
                inventory_revision = host.inventory_revision, ini_path = host.ini_path,
                canonical_ini = host.canonical_ini, providers = host.providers}}, output)
        local rows = json.array()
        for _, entry in ipairs(selected) do rows[#rows + 1] = public_entry(entry) end
        stable(rows, output)
        return "prefreg-" .. fnv1a64(table.concat(output))
    end

    local function build_state()
        local raw = registry_value()
        if raw == nil then return nil, {code = "profile_unavailable", message = "The preference registry is unavailable."} end
        local registry, problem = validate_registry(raw)
        if not registry then
            return nil, {code = "profile_unavailable", message = "The preference registry is invalid: " .. tostring(problem)}
        end
        local host, host_problem = resolve_host(registry)
        if not host then
            return nil, {code = "profile_unavailable", message = host_problem}
        end
        local active = #registry.entries == 0 or host.inventory_revision == registry.inventory_revision
        local selected = {}
        if active then
            for _, key in ipairs(registry.ordered) do
                local entry = registry.by_key[key]
                if provider_available(entry, false, host) then selected[#selected + 1] = entry end
            end
        end
        local revision = state_revision(registry, host, selected)
        return {registry = registry, host = host, active = active, selected = selected,
            revision = revision}
    end

    local function scope(state)
        return {instance_id = instance_id, session_id = session_id,
            profile_id = state.host.profile_id, registry_revision = state.revision}
    end

    local function rejected(code, message)
        return {status = "rejected", error = {code = code, message = truncate_message(message)}}
    end

    local function rejected_set(code, message)
        return {status = "rejected", error = {code = code, message = truncate_message(message)},
            dispatched = false}
    end

    local function strict_target(target)
        if not object(target) then return nil, "An explicit instance target is required." end
        for key in pairs(target) do
            if key ~= "instance_id" then
                return nil, "Preference tools accept only target.instance_id."
            end
        end
        if type(target.instance_id) ~= "string" or target.instance_id == "" then
            return nil, "An explicit instance target is required."
        end
        if target.instance_id ~= instance_id then
            return nil, "The request addresses another REAPER instance."
        end
        return true
    end

    local function arguments(args, allowed)
        if not object(args) then return nil, "Invalid preference arguments." end
        for key in pairs(args) do
            if not allowed[key] then return nil, "Unexpected preference argument: " .. tostring(key) end
        end
        return true
    end

    local function known_entry(key)
        local known = environment.known_registry
        if type(known) == "function" then
            local ok, value = pcall(known)
            if ok then known = value end
        end
        if type(known) ~= "table" then return false end
        local rows = known.entries or known
        if is_array(rows) then
            for _, entry in ipairs(rows) do
                if type(entry) == "table" and entry.key == key then return true end
            end
        elseif type(rows) == "table" then
            for map_key, entry in pairs(rows) do
                if type(entry) == "table" and (entry.key == key or map_key == key) then return true end
            end
        end
        return false
    end

    local quarantined = {}

    local function quarantine_key(state, entry)
        return session_id .. "\0" .. state.revision .. "\0" .. entry.key
    end

    local function is_quarantined(state, entry)
        return quarantined[quarantine_key(state, entry)] ~= nil
    end

    local observations, guards = {}, {}

    local function observation_base(state, entry)
        return table.concat({instance_id or "", session_id or "", state.host.profile_id,
            state.host.inventory_revision, state.host.ini_path, state.host.canonical_ini,
            state.revision, entry.key, entry.backend.provider, entry.backend.version,
            entry.backend.get, tostring(entry.backend.set ~= json.null and entry.backend.set or "read-only"),
            entry.read_source}, "\0")
    end

    local function supported_modes(entry)
        local modes = json.array()
        for _, mode in ipairs({"runtime", "persist"}) do
            if entry.write_modes[mode] then modes[#modes + 1] = mode end
        end
        return modes
    end

    local function native_key(decoded)
        if decoded.backend == "core" then return "core:" .. decoded.raw_text end
        if decoded.backend == "sws-int" then return "sws-int:" .. tostring(decoded.native_value) end
        return "sws-double:" .. binary_double(decoded.native_value)
    end

    local function mint(state, entry, decoded, force)
        local base = observation_base(state, entry)
        if force then guards[base] = (guards[base] or 0) + 1 end
        local fingerprint = table.concat({base, tostring(guards[base] or 0), native_key(decoded)}, "\0")
        local record = observations[base]
        local token
        if not force and record and record.fingerprint == fingerprint then
            token = record.token
        else
            token = tostring(new_id()) .. ":" .. fnv1a64(fingerprint)
            observations[base] = {fingerprint = fingerprint, token = token}
        end
        return {key = entry.key, revision = token, value = decoded.value,
            provider = entry.backend.provider, read_source = entry.read_source,
            raw_text = decoded.raw_text or json.null, raw_integer = decoded.raw_integer or json.null,
            supported_modes = supported_modes(entry)}
    end

    local function decode_core(entry, text)
        local spec = entry.type_spec
        if spec.type == "boolean" then
            if text == spec.true_text then return {value = {type = "boolean", value = true}, raw_text = text}
            elseif text == spec.false_text then return {value = {type = "boolean", value = false}, raw_text = text}
            end
            return nil, "unrecognized_value", "The host text is not one of the registered boolean values."
        elseif spec.type == "integer" then
            local value = parse_canonical_int64(text)
            if not value then
                return nil, "unrecognized_value", "The host text is not a canonical signed integer."
            end
            return {value = {type = "integer", value = tostring(value)}, raw_text = text}
        elseif spec.type == "number" then
            local value = parse_host_number(text)
            if not value then return nil, "unrecognized_value", "The host text is not a finite unambiguous number." end
            return {value = {type = "number", value = value}, raw_text = text}
        elseif spec.type == "string" then
            if text:find("\0", 1, true) or utf8.len(text) == nil then
                return nil, "invalid_encoding", "The host text is not NUL-free well-formed UTF-8."
            end
            if #text > spec.max_bytes or (text == "" and not spec.allow_empty) then
                return nil, "unrecognized_value", "The host text is outside the registered string constraints."
            end
            return {value = {type = "string", value = text}, raw_text = text}
        elseif spec.type == "enum" then
            for _, choice in ipairs(spec.choices) do
                if choice.host_text == text then
                    return {value = {type = "enum", value = choice.value}, raw_text = text}
                end
            end
            return nil, "unrecognized_value", "The host text is not a registered enum value."
        elseif spec.type == "bit_flag" then
            local word, raw_integer = parse_bit_word(spec, text)
            if word == nil then
                return nil, "unrecognized_value", "The host text is not a valid word for this bit width."
            end
            return {value = {type = "boolean", value = bit_value(spec, word)}, raw_text = text,
                raw_integer = raw_integer, word = word}
        end
        return nil, "unrecognized_value", "Unsupported preference type."
    end

    local function decode_sws_int(entry, value)
        local spec = entry.type_spec
        if math.type(value) ~= "integer" then
            return nil, "unrecognized_value", "The typed provider did not return an exact integer."
        end
        if spec.type == "integer" then
            return {value = {type = "integer", value = tostring(value)}, native_value = value}
        elseif spec.type == "bit_flag" then
            local word, raw_integer
            if spec.width == 64 then
                word, raw_integer = value, format_uint(limbs_from_word(value))
            elseif spec.native_signed then
                local limit = 1 << (spec.width - 1)
                if value < -limit or value > limit - 1 then
                    return nil, "unrecognized_value", "The typed word is outside the registered width."
                end
                word = value < 0 and value + (1 << spec.width) or value
                raw_integer = format_uint(0, word)
            else
                if value < 0 or value > (1 << spec.width) - 1 then
                    return nil, "unrecognized_value", "The typed word is outside the registered width."
                end
                word, raw_integer = value, format_uint(0, value)
            end
            return {value = {type = "boolean", value = bit_value(spec, word)},
                native_value = value, raw_integer = raw_integer, word = word}
        end
        return nil, "unrecognized_value", "Unsupported SWS integer preference type."
    end

    local function decode_sws_double(entry, value)
        if not is_finite(value) or is_negative_zero(value) then
            return nil, "unrecognized_value", "The typed provider did not return a finite number."
        end
        return {value = {type = "number", value = value}, native_value = value}
    end

    local function read_native(state, entry)
        local backend_spec = entry.backend
        if backend_spec.provider == "core" then
            local ok, success, text = pcall(backend.get_config_var_string, backend, entry.native_name)
            if not ok then return nil, "read_failed", "The host getter raised." end
            if not success then return nil, "read_failed", "The host getter reported failure." end
            if type(text) ~= "string" then
                return nil, "unrecognized_value", "The host getter did not return text."
            end
            if #text > 4096 then return nil, "unrecognized_value", "The host text exceeds the registry limit." end
            if text:find("\0", 1, true) or utf8.len(text) == nil then
                return nil, "invalid_encoding", "The host text is not NUL-free well-formed UTF-8."
            end
            local decoded, code, message = decode_core(entry, text)
            if not decoded then return nil, code, message end
            decoded.backend = "core"
            return decoded
        end
        local getter
        if backend_spec._int then
            getter = backend_method({"sws_get_int_config_var", "sws_int"})
            if not getter then return nil, "provider_unavailable", "The typed provider getter is unavailable." end
            local ok, value = pcall(backend[getter], backend, entry.native_name, backend_spec._failure_sentinel)
            if not ok then return nil, "read_failed", "The typed provider getter raised." end
            if value == backend_spec._failure_sentinel then
                return nil, "read_failed", "The typed provider returned its failure sentinel."
            end
            local decoded, code, message = decode_sws_int(entry, value)
            if not decoded then return nil, code, message end
            decoded.backend = "sws-int"
            return decoded
        end
        getter = backend_method({"sws_get_double_config_var", "sws_double"})
        if not getter then return nil, "provider_unavailable", "The typed provider getter is unavailable." end
        local ok, value = pcall(backend[getter], backend, entry.native_name, backend_spec._failure_sentinel)
        if not ok then return nil, "read_failed", "The typed provider getter raised." end
        if value == backend_spec._failure_sentinel then
            return nil, "read_failed", "The typed provider returned its failure sentinel."
        end
        local decoded, code, message = decode_sws_double(entry, value)
        if not decoded then return nil, code, message end
        decoded.backend = "sws-double"
        return decoded
    end

    local function observe(state, entry, force)
        local decoded, code, message = read_native(state, entry)
        if not decoded then return nil, nil, code, message end
        return mint(state, entry, decoded, force), decoded
    end

    local function requested_value(entry, raw)
        if not object(raw) then return nil, "invalid_encoding", "Preference value must be a typed object." end
        for key in pairs(raw) do
            if key ~= "type" and key ~= "value" then
                return nil, "invalid_encoding", "Unexpected preference value field."
            end
        end
        local spec = entry.type_spec
        local expected_type = spec.type == "bit_flag" and "boolean" or spec.type
        if raw.type ~= expected_type then
            return nil, "type_mismatch", "The preference value type does not match the registry."
        end
        if spec.type == "boolean" then
            if type(raw.value) ~= "boolean" then
                return nil, "type_mismatch", "Boolean preferences require a boolean value."
            end
            return {value = {type = "boolean", value = raw.value},
                native_text = raw.value and spec.true_text or spec.false_text}
        elseif spec.type == "integer" then
            local value = parse_canonical_int64(raw.value)
            if not value then
                return nil, "invalid_encoding", "Integer preferences require canonical signed decimal text."
            end
            if value < spec._minimum or value > spec._maximum then
                return nil, "out_of_range", "The integer is outside the registered range."
            end
            return {value = {type = "integer", value = tostring(value)},
                native_text = tostring(value), native_value = value, int_value = value}
        elseif spec.type == "number" then
            if type(raw.value) ~= "number" or not is_finite(raw.value) or is_negative_zero(raw.value) then
                return nil, "invalid_encoding", "Number preferences require a finite non-negative-zero number."
            end
            if raw.value < spec._minimum or raw.value > spec._maximum then
                return nil, "out_of_range", "The number is outside the registered range."
            end
            return {value = {type = "number", value = raw.value}, native_text = format_number(raw.value),
                native_value = raw.value}
        elseif spec.type == "string" then
            local value = raw.value
            if type(value) ~= "string" then
                return nil, "type_mismatch", "String preferences require a string value."
            end
            if value:find("\0", 1, true) or utf8.len(value) == nil then
                return nil, "invalid_encoding", "String preferences require NUL-free well-formed UTF-8."
            end
            if #value > spec.max_bytes then
                return nil, "out_of_range", "The string exceeds the registered byte bound."
            end
            if value == "" and not spec.allow_empty then
                return nil, "invalid_encoding", "The registered string does not allow an empty value."
            end
            return {value = {type = "string", value = value}, native_text = value}
        elseif spec.type == "enum" then
            if type(raw.value) ~= "string" then
                return nil, "type_mismatch", "Enum preferences require a public label."
            end
            for _, choice in ipairs(spec.choices) do
                if choice.value == raw.value then
                    return {value = {type = "enum", value = choice.value}, native_text = choice.host_text}
                end
            end
            return nil, "unrecognized_value", "The enum label is not registered."
        elseif spec.type == "bit_flag" then
            if type(raw.value) ~= "boolean" then
                return nil, "type_mismatch", "Bit preferences require a boolean value."
            end
            return {value = {type = "boolean", value = raw.value}}
        end
        return nil, "type_mismatch", "Unsupported preference type."
    end

    local function same_public(entry, left, right)
        if left == nil or right == nil then return false end
        if entry.type_spec.type == "bit_flag" then
            return left.value == right.value
        end
        return left.value == right.value
    end

    local function invalidate(state, entry, decoded)
        local base = observation_base(state, entry)
        guards[base] = (guards[base] or 0) + 1
        if decoded then return mint(state, entry, decoded, true) end
        return nil
    end

    local function dispatch_core(entry, native_text, persistence_mode)
        local ok, code = pcall(backend.set_config_var_string, backend, entry.native_name, native_text, persistence_mode)
        if not ok then
            return {acknowledged = false, exception = truncate_message(tostring(code)),
                host = {provider = "core", exception = truncate_message(tostring(code))}}
        end
        if math.type(code) ~= "integer" then
            return {acknowledged = false, undocumented = true,
                host = {provider = "core", return_code = 0},
                message = "The host setter did not return an integer code."}
        end
        return {acknowledged = code == 1, code = code,
            host = {provider = "core", return_code = code}}
    end

    local function dispatch_sws(entry, native_text)
        local method
        if entry.backend._int then method = backend_method({"sws_set_int_config_var", "sws_set_int"})
        else method = backend_method({"sws_set_double_config_var", "sws_set_double"}) end
        if not method then
            return {acknowledged = false, undocumented = true,
                host = {provider = "sws", success = false}}
        end
        local ok, success = pcall(backend[method], backend, entry.native_name, native_text)
        if not ok then
            return {acknowledged = false, exception = truncate_message(tostring(success)),
                host = {provider = "sws", exception = truncate_message(tostring(success))}}
        end
        return {acknowledged = success == true, success = success == true,
            host = {provider = "sws", success = success == true}}
    end

    local function lookup(state, args)
        local key = args.key
        if type(key) ~= "string" or key == "" or #key > 96 then
            return nil, nil, rejected("unknown_key", "Provide a stable registered preference key.")
        end
        local entry = state.registry.by_key[key]
        if not entry then
            if known_entry(key) then
                return nil, nil, rejected("profile_mismatch", "This key is registered for another REAPER profile.")
            end
            return nil, nil, rejected("unknown_key", "The preference key is not in the registry.")
        end
        if not state.active then
            return nil, nil, rejected("profile_mismatch", "The registered key belongs to another inventory profile.")
        end
        return entry
    end

    local function rejection_with_dispatch(failure)
        return {status = "rejected", error = failure.error, dispatched = false}
    end

    local handlers = {}

    function handlers.list_preferences(args, target)
        local target_ok, target_problem = strict_target(target)
        if not target_ok then return rejected("profile_unavailable", target_problem) end
        local args_ok, args_problem = arguments(args, {query = true, offset = true, limit = true,
            expected_registry_revision = true})
        if not args_ok then return rejected("invalid_encoding", args_problem) end
        local query = args.query or ""
        if type(query) ~= "string" or #query > 128 or utf8.len(query) == nil then
            return rejected("invalid_encoding", "Preference query must be at most 128 bytes of UTF-8.")
        end
        local offset = args.offset or 0
        if math.type(offset) ~= "integer" or offset < 0 or offset > 256 then
            return rejected("invalid_encoding", "Preference offset must be an integer from 0 through 256.")
        end
        local limit = args.limit or 32
        if math.type(limit) ~= "integer" or limit < 1 or limit > 64 then
            return rejected("invalid_encoding", "Preference limit must be an integer from 1 through 64.")
        end
        local expected = args.expected_registry_revision
        if expected ~= nil and (type(expected) ~= "string" or expected == "" or #expected > 512) then
            return rejected("registry_changed", "Invalid expected registry revision.")
        end
        local state, problem = build_state()
        if not state then return rejected(problem.code, problem.message) end
        if not state.active then
            return rejected("profile_mismatch", "The preference registry belongs to another inventory profile.")
        end
        if offset > 0 and expected == nil then
            return rejected("registry_changed", "Provide expected_registry_revision for subsequent pages.")
        end
        if expected ~= nil and expected ~= state.revision then
            return rejected("registry_changed", "The preference registry changed. Read the first page again.")
        end
        local snapshots = handlers._snapshots
        if not snapshots then
            snapshots = {}
            handlers._snapshots = snapshots
        end
        local snapshot
        if offset == 0 then
            local rows = {}
            local wanted = query:gsub("[A-Z]", function(char) return char:lower() end)
            for _, entry in ipairs(state.selected) do
                local haystack_key = entry.key:gsub("[A-Z]", function(char) return char:lower() end)
                local haystack_label = entry.label:gsub("[A-Z]", function(char) return char:lower() end)
                if haystack_key:find(wanted, 1, true) or haystack_label:find(wanted, 1, true) then
                    rows[#rows + 1] = public_entry(entry)
                end
            end
            snapshot = {query = query, entries = rows, total = #rows, limit = limit}
            snapshots[state.revision] = snapshot
        else
            snapshot = snapshots[state.revision]
            if not snapshot then
                return rejected("registry_changed", "The first page is no longer available. Read it again.")
            end
            if snapshot.query ~= query then
                return rejected("registry_changed", "Keep the same query while paging.")
            end
            if args.limit == nil then limit = snapshot.limit end
        end
        local entries = json.array()
        local total = snapshot.total
        local last = math.min(total, offset + limit)
        for index = offset + 1, last do entries[#entries + 1] = snapshot.entries[index] end
        local next_offset = offset + #entries
        if next_offset >= total then next_offset = json.null end
        return {status = "ok", scope = scope(state), inventory_revision = state.host.inventory_revision,
            offset = offset, total = total, next_offset = next_offset, entries = entries}
    end

    function handlers.get_preference(args, target)
        local target_ok, target_problem = strict_target(target)
        if not target_ok then return rejected("profile_unavailable", target_problem) end
        local args_ok, args_problem = arguments(args, {key = true})
        if not args_ok then return rejected("invalid_encoding", args_problem) end
        local state, problem = build_state()
        if not state then return rejected(problem.code, problem.message) end
        local entry, _, failure = lookup(state, args)
        if not entry then return failure end
        if is_quarantined(state, entry) then
            return rejected("scope_unqualified", "The host reported a project-scoped variable; this entry is quarantined.")
        end
        if not provider_available(entry, false, state.host) then
            return rejected("provider_unavailable", "The registered preference backend is unavailable.")
        end
        local observation, _, code, message = observe(state, entry, false)
        if not observation then return rejected(code, message) end
        return {status = "ok", scope = scope(state), observation = observation}
    end

    function handlers.set_preference(args, target)
        local target_ok, target_problem = strict_target(target)
        if not target_ok then return rejected_set("profile_unavailable", target_problem) end
        local args_ok, args_problem = arguments(args, {key = true, mode = true, value = true,
            expected_revision = true})
        if not args_ok then return rejected_set("invalid_encoding", args_problem) end
        local mode = args.mode
        if mode ~= "runtime" and mode ~= "persist" then
            return rejected_set("unsupported_mode", "Mode must be runtime or persist.")
        end
        local state, problem = build_state()
        if not state then return rejected_set(problem.code, problem.message) end
        local entry, _, failure = lookup(state, args)
        if not entry then return rejection_with_dispatch(failure) end
        if is_quarantined(state, entry) then
            return rejected_set("scope_unqualified", "The host reported a project-scoped variable; this entry is quarantined.")
        end
        if not entry.write_modes[mode] then
            return rejected_set("unsupported_mode", "The registered key does not support this write mode.")
        end
        if not provider_available(entry, true, state.host) then
            return rejected_set("provider_unavailable", "The registered preference backend is unavailable.")
        end
        local requested, code, message = requested_value(entry, args.value)
        if not requested then return rejected_set(code, message) end
        local previous, decoded, read_code, read_message = observe(state, entry, false)
        if not previous then return rejected_set(read_code, read_message) end
        local expected = args.expected_revision
        if type(expected) ~= "string" or expected == "" or expected ~= previous.revision then
            return rejected_set("stale_revision", "Read this preference again; the observation revision is stale.")
        end
        if mode == "runtime" and same_public(entry, previous.value, requested.value) then
            return {status = "unchanged", scope = scope(state), key = entry.key, mode = mode,
                previous = previous, requested = requested.value, observed = previous,
                host = json.null, persistence = "not_requested",
                activation = entry.write_modes[mode].activation, effective_state = "unknown",
                possibly_changed = false}
        end

        local native_text = requested.native_text
        local native_value = requested.native_value
        if entry.type_spec.type == "bit_flag" then
            local new_word = with_bit(entry.type_spec, decoded.word, requested.value.value)
            native_text = bit_text(entry.type_spec, new_word)
            native_value = bit_native_integer(entry.type_spec, new_word)
        end
        local persistence_mode = mode == "persist" and 1 or 0
        local dispatched
        if entry.backend.provider == "core" then
            dispatched = dispatch_core(entry, native_text, persistence_mode)
        else
            dispatched = dispatch_sws(entry, native_value)
        end
        local observed, observed_decoded, verify_code, verify_message = observe(state, entry, false)
        local expected_value = requested.value
        local preserves_other_bits = true
        if entry.type_spec.type == "bit_flag" and observed_decoded then
            local mask = entry.type_spec._mask_word
            preserves_other_bits = (decoded.word & ~mask) == (observed_decoded.word & ~mask)
        end
        local verified = observed ~= nil and same_public(entry, observed.value, expected_value)
            and preserves_other_bits
        if dispatched.acknowledged and verified then
            return {status = "applied", scope = scope(state), key = entry.key, mode = mode,
                previous = previous, requested = requested.value, observed = observed,
                host = dispatched.host, persistence = mode == "persist" and "acknowledged" or "not_requested",
                activation = entry.write_modes[mode].activation, effective_state = "unknown",
                possibly_changed = true}
        end

        local error_code, error_message
        if dispatched.exception then
            error_code, error_message = "ambiguous_outcome", "The native setter raised; the outcome is uncertain."
        elseif entry.backend.provider == "core" and dispatched.code == 2 then
            error_code, error_message = "scope_mismatch", "The host reported a project-scoped variable."
            quarantined[quarantine_key(state, entry)] = true
        elseif entry.backend.provider == "core" and dispatched.code == 0 then
            error_code, error_message = "native_rejected", "The native setter reported failure."
        elseif dispatched.undocumented then
            error_code, error_message = "ambiguous_outcome", dispatched.message or "The host returned an undocumented result."
        elseif entry.backend.provider == "sws" and not dispatched.acknowledged then
            error_code, error_message = "ambiguous_outcome", "The typed setter did not acknowledge success."
        elseif observed == nil then
            error_code, error_message = "readback_failed", verify_message or "The post-write read failed."
        else
            error_code, error_message = "readback_mismatch", "The post-write value or unrelated bits do not match."
        end
        if entry.backend.provider == "core" and dispatched.code ~= nil and dispatched.code ~= 1
            and dispatched.code ~= 0 and dispatched.code ~= 2 and not dispatched.undocumented then
            -- Never dispatch a second backend after an undocumented native code.
            error_code, error_message = "ambiguous_outcome", "The host returned an undocumented result code."
        end
        if observed then observed = invalidate(state, entry, observed_decoded)
        else invalidate(state, entry, nil) end
        return {status = "uncertain", scope = scope(state), key = entry.key, mode = mode,
            previous = previous, requested = requested.value, observed = observed or json.null,
            host = dispatched.host,
            persistence = mode == "persist" and (dispatched.code == 1 and "acknowledged" or "unknown")
                or "not_requested",
            activation = entry.write_modes[mode].activation, effective_state = "unknown",
            possibly_changed = true, error = {code = error_code, message = truncate_message(error_message)}}
    end

    local instance = {handlers = handlers}
    for name, handler in pairs(handlers) do
        if name ~= "_snapshots" then instance[name] = handler end
    end
    return instance
end

-- Qualification records are not eligibility by themselves. This helper is
-- intentionally conservative: a required check must be exactly "pass" and a
-- qualified persist record must contain every restart check. It never infers
-- restart durability from a setter acknowledgment or an INI match.
local qualification_checks = {
    read = {"isolated_ini", "label_and_codec", "global_scope", "project_collision_absent", "baseline_read"},
    runtime = {"isolated_ini", "label_and_codec", "global_scope", "project_collision_absent", "baseline_read",
        "second_project_unchanged", "accepted_bounds", "invalid_rejected", "independent_effect",
        "postwrite_read", "restored"},
    persist = {"isolated_ini", "label_and_codec", "global_scope", "project_collision_absent", "baseline_read",
        "second_project_unchanged", "accepted_bounds", "invalid_rejected", "independent_effect",
        "postwrite_read", "restored", "normal_restart_read", "effective_after_restart",
        "restored_after_restart"},
}

function module.validate_qualification(record)
    if type(record) ~= "table" or record.schema_version ~= 1 then
        return false, "invalid qualification record"
    end
    if record.status ~= "qualified" then
        return false, "qualification status is " .. tostring(record.status)
    end
    local required = qualification_checks[record.mode]
    if not required then return false, "invalid qualification mode" end
    if type(record.checks) ~= "table" then return false, "missing qualification checks" end
    for _, name in ipairs(required) do
        if record.checks[name] ~= "pass" then
            return false, name .. " is not pass"
        end
    end
    local evidence = record.evidence_ids
    if type(evidence) ~= "table" or #evidence < 1 then return false, "missing qualification evidence" end
    for _, item in ipairs(evidence) do
        if type(item) ~= "string" or #item ~= 64 or not item:match("^[0-9a-f]+$") then
            return false, "invalid qualification evidence digest"
        end
    end
    if type(record.profile_path_digest) ~= "string" or #record.profile_path_digest ~= 64 then
        return false, "invalid profile path digest"
    end
    return true
end

return module
