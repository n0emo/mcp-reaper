local json, check, store = ...
local history = {}
local separator = package.config:sub(1, 1)
local directory = store.root .. separator .. "inventory"
local max_artifact_bytes = 64 * 1024 * 1024
local max_index_bytes = 64 * 1024
local max_page_bytes = 3 * 1024 * 1024
local categories = {"apis", "actions", "extensions"}
local recovery_version = "MCP_REAPER_INVENTORY\1"
local action_format = ">I2I4Bs4s4s4s4"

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

function history.pack_actions(actions, keys)
    if not keys then
        keys = {}
        for key in pairs(actions) do keys[#keys + 1] = key end
        table.sort(keys)
    end
    local records = {}
    for index, key in ipairs(keys) do
        local action = actions[key]
        local named = action.named_command ~= json.null
        records[index] = string.pack(action_format, action.section_id, action.command_id, named and 1 or 0,
            action.name, named and action.named_command or "", action.section_name, action.context)
    end
    return table.concat(records)
end

local function decode_actions(packed, expected_count)
    local actions, offset, count = {}, 1, 0
    while offset <= #packed do
        local section, command, has_name, name, named, section_name, context
        section, command, has_name, name, named, section_name, context, offset = string.unpack(action_format, packed, offset)
        local key = ("%05d:%010d"):format(section, command)
        count = count + 1
        if count > expected_count or actions[key] or has_name > 1 then return nil end
        actions[key] = {section_id = section, command_id = command, name = name, named_command = has_name == 1 and named or json.null,
            section_name = section_name, context = context}
    end
    if count == expected_count then return actions end
end

local function artifact_size(revision)
    local file = io.open(path(revision, ".json"), "rb")
    if not file then return end
    local size = file:seek("end")
    file:close()
    if size and size > 0 and size <= max_artifact_bytes then return size end
end

local function checksum(bytes, start)
    local hash = 0xcbf29ce484222325
    local tail = start + (#bytes - start + 1) // 8 * 8
    for offset = start, tail - 1, 8 do
        hash = (hash ~ string.unpack(">i8", bytes, offset)) * 0x100000001b3
    end
    for offset = tail, #bytes do
        hash = (hash ~ bytes:byte(offset)) * 0x100000001b3
    end
    return hash
end

local function write_recovery(revision, artifact_bytes, rows, qualification, packed_actions)
    local metadata = json.encode({revision = revision, artifact_bytes = artifact_bytes, apis = rows.apis, extensions = rows.extensions,
        manifests = qualification.manifests, manifest_errors = qualification.manifest_errors})
    local body = string.pack(">s4s4", metadata, packed_actions)
    local encoded = recovery_version .. string.pack(">i8", checksum(body, 1)) .. body
    return store.publish_bytes(path(revision, ".recovery"), encoded, max_artifact_bytes)
end

local function read_recovery(revision, artifact_bytes)
    local bytes = store.read_bytes(path(revision, ".recovery"), max_artifact_bytes)
    if not bytes or #bytes < #recovery_version + 16 or bytes:sub(1, #recovery_version) ~= recovery_version then return end
    local expected, start = string.unpack(">i8", bytes, #recovery_version + 1)
    if checksum(bytes, start) ~= expected then return end
    local ok, metadata, actions, following = pcall(string.unpack, ">s4s4", bytes, start)
    if not ok or following ~= #bytes + 1 then return end
    local decoded, data = pcall(json.decode, metadata)
    if decoded and json.is_object(data) and data.revision == revision and data.artifact_bytes == artifact_bytes
        and json.is_object(data.apis) and json.is_object(data.extensions)
        and json.is_array(data.manifests) and json.is_array(data.manifest_errors) then
        return {catalogs = {apis = data.apis, extensions = data.extensions}, packed_actions = actions,
            qualification = {manifests = data.manifests, manifest_errors = data.manifest_errors}}
    end
end

local function encode_action_catalog(actions, keys)
    local records, strings = {}, {}
    local function quoted(value)
        if not strings[value] then strings[value] = json.quote(value) end
        return strings[value]
    end
    local pattern = '"%s":{"section_id":%d,"command_id":%d,"section_name":%s,"name":%s,"named_command":%s,"context":%s}'
    for index, key in ipairs(keys) do
        local row = actions[key]
        local named = row.named_command ~= json.null and quoted(row.named_command) or "null"
        records[index] = pattern:format(key, row.section_id, row.command_id, quoted(row.section_name), quoted(row.name),
            named, quoted(row.context))
    end
    return "{" .. table.concat(records, ",") .. "}"
end

function history.write(data, help)
    local inventory, rows, qualification = data.inventory, data.rows, data.profile
    local packed_actions = data.packed_actions or history.pack_actions(rows.actions, data.ordered.actions)
    store.private_directory(directory)
    local artifact_path = path(inventory.revision, ".json")
    local index_path = path(inventory.revision, ".index.json")
    -- Action catalogs dominate the archive. Encode each known row directly to avoid hundreds of thousands of tiny fragments.
    local artifact = table.concat({'{"schema_version":1,"inventory":', json.encode(inventory),
        ',"qualification":', json.encode(qualification), ',"help":', json.encode(help or json.null),
        ',"catalogs":{"apis":', json.encode(rows.apis), ',"actions":', encode_action_catalog(rows.actions, data.ordered.actions),
        ',"extensions":', json.encode(rows.extensions), "}}"})
    check(store.publish_bytes(artifact_path, artifact, max_artifact_bytes),
        "Unable to persist the REAPER inventory artifact within 64 MiB.")
    write_recovery(inventory.revision, #artifact, rows, qualification, packed_actions)
    if not store.publish_record(index_path, {schema_version = 1, inventory = inventory, config = data.config,
        generation = data.generation}, max_index_bytes) then
        os.remove(path(inventory.revision, ".recovery"))
        os.remove(artifact_path)
        error("Unable to publish the REAPER inventory index.", 0)
    end
end

local function read_artifact(revision)
    local record = store.read_record(path(revision, ".json"), max_artifact_bytes)
    if record and record.schema_version == 1 and json.is_object(record.inventory)
        and record.inventory.revision == revision and json.is_object(record.catalogs) then
        for _, category in ipairs(categories) do
            if not json.is_object(record.catalogs[category]) then return nil end
        end
        return record
    end
end

local function restore_artifact(revision, size)
    local record = read_artifact(revision)
    if record and json.is_object(record.qualification)
        and json.is_array(record.qualification.manifests) and json.is_array(record.qualification.manifest_errors) then
        -- Archives created without recovery data still provide an exact previous snapshot.
        local encoded, actions = pcall(history.pack_actions, record.catalogs.actions)
        if encoded then write_recovery(revision, size, record.catalogs, record.qualification, actions) end
    end
    return record
end

function history.previous_actions(inventory, packed)
    local ok, actions = pcall(decode_actions, packed, inventory.counts.actions)
    if ok and actions then return actions end
    local size = artifact_size(inventory.revision)
    local record = size and restore_artifact(inventory.revision, size)
    check(record, "Unable to recover the prior REAPER action inventory.")
    return record.catalogs.actions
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
            local revision = entry.inventory.revision
            local size = artifact_size(revision)
            local record = size and (read_recovery(revision, size) or restore_artifact(revision, size))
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
