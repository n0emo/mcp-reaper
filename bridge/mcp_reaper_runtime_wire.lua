local json, check = ...
local wire = {version = 1}
local max_nodes = 4096
local max_depth = 20
local max_bytes = 128 * 1024
local max_returns = 128

local function hex(value)
    return (value:gsub(".", function(byte) return string.format("%02x", byte:byte()) end))
end

local function unhex(value)
    check(type(value) == "string" and #value % 2 == 0 and not value:find("[^%x]"),
        "Expected a hexadecimal wire value.")
    return (value:gsub("..", function(byte) return string.char(tonumber(byte, 16)) end))
end

local function budget()
    local nodes, bytes = 0, 0
    return function(depth, count)
        nodes, bytes = nodes + 1, bytes + (count or 0)
        check(depth <= max_depth and nodes <= max_nodes and bytes <= max_bytes,
            "Lua values exceed the wire depth, size or node limit.")
    end
end

function wire.encode(values, export, is_reference)
    check(values.n <= max_returns, "Too many Lua return values.")
    local known, sequence, spend = {}, 0, budget()
    local function encode(value, depth)
        local kind = type(value)
        spend(depth, kind == "string" and #value or nil)
        if kind == "nil" then return {type = "nil"} end
        if kind == "boolean" then return {type = "boolean", value = value} end
        if kind == "number" then
            if math.type(value) == "integer" then return {type = "integer", value = tostring(value)} end
            return {type = "float", value = hex(string.pack(">d", value))}
        end
        if kind == "string" then
            if not value:find("\0", 1, true) and utf8.len(value) then
                return {type = "string", value = value}
            end
            return {type = "bytes", value = hex(value)}
        end
        -- Recognized JSON arrays are ordinary data. They must never be exported as
        -- permanent native resource handles merely because they use a metatable.
        local table_value = kind == "table"
            and (getmetatable(value) == nil or json.is_array(value))
            and not (is_reference and is_reference(value))
        if table_value then
            local id = known[value]
            if id then return {type = "ref", id = id} end
            sequence = sequence + 1
            id = tostring(sequence)
            known[value] = id
            local entries = json.array()
            for key, entry in next, value do
                entries[#entries + 1] = {key = encode(key, depth + 1), value = encode(entry, depth + 1)}
            end
            return {type = "table", id = id, entries = entries}
        end
        return {type = "handle", value = export(value)}
    end
    local encoded = json.array()
    for index = 1, values.n do encoded[index] = encode(values[index], 0) end
    return encoded
end

local function fields(value, allowed)
    check(json.is_object(value), "Each Lua wire value must be an object.")
    for key in pairs(value) do check(allowed[key], "Unexpected Lua wire field: " .. key) end
end

local type_only = {type = true}
local with_value = {type = true, value = true}
local with_id = {type = true, id = true}
local with_entries = {type = true, id = true, entries = true}
local pair = {key = true, value = true}

local function valid_id(id)
    check(type(id) == "string" and #id > 0 and #id <= 64, "Invalid Lua wire table ID.")
end

function wire.decode(values, resolve)
    if values == nil then return {n = 0} end
    check(json.is_array(values) and #values <= max_returns, "args must be an array of at most 128 Lua wire values.")
    local seen, definitions, spend = {}, {}, budget()

    local function register(value, depth)
        check(json.is_object(value), "Each Lua wire value must be an object.")
        local kind, payload = value.type, value.value
        local bytes
        if type(payload) == "string" then
            if kind == "string" then bytes = #payload end
            if kind == "bytes" then bytes = #payload / 2 end
        end
        spend(depth, bytes)
        if kind ~= "table" then return end
        fields(value, with_entries)
        valid_id(value.id)
        check(not definitions[value.id], "Duplicate Lua wire table ID.")
        check(json.is_array(value.entries), "Lua wire table entries must be an array.")
        seen[value.id], definitions[value.id] = {}, value
        for _, entry in ipairs(value.entries) do
            fields(entry, pair)
            register(entry.key, depth + 1)
            register(entry.value, depth + 1)
        end
    end
    for _, value in ipairs(values) do register(value, 0) end

    local function decode(value)
        local kind, payload = value.type, value.value
        if kind == "nil" then
            fields(value, type_only)
            return nil
        end
        if kind == "table" then return seen[value.id] end
        if kind == "ref" then
            fields(value, with_id)
            valid_id(value.id)
            check(seen[value.id], "Unknown Lua wire table ID.")
            return seen[value.id]
        end
        fields(value, with_value)
        if kind == "boolean" then
            check(type(payload) == "boolean", "Expected a boolean wire value.")
            return payload
        elseif kind == "integer" then
            check(type(payload) == "string" and #payload <= 20 and payload:match("^%-?%d+$"),
                "Expected a decimal Lua integer.")
            local number = tonumber(payload)
            check(math.type(number) == "integer" and tostring(number) == payload,
                "Lua integer is outside its signed range or is not in canonical form.")
            return number
        elseif kind == "float" then
            check(type(payload) == "string" and #payload == 16, "Lua float must contain eight IEEE 754 bytes.")
            return (string.unpack(">d", unhex(payload)))
        elseif kind == "string" then
            check(type(payload) == "string" and utf8.len(payload), "Expected a UTF-8 wire string.")
            return payload
        elseif kind == "bytes" then
            return unhex(payload)
        elseif kind == "handle" then
            return resolve(payload)
        end
        error("Unknown Lua wire value type.", 0)
    end

    -- Allocate the graph before populating it so forward references and table keys work.
    for id, definition in pairs(definitions) do
        local target = seen[id]
        for _, entry in ipairs(definition.entries) do
            local key, value = decode(entry.key), decode(entry.value)
            check(key ~= nil and key == key and value ~= nil, "Lua table entries require a non-nil key and value; NaN cannot be a key.")
            check(target[key] == nil, "Duplicate Lua wire table key.")
            target[key] = value
        end
    end
    local decoded = {n = #values}
    for index, value in ipairs(values) do decoded[index] = decode(value) end
    return decoded
end

return wire
