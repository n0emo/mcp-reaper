local json, check, digest, descriptor = ...
local manifests = {}
local max_file = 128 * 1024

local function object(value, allowed, label)
    check(json.is_object(value), label .. " must be an object.")
    for key in pairs(value) do
        check(allowed[key], label .. " contains an unknown field: " .. key)
    end
    return value
end

local function string_field(value, limit, label, optional, pattern)
    if optional and value == nil then return nil end
    check(type(value) == "string" and #value > 0 and #value <= limit and not value:find("%z")
        and (not pattern or value:match(pattern)), label .. " is invalid.")
    return value
end

local function array(value, minimum, maximum, label)
    check(json.is_array(value) and #value >= minimum and #value <= maximum, label .. " is invalid.")
    return value
end

local token = "^[a-z][a-z0-9_-]*$"
local identifier = "^[a-zA-Z_][a-zA-Z_0-9]*$"
local root_fields = {schema_version = true, module = true, apis = true}
local module_fields = {id = true, name = true, version = true}
local api_fields = {namespace = true, name = true, signature = true, object = true, operation = true,
    contexts = true, deprecated = true, examples = true}
local deprecation_fields = {message = true, since = true, replacement = true}
local example_fields = {title = true, description = true, source = true}

local function validate_api(api)
    object(api, api_fields, "API declaration")
    local namespace = string_field(api.namespace, 128, "API namespace")
    check(not namespace:match("^%.") and not namespace:match("%.$") and not namespace:find("..", 1, true),
        "API namespace must contain dot-separated identifiers.")
    for part in namespace:gmatch("[^.]+") do
        check(part:match(identifier), "API namespace must contain dot-separated identifiers.")
    end
    local name = string_field(api.name, 128, "API name", false, identifier)
    local qualified = namespace .. "." .. name
    local signature = string_field(api.signature, 2048, "API signature", true)
    local declaration
    if signature then
        local actual
        actual, declaration = descriptor(signature)
        check(actual == qualified, "API signature does not declare " .. qualified .. ".")
    end
    string_field(api.object, 64, "API object", true, token)
    string_field(api.operation, 64, "API operation", true, token)
    if api.contexts ~= nil then
        local seen = {}
        for _, context in ipairs(array(api.contexts, 1, 8, "API contexts")) do
            string_field(context, 64, "API context", false, token)
            check(not seen[context], "API contexts contain a duplicate.")
            seen[context] = true
        end
    end
    if api.deprecated ~= nil then
        local deprecation = object(api.deprecated, deprecation_fields, "API deprecation")
        string_field(deprecation.message, 512, "Deprecation message")
        string_field(deprecation.since, 128, "Deprecation version", true)
        string_field(deprecation.replacement, 256, "Deprecation replacement", true)
    end
    if api.examples ~= nil then
        for _, example in ipairs(array(api.examples, 0, 4, "API examples")) do
            object(example, example_fields, "API example")
            string_field(example.title, 128, "Example title")
            string_field(example.description, 512, "Example description", true)
            string_field(example.source, 2048, "Example source")
        end
    end
    return qualified, declaration
end

local function load(path)
    string_field(path, 4096, "Module manifest path")
    local windows = package.config:sub(1, 1) == "\\"
    check(windows and (path:match("^%a:[/\\]") or path:match("^[/\\][/\\]"))
        or not windows and path:sub(1, 1) == "/", "Module manifest path must be absolute.")
    local file = io.open(path, "rb")
    check(file, "Unable to read the module manifest.")
    local bytes = file:read(max_file + 1)
    file:close()
    check(bytes and #bytes <= max_file, "Module manifest is empty or exceeds 128 KiB.")
    local manifest = object(json.decode(bytes), root_fields, "Module manifest")
    check(manifest.schema_version == 1, "Module manifest schema_version must be 1.")
    local module = object(manifest.module, module_fields, "Module")
    local id = string_field(module.id, 64, "Module ID", false, token)
    check(id ~= "reaper" and id ~= "unknown", "The module ID is reserved.")
    string_field(module.name, 256, "Module name")
    string_field(module.version, 128, "Module version", true)
    local info = {id = id, name = module.name, version = module.version or json.null, path = path, digest = digest(bytes)}
    local entries = {}
    for _, api in ipairs(array(manifest.apis, 1, 256, "Manifest API declarations")) do
        local qualified, declaration = validate_api(api)
        check(not entries[qualified], "The module manifest declares " .. qualified .. " more than once.")
        entries[qualified] = {metadata = api, declaration = declaration, module = info}
    end
    return info, entries
end

function manifests.read(paths, strict)
    local known_paths, modules, entries = {}, {}, {}
    local evidence, errors = json.array(), json.array()
    for _, path in ipairs(array(paths, 0, 8, "Module manifest paths")) do
        local ok, failure = pcall(function()
            check(not known_paths[path], "The same module manifest path was supplied twice.")
            known_paths[path] = true
            local module, additions = load(path)
            check(not modules[module.id], "Duplicate module ID: " .. module.id)
            for qualified in pairs(additions) do
                check(not entries[qualified], "More than one module manifest declares " .. qualified .. ".")
            end
            modules[module.id] = true
            evidence[#evidence + 1] = module
            for qualified, entry in pairs(additions) do entries[qualified] = entry end
        end)
        if not ok then
            local problem = type(failure) == "string" and failure or "Invalid module manifest."
            check(not strict, path .. ": " .. problem)
            errors[#errors + 1] = {path = path, message = problem}
        end
    end
    return {modules = evidence, entries = entries, errors = errors}
end

return manifests
