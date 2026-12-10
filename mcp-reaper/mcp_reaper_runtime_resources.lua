local json, check, common, context = ...
local resources = {}
local entries, by_project, owned_values = {}, {}, {}
local count, max_resources, max_fx = 0, 512, 4096
local observations = {owned = 0, disposed = 0, destroy_errors = 0, borrowed = 0, expired = 0, rejected = 0}
local fx_values = setmetatable({}, {__mode = "k"})
local fx_marker = {__metatable = "MCP REAPER FX reference"}
local kinds = {
    {kind = "track", native = "MediaTrack*", guid = reaper.GetTrackGUID},
    {kind = "item", native = "MediaItem*", guid = function(item)
        local ok, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
        return ok and guid or nil
    end},
    {kind = "take", native = "MediaItem_Take*", owner = reaper.GetMediaItemTake_Item,
        guid = function(take)
            local ok, guid = reaper.GetSetMediaItemTakeInfo_String(take, "GUID", "", false)
            return ok and guid or nil
        end},
    {kind = "envelope", native = "TrackEnvelope*", guid = function(envelope)
        local ok, guid = reaper.GetSetEnvelopeInfo_String(envelope, "GUID", "", false)
        return ok and guid or nil
    end},
}
local definitions = {}
for _, definition in ipairs(kinds) do definitions[definition.kind] = definition end

local function valid_pointer(project, value, native)
    local ok, valid = pcall(reaper.ValidatePtr2, project, value, native)
    return ok and valid
end

local function known_pointer(project, value)
    for _, definition in ipairs(kinds) do
        if valid_pointer(project, value, definition.native) then return definition end
    end
end

local function addressable(project, kind, expected)
    local definition = definitions[kind]
    local found
    local function consider(value)
        if not value then return end
        local guid = definition.guid(value)
        if guid and guid:upper() == expected then
            check(not found, "The resource GUID is ambiguous in this project.")
            found = value
        end
    end
    if kind == "track" then
        local master = reaper.GetMasterTrack(project)
        if master then consider(master) end
        for index = 0, reaper.CountTracks(project) - 1 do consider(reaper.GetTrack(project, index)) end
    else
        for index = 0, reaper.CountMediaItems(project) - 1 do
            local item = reaper.GetMediaItem(project, index)
            if kind == "item" then
                consider(item)
            else
                for take = 0, reaper.CountTakes(item) - 1 do consider(reaper.GetTake(item, take)) end
            end
        end
    end
    return found
end

local function fx_address(owner, kind, guid)
    local track = kind == "track_fx"
    local count_fx = track and reaper.TrackFX_GetCount or reaper.TakeFX_GetCount
    local get_guid = track and reaper.TrackFX_GetFXGUID or reaper.TakeFX_GetFXGUID
    local config = track and reaper.TrackFX_GetNamedConfigParm or reaper.TakeFX_GetNamedConfigParm
    local found, seen, size = nil, {}, 0
    local function inspect(address, depth)
        check(depth <= 16 and size < max_fx and not seen[address], "FX traversal exceeds the bridge limits.")
        seen[address], size = true, size + 1
        local value = get_guid(owner, address)
        if value and value:upper() == guid then
            check(found == nil, "This FX GUID is ambiguous on the specified owner.")
            found = address
        end
        if config then
            local ok, children = config(owner, address, "container_count")
            if ok then
                children = tonumber(children)
                check(common.integer(children, 0, max_fx - size), "Invalid FX container size.")
                for index = 0, children - 1 do
                    local has_child, child = config(owner, address, "container_item." .. index)
                    check(has_child and common.integer(tonumber(child), 0, 0x7fffffff), "FX child address is unavailable.")
                    inspect(tonumber(child), depth + 1)
                end
            end
        end
    end
    for index = 0, count_fx(owner) - 1 do inspect(index, 0) end
    if track then
        for index = 0, reaper.TrackFX_GetRecCount(owner) - 1 do inspect(0x1000000 | index, 0) end
    end
    return found
end

local function view(entry)
    return {handle = entry.handle, ownership = entry.destructor and "owned" or "borrowed",
        guid = entry.guid, owner_guid = entry.owner_guid}
end

local function dispose(entry)
    local handle = entry.handle
    if entries[handle.id] ~= entry then return end
    -- Remove the registry entry before invoking a native destructor. A process crash
    -- or a throwing finalizer therefore leaves an unknown cleanup, never a retry.
    entries[handle.id], count = nil, count - 1
    local related = by_project[handle.project_id]
    if related and entry.value ~= nil then
        related[entry.value] = nil
        if next(related) == nil then by_project[handle.project_id] = nil end
    end
    observations.disposed = observations.disposed + 1
    if entry.destructor then
        owned_values[entry.value] = nil
        local ok, problem = pcall(entry.destructor, entry.value)
        if not ok then
            observations.destroy_errors = observations.destroy_errors + 1
            return context.diagnostic(problem)
        end
    end
end

local function valid(entry, project, proactive)
    if entry.owner_kind then
        local owner_definition = definitions[entry.owner_kind]
        if not valid_pointer(project.pointer, entry.owner, owner_definition.native) then return false end
        if owner_definition.guid(entry.owner) ~= entry.owner_guid then return false end
        if proactive and entry.address ~= nil then
            local getter = entry.handle.kind == "track_fx" and reaper.TrackFX_GetFXGUID or reaper.TakeFX_GetFXGUID
            if getter(entry.owner, entry.address) == entry.guid then return true, entry.address end
        end
        local address = fx_address(entry.owner, entry.handle.kind, entry.guid)
        entry.address = address
        return address ~= nil, address
    end
    if entry.native then
        if not valid_pointer(project.pointer, entry.value, entry.native) then return false end
        local definition = definitions[entry.handle.kind]
        if definition and definition.guid(entry.value) ~= entry.guid then return false end
        if entry.parent and (definition.owner(entry.value) ~= entry.parent
            or definitions.item.guid(entry.parent) ~= entry.owner_guid) then return false end
    end
    if entry.validator then return entry.validator(entry.value, project.pointer) == true end
    return true
end

local function still_valid(entry, proactive)
    local project = context.project_by_id(entry.handle.project_id)
    if project then
        local ok, current, extra = pcall(valid, entry, project, proactive)
        if ok and current then return true, extra end
    end
    observations.expired = observations.expired + 1
    local problem = dispose(entry)
    if problem then context.report_cleanup(problem) end
    return false
end

local function add(project, entry, owned, track_created)
    check(count < max_resources, "The bridge resource registry is full. Release unused resources.")
    local id = context.new_id()
    entry.handle = {session_id = context.session_id, project_id = project.id, id = id, kind = entry.kind}
    entries[id], count = entry, count + 1
    if entry.value ~= nil then
        if not by_project[project.id] then by_project[project.id] = {} end
        by_project[project.id][entry.value] = entry
    end
    if owned then owned[#owned + 1] = entry end
    if track_created then track_created[#track_created + 1] = entry end
    return entry
end

local function entry_for(project, value)
    local project_entries = by_project[project.id]
    return project_entries and project_entries[value]
end

function resources.is_reference(project, value)
    return entry_for(project, value) ~= nil
end

local function classify(project, value)
    local kind = type(value)
    check(kind == "userdata" or kind == "function" or kind == "thread" or kind == "table", "Unsupported Lua resource type.")
    local entry = {value = value, kind = kind}
    if kind ~= "userdata" then return entry end
    if value == project.pointer then
        entry.kind = "project"
        return entry
    end
    local definition = known_pointer(project.pointer, value)
    if definition then
        entry.kind, entry.native = definition.kind, definition.native
        entry.guid = definition.guid(value)
        if definition.owner then
            entry.parent = definition.owner(value)
            if entry.parent then entry.owner_guid = definitions.item.guid(entry.parent) end
        end
    else
        -- Do not silently downgrade an object from a different tab to an opaque handle.
        for _, other in pairs(context.projects()) do
            if other ~= project then
                check(value ~= other.pointer and not known_pointer(other.pointer, value), "Lua resource belongs to another project.")
            end
        end
    end
    return entry
end

function resources.export(project, value, created)
    local owner = owned_values[value]
    check(not owner or owner.handle.project_id == project.id, "Lua resource belongs to another project.")
    local entry = fx_values[value] or entry_for(project, value)
    if entry then
        check(not entry.job_owned, "A job-owned resource expires when its job finishes.")
        check(entry.handle.project_id == project.id and entries[entry.handle.id] == entry and still_valid(entry),
            "Lua resource has expired.")
    else
        entry = add(project, classify(project, value), nil, created)
    end
    return entry.handle
end

function resources.own(project, value, destructor, validator, scope, job_owned, provider_kind)
    check(value ~= nil, "mcp.own requires a resource value.")
    check(type(destructor) == "function", "mcp.own requires a finalizer function.")
    check(validator == nil or type(validator) == "function", "Resource validator must be a function.")
    check(not fx_values[value], "The REAPER project owns this resource.")
    for _, values in pairs(by_project) do
        check(not values[value], "Lua resource already has an owner or handle.")
    end
    local entry = classify(project, value)
    check(not entry.native and entry.kind ~= "project", "The REAPER project owns this resource.")
    entry.kind = provider_kind or entry.kind
    entry.destructor, entry.validator, entry.job_owned = destructor, validator, job_owned
    local ok, registered = pcall(add, project, entry, scope)
    if not ok then
        observations.rejected = observations.rejected + 1
        local cleaned, cleanup_error = pcall(destructor, value)
        if not cleaned then
            observations.destroy_errors = observations.destroy_errors + 1
            context.report_cleanup(context.diagnostic(cleanup_error))
        end
        error(registered, 0)
    end
    owned_values[value] = registered
    observations.owned = observations.owned + 1
    return value, registered
end

function resources.provider_owned(project, value, kind)
    local entry = owned_values[value]
    check(entry and entry.handle.session_id == context.session_id
        and entry.handle.project_id == project.id and entry.kind == kind,
        "Use a live " .. kind .. " handle created by call_api in the target project.")
    check(still_valid(entry), "The " .. kind .. " handle has expired.")
    return entry
end

function resources.borrow(project, value, validator)
    check(type(validator) == "function", "mcp.borrow requires a validator function.")
    local owner = owned_values[value]
    check(not owner or owner.handle.project_id == project.id, "Lua resource belongs to another project.")
    local entry = entry_for(project, value)
    check(not fx_values[value] and (not entry or not entry.validator), "Lua resource already has a validator.")
    if not entry then
        entry = add(project, classify(project, value))
        observations.borrowed = observations.borrowed + 1
    end
    entry.validator = validator
    check(still_valid(entry), "Lua resource has expired.")
    return value
end

function resources.stats()
    local result = {}
    for key, value in pairs(observations) do result[key] = value end
    result.live = count
    return result
end

local function lookup(project, handle)
    check(json.is_object(handle), "Invalid Lua resource handle.")
    for field in pairs(handle) do
        check(field == "session_id" or field == "project_id" or field == "id" or field == "kind",
            "Unexpected Lua resource handle field.")
    end
    check(handle.session_id == context.session_id, "Lua resource belongs to a different bridge session.")
    check(handle.project_id == project.id, "Lua resource belongs to a different project.")
    check(type(handle.id) == "string" and type(handle.kind) == "string", "Invalid Lua resource handle.")
    local entry = entries[handle.id]
    check(entry and entry.handle.project_id == handle.project_id and entry.handle.kind == handle.kind,
        "Lua resource is unknown or has expired.")
    check(not entry.job_owned, "This resource is managed by its Lua job.")
    local live, address = still_valid(entry)
    check(live, "Lua resource has expired.")
    return entry, address
end

function resources.resolve(project, handle)
    local entry, address = lookup(project, handle)
    if not entry.owner_kind then return entry.value end
    local resolved = entry.descriptor
    if not resolved then
        resolved = setmetatable({}, fx_marker)
        entry.descriptor, fx_values[resolved] = resolved, entry
    end
    resolved.owner, resolved.address, resolved.kind, resolved.guid = entry.owner, address, handle.kind, entry.guid
    return resolved
end

function resources.lookup_guid(project, args)
    local kind, pointer, guid = args.kind, project.pointer, common.guid(args.guid)
    if kind == "track" or kind == "item" or kind == "take" then
        check(args.owner_guid == nil, "owner_guid is only used for FX handles.")
        local value = addressable(pointer, kind, guid)
        check(value, "Resource GUID was not found in this project.")
        local handle = resources.export(project, value)
        return {resource = view(entries[handle.id])}
    end
    check(kind == "track_fx" or kind == "take_fx", "Unknown GUID resource kind.")
    local owner_kind = kind == "track_fx" and "track" or "take"
    local owner_guid = common.guid(args.owner_guid)
    local owner = addressable(pointer, owner_kind, owner_guid)
    local address = owner and fx_address(owner, kind, guid)
    check(address ~= nil, "FX GUID was not found on the specified owner.")
    for _, entry in pairs(entries) do
        if entry.handle.project_id == project.id and entry.kind == kind and entry.guid == guid and entry.owner == owner then
            return {resource = view(entry)}
        end
    end
    return {resource = view(add(project, {kind = kind, guid = guid,
        owner = owner, owner_kind = owner_kind, owner_guid = owner_guid, address = address}))}
end

function resources.list(project)
    local result = json.array()
    for _, entry in pairs(entries) do
        if not entry.job_owned and entry.handle.project_id == project.id and still_valid(entry) then
            result[#result + 1] = view(entry)
        end
    end
    table.sort(result, function(a, b) return a.handle.id < b.handle.id end)
    return {resources = result}
end

function resources.release(project, handle)
    local problem = dispose(lookup(project, handle))
    return {released = true, cleanup_error = problem}
end

function resources.cleanup(scope)
    local errors = {}
    for index = #scope, 1, -1 do
        local problem = dispose(scope[index])
        if problem then errors[#errors + 1] = problem end
    end
    return table.concat(errors, "\n")
end

function resources.sweep()
    for _, entry in pairs(entries) do
        if not entry.job_owned then still_valid(entry, true) end
    end
end

resources.dispose = dispose

function resources.shutdown()
    for _, entry in pairs(entries) do
        local problem = dispose(entry)
        if problem then context.report_cleanup(problem) end
    end
end

return resources
