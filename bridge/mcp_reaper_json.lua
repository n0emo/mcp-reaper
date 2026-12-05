-- JSON for the bridge. Separate array, object and null markers keep values unambiguous.
local json = {}
local array = {}
local null = {}
json.null = null

function json.array(values)
    return setmetatable(values or {}, array)
end

function json.is_array(value)
    return getmetatable(value) == array
end

function json.is_object(value)
    return type(value) == "table" and getmetatable(value) == nil and value ~= null
end

local function finite(value)
    return value == value and math.abs(value) < math.huge
end

local escape = {
    ['"'] = '\\"', ['\\'] = '\\\\', ['/'] = '/',
    b = "\b", f = "\f", n = "\n", r = "\r", t = "\t",
}

function json.decode(source)
    local cursor = 1

    local function invalid()
        error("Invalid bridge JSON at byte " .. cursor .. ".", 0)
    end

    local function skip_space()
        cursor = source:match("^[ \t\r\n]*()", cursor)
    end

    local function code_unit()
        local value = source:match("^(%x%x%x%x)", cursor)
        if not value then invalid() end
        cursor = cursor + 4
        return tonumber(value, 16)
    end

    local function read_string()
        cursor = cursor + 1
        local parts = {}
        while true do
            local boundary = source:find('[%z\1-\31"\\]', cursor)
            if not boundary then invalid() end
            parts[#parts + 1] = source:sub(cursor, boundary - 1)
            local char = source:sub(boundary, boundary)
            cursor = boundary + 1
            if char == '"' then
                local value = table.concat(parts)
                if not utf8.len(value) then invalid() end
                return value
            end
            if char ~= '\\' then invalid() end

            local escaped = source:sub(cursor, cursor)
            cursor = cursor + 1
            if escaped == "u" then
                local point = code_unit()
                if point >= 0xd800 and point <= 0xdbff then
                    if source:sub(cursor, cursor + 1) ~= "\\u" then invalid() end
                    cursor = cursor + 2
                    local low = code_unit()
                    if low < 0xdc00 or low > 0xdfff then invalid() end
                    point = 0x10000 + (point - 0xd800) * 0x400 + low - 0xdc00
                elseif point >= 0xdc00 and point <= 0xdfff then
                    invalid()
                end
                parts[#parts + 1] = utf8.char(point)
            elseif escape[escaped] then
                if escaped == '"' or escaped == '\\' then
                    parts[#parts + 1] = escaped
                else
                    parts[#parts + 1] = escape[escaped]
                end
            else
                invalid()
            end
        end
    end

    local function read_number()
        local start = cursor
        local digits, following = source:match("^%-?(%d+)()", cursor)
        if not digits or (#digits > 1 and digits:sub(1, 1) == "0") then invalid() end
        cursor = following
        if source:sub(cursor, cursor) == "." then
            cursor = source:match("^%.%d+()", cursor) or invalid()
        end
        if source:match("^[eE]", cursor) then
            cursor = source:match("^[eE][+-]?%d+()", cursor) or invalid()
        end
        local value = tonumber(source:sub(start, cursor - 1))
        if not value or not finite(value) then invalid() end
        return value
    end

    local function read_value(depth)
        skip_space()
        local char = source:sub(cursor, cursor)
        if char == '"' then return read_string() end
        if char == "-" or char:match("%d") then return read_number() end
        if char == "{" or char == "[" then
            if depth >= 80 then invalid() end
            local object = char == "{"
            local closer = object and "}" or "]"
            local values = object and {} or json.array()
            cursor = cursor + 1
            skip_space()
            if source:sub(cursor, cursor) ~= closer then
                while true do
                    local key = #values + 1
                    if object then
                        if source:sub(cursor, cursor) ~= '"' then invalid() end
                        key = read_string()
                        skip_space()
                        if source:sub(cursor, cursor) ~= ":" or values[key] ~= nil then invalid() end
                        cursor = cursor + 1
                    end
                    values[key] = read_value(depth + 1)
                    skip_space()
                    if source:sub(cursor, cursor) ~= "," then break end
                    cursor = cursor + 1
                    skip_space()
                end
            end
            if source:sub(cursor, cursor) ~= closer then invalid() end
            cursor = cursor + 1
            return values
        end
        if source:sub(cursor, cursor + 3) == "true" then
            cursor = cursor + 4
            return true
        elseif source:sub(cursor, cursor + 4) == "false" then
            cursor = cursor + 5
            return false
        elseif source:sub(cursor, cursor + 3) == "null" then
            cursor = cursor + 4
            return null
        end
        invalid()
    end

    local value = read_value(0)
    skip_space()
    if cursor <= #source then invalid() end
    return value
end

local function quote(value)
    return '"' .. value:gsub('[%z\1-\31\\"]', function(byte)
        return escape[byte] or string.format("\\u%04x", byte:byte())
    end) .. '"'
end
json.quote = quote

function json.encode(value)
    local parts = {}

    local function append(part)
        parts[#parts + 1] = part
    end

    local function write(data)
        local kind = type(data)
        if kind == "string" then
            append(quote(data))
        elseif kind == "number" and finite(data) then
            append(math.type(data) == "integer" and tostring(data)
                or (string.format("%.17g", data):gsub(",", ".")))
        elseif kind == "boolean" then
            append(tostring(data))
        elseif data == null then
            append("null")
        elseif json.is_array(data) then
            append("[")
            for index, row in ipairs(data) do
                if index > 1 then append(",") end
                write(row)
            end
            append("]")
        elseif json.is_object(data) then
            append("{")
            local comma = ""
            for key, row in pairs(data) do
                append(comma)
                append(quote(key))
                append(":")
                write(row)
                comma = ","
            end
            append("}")
        else
            error("Could not encode the bridge result.", 0)
        end
    end

    write(value)
    return table.concat(parts)
end

return json
