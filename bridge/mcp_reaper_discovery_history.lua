local json, check, store = ...
local history = {}
local separator = package.config:sub(1, 1)
local directory = store.root .. separator .. "inventory"
local max_artifact_bytes = 64 * 1024 * 1024
local max_index_bytes = 64 * 1024
local max_page_bytes = 3 * 1024 * 1024
local categories = {"apis", "actions", "extensions"}

local function valid_revision(revision)
    return type(revision) == "string" and #revision == 38
        and revision:match("^%{%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x%}$")
end

local function path(revision, suffix)
    check(valid_revision(revision), "Invalid REAPER inventory revision.")
    return directory .. separator .. revision:sub(2, -2):lower() .. suffix
end

local function same(left, right)
    if left == right then return true end
    if type(left) ~= "table" or type(right) ~= "table" or left == json.null or right == json.null then return false end
    if json.is_array(left) ~= json.is_array(right) then return false end
    for key, value in pairs(left) do if not same(value, right[key]) then return false end end
    for key in pairs(right) do if left[key] == nil then return false end end
    return true
end
history.same = same

function history.write(inventory, rows, qualification, help, config, generation)
    store.private_directory(directory)
    local artifact_path = path(inventory.revision, ".json")
    local index_path = path(inventory.revision, ".index.json")
    check(store.publish_record(artifact_path, {schema_version = 1, inventory = inventory, catalogs = rows,
        qualification = qualification, help = help or json.null}, max_artifact_bytes),
        "Unable to persist the REAPER inventory artifact within 64 MiB.")
    if not store.publish_record(index_path, {schema_version = 1, inventory = inventory, config = config,
        generation = generation}, max_index_bytes) then
        os.remove(artifact_path)
        error("Unable to publish the REAPER inventory index.", 0)
    end
end

function history.read(revision)
    local record = store.read_record(path(revision, ".json"), max_artifact_bytes)
    if record and record.schema_version == 1 and json.is_object(record.inventory)
        and record.inventory.revision == revision and json.is_object(record.catalogs) then
        for _, category in ipairs(categories) do
            if not json.is_object(record.catalogs[category]) then return nil end
        end
        return record
    end
end

local function valid_index(index, filename)
    if not index or index.schema_version ~= 1 or not json.is_object(index.inventory)
        or not json.is_object(index.config) or type(index.config.profile_key) ~= "string"
        or not json.is_array(index.config.manifest_paths) or #index.config.manifest_paths > 8
        or (index.config.help_path ~= json.null and type(index.config.help_path) ~= "string")
        or math.type(index.generation) ~= "integer" then return false end
    for _, manifest_path in ipairs(index.config.manifest_paths) do
        if type(manifest_path) ~= "string" then return false end
    end
    local inventory = index.inventory
    if not valid_revision(inventory.revision) or inventory.revision:sub(2, -2):lower() ~= filename
        or (inventory.previous_revision ~= json.null and not valid_revision(inventory.previous_revision))
        or math.type(inventory.captured_unix_ms) ~= "integer" or not json.is_object(inventory.counts) then return false end
    for _, field in ipairs({"reaper_build", "platform", "architecture", "lua_version", "bridge_version"}) do
        if type(inventory[field]) ~= "string" then return false end
    end
    for _, category in ipairs(categories) do
        if math.type(inventory.counts[category]) ~= "integer" or inventory.counts[category] < 0 then return false end
    end
    return true
end

local function indexes()
    local entries = {}
    store.enumerate(directory, reaper.EnumerateFiles, function(name)
        local id = name:match("^([0-9a-f%-]+)%.index%.json$")
        if not id then return end
        local index = store.read_record(directory .. separator .. name, max_index_bytes)
        if valid_index(index, id) then entries[#entries + 1] = index end
    end)
    table.sort(entries, function(a, b)
        local left, right = a.inventory, b.inventory
        if left.captured_unix_ms ~= right.captured_unix_ms then return left.captured_unix_ms < right.captured_unix_ms end
        if a.generation ~= b.generation then return a.generation < b.generation end
        return left.revision < right.revision
    end)
    return entries
end

function history.latest(profile_key)
    local entries = indexes()
    for index = #entries, 1, -1 do
        local entry = entries[index]
        if entry.config.profile_key == profile_key then
            local record = history.read(entry.inventory.revision)
            if record then return entry, record end
        end
    end
end

local function page(rows, args)
    local offset, limit = args.offset or 0, args.limit or 50
    local entries, bytes = json.array(), 0
    for index = offset + 1, math.min(offset + limit, #rows) do
        local row = rows[index]
        bytes = bytes + #json.encode(row) + 1
        if bytes > max_page_bytes then break end
        entries[#entries + 1] = row
    end
    local next_offset = offset + #entries
    return {entries = entries, total = #rows, offset = offset, next_offset = next_offset < #rows and next_offset or json.null}
end

function history.list(args)
    local entries = {}
    for _, index in ipairs(indexes()) do
        local inventory = index.inventory
        inventory.artifact_path = path(inventory.revision, ".json")
        entries[#entries + 1] = inventory
    end
    return page(entries, args)
end

return history
