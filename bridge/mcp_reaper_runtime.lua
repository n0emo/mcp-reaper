local json, check, common, root_directory, source_directory = ...
local runtime = {handlers = {}}
local handlers = runtime.handlers
local artifacts
local write_job, register_job_artifact
local max_source, max_log, max_error = 256 * 1024, 16 * 1024, 4 * 1024
local max_active_jobs, max_job_records = 16, 64
local host_section, host_key = "mcp-reaper-bridge", "instance-id"

local function new_id()
    return (reaper.genGuid():lower():gsub("[^0-9a-f]", ""))
end

local instance_id = reaper.GetExtState(host_section, host_key)
if not instance_id:match("^[0-9a-f]+$") or #instance_id ~= 32 then
    instance_id = new_id()
    reaper.SetExtState(host_section, host_key, instance_id, false)
end
runtime.instance_id, runtime.session_id = instance_id, new_id()
local function submodule(filename, ...)
    return assert(loadfile(source_directory .. filename))(...)
end
local store = submodule("mcp_reaper_runtime_store.lua", json, check, root_directory, instance_id, runtime.session_id)
local wire = submodule("mcp_reaper_runtime_wire.lua", json, check)
runtime.directory = store.directory
runtime.store = store
runtime.root_directory = root_directory
-- The actual Lua module installation directory, not the private spool root.
runtime.source_directory = source_directory

function runtime.generation_retired(generation)
    return store.generation_retired(generation)
end

-- Trusted parent integration only; never exposed as MCP input.
function runtime.set_private_sync(callback)
    return store.set_private_sync(callback)
end

local function bounded_text(value, limit)
    local normalized = common.utf8_string(value:sub(1, limit))
    local truncated = #value > limit or #normalized > limit
    if #normalized > limit then
        normalized = normalized:sub(1, limit)
        local _, invalid = utf8.len(normalized)
        if invalid then normalized = normalized:sub(1, invalid - 1) end
    end
    return normalized, truncated
end

local function diagnostic(problem)
    local ok, message = pcall(tostring, problem)
    return (bounded_text(ok and message or "Lua raised a non-printable error.", max_error))
end

local function report_cleanup(problem)
    reaper.ShowConsoleMsg("MCP REAPER resource cleanup: " .. problem .. "\n")
end

local project_entries, projects_by_id, project_order = {}, {}, {}
local active_project
local function sync_projects()
    local available, by_id, order = {}, {}, {}
    local selected = reaper.EnumProjects(-1)
    local index = 0
    while true do
        local pointer, path = reaper.EnumProjects(index, "")
        if not pointer then break end
        local master = reaper.GetMasterTrack(pointer)
        local master_guid = master and reaper.GetTrackGUID(master)
        local entry = project_entries[pointer]
        if not entry or master ~= entry.master or master_guid ~= entry.master_guid then
            entry = {id = new_id(), pointer = pointer, master = master, master_guid = master_guid}
        end
        entry.path, entry.index, entry.active = common.utf8_string(path or ""), index, pointer == selected
        available[pointer], by_id[entry.id], order[index + 1] = entry, entry, entry
        index = index + 1
    end
    project_entries, projects_by_id, project_order = available, by_id, order
    active_project = available[selected]
end

local function info(project)
    return {project_id = project.id, index = project.index, active = project.active, path = project.path,
        name = common.utf8_string(reaper.GetProjectName(project.pointer) or ""),
        revision = common.project_revision(project.pointer)}
end

function runtime.project_id(pointer)
    sync_projects()
    local project = project_entries[pointer]
    check(project, "The REAPER project tab has closed.")
    return project.id
end

function runtime.project_info(pointer)
    sync_projects()
    local project = project_entries[pointer]
    check(project, "The REAPER project tab has closed.")
    return info(project)
end

local context = {new_id = new_id, session_id = runtime.session_id, projects = function() return project_order end,
    project_by_id = function(id) return projects_by_id[id] end,
    diagnostic = diagnostic, report_cleanup = report_cleanup}
local resources = submodule("mcp_reaper_runtime_resources.lua", json, check, common, context)
local adapters = submodule("mcp_reaper_api_adapters.lua", check, common, resources)
runtime.api_adapter = adapters.describe

function runtime.observe_project_changes()
    sync_projects()
    resources.sweep()
end

local function check_target(target)
    if target then
        check(json.is_object(target), "Invalid REAPER target.")
        for field in pairs(target) do
            check(field == "instance_id" or field == "project_id", "Unexpected REAPER target field.")
        end
        check(not target.instance_id or target.instance_id == instance_id, "The request addresses another REAPER instance.")
        check(target.project_id == nil or type(target.project_id) == "string", "Invalid REAPER project ID.")
    end
end

local function target_project(target)
    check_target(target)
    sync_projects()
    local project
    if target and target.project_id then project = projects_by_id[target.project_id] else project = active_project end
    check(project, "The requested REAPER project tab is no longer open. List the current projects.")
    return project
end

function runtime.project(target)
    return target_project(target).pointer
end

local function selected(project, callback, always_restore)
    local previous = active_project
    if not previous or previous ~= project then
        reaper.SelectProjectInstance(project.pointer)
        check(reaper.EnumProjects(-1) == project.pointer, "REAPER could not activate the requested project.")
    end
    local outcome = table.pack(pcall(callback, project.pointer))
    sync_projects()
    if previous and projects_by_id[previous.id] and active_project ~= previous
        and (always_restore or (previous ~= project and (active_project == project or not projects_by_id[project.id]))) then
        reaper.SelectProjectInstance(previous.pointer)
        sync_projects()
    end
    if not outcome[1] then error(outcome[2], 0) end
    return table.unpack(outcome, 2, outcome.n)
end

function runtime.with_target(target, callback)
    local project = target_project(target)
    if target and target.project_id then return selected(project, callback, false) end
    return callback(project.pointer)
end

local function options(args, allowed)
    check(json.is_object(args), "Invalid runtime arguments.")
    for key in pairs(args) do check(allowed[key], "Unexpected runtime argument: " .. key) end
end

function handlers.list_projects(args, target)
    options(args, {})
    check_target(target)
    sync_projects()
    local rows = json.array()
    for index, project in ipairs(project_order) do rows[index] = info(project) end
    return {instance_id = instance_id, session_id = runtime.session_id, projects = rows}
end

function handlers.select_project(args, target)
    options(args, {project_id = true})
    check_target(target)
    check(type(args.project_id) == "string" and (not target or not target.project_id or target.project_id == args.project_id),
        "Provide the project_id to select.")
    local project = target_project({project_id = args.project_id})
    reaper.SelectProjectInstance(project.pointer)
    sync_projects()
    check(active_project == project, "REAPER could not select the requested project.")
    return {instance_id = instance_id, session_id = runtime.session_id, project = info(project)}
end

function handlers.list_resources(args, target)
    options(args, {})
    return resources.list(target_project(target))
end

function handlers.release_resource(args, target)
    options(args, {handle = true})
    local project = target_project(target)
    return selected(project, function() return resources.release(project, args.handle) end, false)
end

function handlers.resolve_resource(args, target)
    options(args, {kind = true, guid = true, owner_guid = true})
    return resources.lookup_guid(target_project(target), args)
end

local function append_log(record, ...)
    if record.log_truncated then return end
    local parts = {}
    local size = #record.log
    for index = 1, select("#", ...) do
        local ok, value = pcall(tostring, select(index, ...))
        local text = ok and value or "<unprintable Lua value>"
        local remaining = max_log - size
        if index > 1 and remaining > 0 then
            parts[#parts + 1] = "\t"
            size, remaining = size + 1, remaining - 1
        end
        local piece, truncated = bounded_text(text, remaining)
        if truncated then record.log_truncated = true end
        parts[#parts + 1], size = piece, size + #piece
        if record.log_truncated then break end
    end
    if size < max_log then parts[#parts + 1] = "\n" else record.log_truncated = true end
    record.log = record.log .. table.concat(parts)
end

local function instruction_limit(value)
    check(value == nil or common.integer(value, 1000, 50000000),
        "instruction_limit must be an integer from 1000 through 50000000.")
    return value
end

local function source_name(args)
    check(type(args.source) == "string" and #args.source > 0 and #args.source <= max_source
        and utf8.len(args.source) and not args.source:find("\0", 1, true), "Invalid UTF-8 Lua source.")
    local name = args.source_name or "MCP Lua"
    check(type(name) == "string" and #name > 0 and #name <= 256 and utf8.len(name)
        and not name:find("[%z\1-\31]"), "Invalid Lua source name.")
    return "=" .. name
end

local function script_api(project, args, record, scope, job)
    local api = {project = project.pointer, args = args}
    if job then
        api.artifact_job = job
        check(artifacts, "The artifact producer module is unavailable.")
        -- Producer ownership resolves the live project through the runtime, so
        -- pass the ReaProject pointer rather than the internal project entry.
        artifacts.attach_job_api(api, project.pointer, job, record)
        api.register_artifact = function(artifact_id, kind)
            return runtime.register_artifact(job, artifact_id, kind)
        end
        api.register_shutdown_hook = function(callback)
            check(type(callback) == "function", "A shutdown hook must be a function.")
            check(not job.finishing, "The job is already finalizing.")
            check(#job.shutdown_hooks < 8, "Too many shutdown hooks for one job.")
            job.shutdown_hooks[#job.shutdown_hooks + 1] = callback
            return true
        end
        api.on_shutdown = api.register_shutdown_hook
    end
    api.log = function(...) append_log(record, ...) end
    api.own = function(value, finalizer, validator)
        check(not job or not job.finishing, "Job resources are already being finalized.")
        local retained, entry = resources.own(project, value, finalizer, validator, scope, job ~= nil)
        if job then
            job.finalizers[#job.finalizers + 1] = function()
                local problem = resources.dispose(entry)
                if problem then error(problem, 0) end
            end
        end
        return retained
    end
    api.borrow = function(value, validator)
        return resources.borrow(project, value, validator)
    end
    return api
end

local function environment(api)
    local env = {mcp = api, args = api.args, print = api.log}
    env._G = env
    return setmetatable(env, {__index = _G})
end

local typed_options = {source = true, source_name = true, args = true, expected_revision = true, instruction_limit = true}

local function restore_hook(thread, old_hook, old_mask, old_count)
    if old_hook then debug.sethook(thread, old_hook, old_mask, old_count) else debug.sethook(thread) end
end

local function instruction_hook(thread, limit, exhausted)
    debug.sethook(thread, function()
        exhausted[1] = true
        debug.sethook(thread)
        error("Lua instruction limit exceeded.", 0)
    end, "", limit)
end

function handlers.execute_lua_typed(args, target)
    options(args, typed_options)
    local name, limit = source_name(args), instruction_limit(args.instruction_limit)
    local project = target_project(target)
    local pointer = project.pointer
    local function run()
        common.check_revision(pointer, args.expected_revision, false)
        local inputs = wire.decode(args.args, function(handle) return resources.resolve(project, handle) end)
        local result = {status = "ok", started = false, log = "", log_truncated = false,
            values = json.array(), wire_version = wire.version, instance_id = instance_id,
            session_id = runtime.session_id, project_id = project.id}
        local function revision()
            sync_projects()
            if projects_by_id[project.id] then result.revision = common.project_revision(pointer) end
        end
        local owned = {}
        local api = script_api(project, inputs, result, owned)
        local chunk, failure = load(args.source, name, "t", environment(api))
        if not chunk then
            result.status, result.error = "compile_error", diagnostic(failure)
            revision()
            return result
        end
        local thread = coroutine.running()
        local hook, mask, count = debug.gethook(thread)
        check(not limit or hook == nil or type(hook) == "function", "The bridge cannot replace a native debug hook.")
        result.started = true
        common.invalidate_revision()
        local exhausted = {}
        local returned = table.pack(pcall(function()
            if limit then instruction_hook(thread, limit, exhausted) end
            return chunk(table.unpack(inputs, 1, inputs.n))
        end))
        if hook == nil or type(hook) == "function" then restore_hook(thread, hook, mask, count) end
        revision()
        if not returned[1] or exhausted[1] then
            result.status, result.error = "runtime_error", exhausted[1] and "Lua instruction limit exceeded."
                or diagnostic(returned[2])
        else
            local values, created = {n = returned.n - 1}, {}
            for index = 2, returned.n do values[index - 1] = returned[index] end
            local ok, encoded = pcall(wire.encode, values, function(value)
                check(projects_by_id[project.id], "The originating project closed before returning this resource.")
                return resources.export(project, value, created)
            end, function(value) return resources.is_reference(project, value) end)
            if ok then
                result.values = encoded
            else
                resources.cleanup(created)
                result.status, result.error = "result_error", diagnostic(encoded)
            end
        end
        if result.status ~= "ok" then
            local problem = resources.cleanup(owned)
            if problem ~= "" then result.error = bounded_text(result.error .. "\nCleanup: " .. problem, max_error) end
        end
        return result
    end
    if target and target.project_id then return selected(project, run, false) end
    return run()
end

function runtime.call_api(callback, args, target, validate, namespace, name)
    local project = target_project(target)
    local function run()
        local inputs = wire.decode(args, function(handle) return resources.resolve(project, handle) end)
        validate(inputs)
        local created = {}
        local invoke = adapters.prepare(namespace, name, project, callback, inputs, created)
        local result = {status = "ok", started = true, log = "", log_truncated = false,
            values = json.array(), wire_version = wire.version, instance_id = instance_id,
            session_id = runtime.session_id, project_id = project.id}
        common.invalidate_revision()
        local returned = table.pack(pcall(invoke, table.unpack(inputs, 1, inputs.n)))
        sync_projects()
        if projects_by_id[project.id] then result.revision = common.project_revision(project.pointer) end
        if not returned[1] then
            resources.cleanup(created)
            result.status, result.error = "runtime_error", diagnostic(returned[2])
            return result
        end
        local values = {n = returned.n - 1}
        for index = 2, returned.n do values[index - 1] = returned[index] end
        local ok, encoded = pcall(wire.encode, values, function(value)
            check(projects_by_id[project.id], "The originating project closed before returning this resource.")
            return resources.export(project, value, created)
        end, function(value) return resources.is_reference(project, value) end)
        if ok then
            result.values = encoded
        else
            resources.cleanup(created)
            result.status, result.error = "result_error", diagnostic(encoded)
        end
        return result
    end
    if target and target.project_id then return selected(project, run, false) end
    return run()
end

local job_options = {source = true, source_name = true, args = true, expected_revision = true,
    instruction_limit = true, deadline_seconds = true}
local live_jobs, queue, terminal_retry = {}, {}, {}
local global_shutdown_hooks = {}
local stopped = false

-- Internal integration hook for producers that retain worker records after the
-- originating job is no longer live. It only requests external stop; it never
-- provides exit confirmation and must be quick and non-yielding.
function runtime.register_global_shutdown_hook(callback)
    check(type(callback) == "function", "A global shutdown hook must be a function.")
    check(not stopped, "The runtime is already shutting down.")
    check(#global_shutdown_hooks < 16, "Too many global shutdown hooks.")
    global_shutdown_hooks[#global_shutdown_hooks + 1] = callback
    return true
end

-- The job journal is authoritative and may carry private producer/persistence
-- markers. Public reads expose only the documented job contract.
local public_fields = {job_id = true, instance_id = true, session_id = true, project_id = true,
    state = true, progress = true, message = true, log = true, log_truncated = true,
    values = true, wire_version = true, error = true, artifact_error = true, cleanup_error = true}
local function public_job(record)
    local public = {}
    for key, value in pairs(record) do
        if public_fields[key] then public[key] = value end
    end
    return public
end
runtime.public_job = public_job

local function artifact_pending(record)
    local producer = record and record.artifact_producer
    if type(producer) ~= "table" or type(producer.artifact_ids) ~= "table"
        or #producer.artifact_ids == 0 then return false end
    if store.job_artifact_pending then return store.job_artifact_pending(record) end
    return true
end

local function valid_artifact_id(value)
    if store.is_artifact_id then return store.is_artifact_id(value) end
    return type(value) == "string" and #value == 37 and value:sub(1, 5) == "art1_"
        and not value:sub(6):find("[^0-9a-f]")
end

write_job = function(job)
    local record = job.record
    record.updated_unix_ms = os.time() * 1000
    local ok, written = pcall(store.write_job, record)
    if not ok or not written then
        if not job.persistence_error then report_cleanup("Could not save Lua job " .. record.job_id .. ".") end
        job.persistence_error = true
        return false
    end
    job.persistence_error = nil
    return true
end

-- Explicit private artifact-producer ownership. Called by the runtime around
-- producer begin and available to trusted producers as mcp.register_artifact.
-- The record is persisted before the first payload byte is written.
register_job_artifact = function(job, artifact_id, kind)
    check(type(job) == "table" and type(job.record) == "table", "Artifact registration requires a managed job.")
    check(not job.finishing, "The job is already finalizing.")
    if artifact_id == "export" or artifact_id == "binary" then
        artifact_id, kind = kind, artifact_id
    end
    check(kind == "export" or kind == "binary", "Artifact kind must be export or binary.")
    check(valid_artifact_id(artifact_id), "Invalid private artifact ID.")
    local producer = job.record.artifact_producer
    if producer then
        check(producer.version == 1 and producer.kind == kind,
            "A job cannot mix artifact producer kinds or descriptor versions.")
        check(type(producer.artifact_ids) == "table", "Invalid artifact producer journal.")
        for _, existing in ipairs(producer.artifact_ids) do
            if existing == artifact_id then
                job.artifact_producer = producer
                return {version = 1, kind = kind, artifact_id = artifact_id, registered = true}
            end
        end
        check(#producer.artifact_ids < 16, "Too many artifact IDs for one job.")
        producer.artifact_ids[#producer.artifact_ids + 1] = artifact_id
    else
        producer = {version = 1, kind = kind, artifact_ids = json.array({artifact_id})}
        job.record.artifact_producer = producer
    end
    job.artifact_producer = producer
    job.record.persistence_phase = "artifact_registered"
    check(write_job(job),
        "Could not persist the artifact producer identity before writing payload bytes.")
    return {version = 1, kind = kind, artifact_id = artifact_id, registered = true}
end

function runtime.register_artifact(job_or_api, artifact_id, kind)
    local job = job_or_api
    if type(job_or_api) == "table" then
        if job_or_api.artifact_job then
            job = job_or_api.artifact_job
        elseif not job_or_api.record and type(job_or_api.job_id) == "string" then
            job = live_jobs[job_or_api.job_id]
        end
    end
    return register_job_artifact(job, artifact_id, kind)
end

local function prune_jobs()
    local existing = store.jobs(true)
    local excess = #existing - max_job_records + 1
    if excess <= 0 then return end
    for index = #existing, 1, -1 do
        local record = existing[index]
        if store.terminal[record.state] and not artifact_pending(record)
            and store.remove_job(record.job_id) then
            excess = excess - 1
            if excess == 0 then return end
        end
    end
    check(false, "The bridge Lua job history is full.")
end

local function apply_progress(job, progress, message)
    check(progress == nil or common.finite(progress) and progress >= 0 and progress <= 1,
        "Job progress must be a number from 0 to 1.")
    check(message == nil or type(message) == "string" and #message <= 1024 and utf8.len(message), "Invalid job progress message.")
    if progress ~= nil then job.record.progress = progress end
    if message ~= nil then job.record.message = message end
end

local function admit(project, args, inputs, factory, handles)
    local limit = instruction_limit(args.instruction_limit) or 1000000
    local deadline = args.deadline_seconds
    check(deadline == nil or common.finite(deadline) and deadline > 0 and deadline <= 86400,
        "deadline_seconds must be greater than zero and at most 86400.")
    common.check_revision(project.pointer, args.expected_revision, false)
    check(#queue < max_active_jobs, "The REAPER bridge has too many running Lua jobs.")
    prune_jobs()
    local id = instance_id .. "-" .. new_id()
    local created = os.time() * 1000
    local record = {job_id = id, instance_id = instance_id, session_id = runtime.session_id, project_id = project.id,
        state = "queued", log = "", log_truncated = false, wire_version = wire.version, created_unix_ms = created,
        updated_unix_ms = created, persistence_phase = "admitted", durability = store.durability,
        deadline_unix_ms = deadline and (created + math.floor(deadline * 1000 + 0.5)) or nil}
    local now = reaper.time_precise()
    local job = {record = record, project = project, finalizers = {}, handles = handles or {}, awake = now, limit = limit,
        deadline = deadline and now + deadline, expected_revision = args.expected_revision, read_only = args.read_only,
        cooperative_cancel = args.cooperative_cancel, shutdown_hooks = {}}
    local api = script_api(project, inputs, record, nil, job)
    api.cancelled = function() return job.cancel_state ~= nil, job.cancel_state end
    api.progress = function(progress, message) apply_progress(job, progress, message) end
    api.yield = function(progress, message)
        apply_progress(job, progress, message)
        job.awake = reaper.time_precise()
        return coroutine.yield()
    end
    api.sleep = function(seconds, progress, message)
        check(common.finite(seconds) and seconds >= 0 and seconds <= 86400, "Invalid job sleep duration.")
        apply_progress(job, progress, message)
        job.awake = reaper.time_precise() + seconds
        return coroutine.yield()
    end
    api.main = function(callback, ...)
        check(coroutine.running() == job.thread and type(callback) == "function", "mcp.main requires a function in a Lua job.")
        job.main_call = {callback = callback, args = table.pack(...)}
        job.awake = reaper.time_precise()
        local returned = table.pack(coroutine.yield())
        if not returned[1] then error(returned[2], 0) end
        return table.unpack(returned, 2, returned.n)
    end
    api.finally = function(finalizer)
        check(not job.finishing and type(finalizer) == "function" and #job.finalizers < 128, "Invalid Lua job finalizer.")
        job.finalizers[#job.finalizers + 1] = finalizer
    end
    local callback, failure = factory(api)
    if not callback then
        record.state, record.error = "failed", diagnostic(failure)
        check(write_job(job), "Could not save the Lua job record.")
    else
        job.thread = coroutine.create(callback)
        check(write_job(job), "Could not save the Lua job record.")
        live_jobs[id], queue[#queue + 1] = job, job
    end
    return {job = public_job(record)}
end

function runtime.start_native_job(pointer, args, callback)
    sync_projects()
    local project = project_entries[pointer]
    check(project, "The requested REAPER project tab has closed.")
    return admit(project, args, {n = 0}, function(api) return function() return callback(api) end end)
end

function handlers.start_lua_job(args, target)
    options(args, job_options)
    local name = source_name(args)
    local project = target_project(target)
    local handles = {}
    local inputs = wire.decode(args.args, function(handle)
        handles[#handles + 1] = handle
        return resources.resolve(project, handle)
    end)
    return admit(project, args, inputs, function(api)
        local chunk, failure = load(args.source, name, "t", environment(api))
        if not chunk then return nil, failure end
        return function() return chunk(table.unpack(inputs, 1, inputs.n)) end
    end, handles)
end

local function find_job(args, target)
    options(args, {job_id = true})
    check_target(target)
    local job = live_jobs[args.job_id]
    local record = job and job.record or store.read_job(args.job_id, true)
    check(record, "The Lua job record is unknown or has been forgotten.")
    check(not target or not target.project_id or record.project_id == target.project_id,
        "The Lua job belongs to a different project.")
    return record, job
end

function handlers.get_job(args, target)
    local record = find_job(args, target)
    return {job = public_job(record)}
end

function handlers.list_jobs(args, target)
    options(args, {})
    check_target(target)
    local jobs = json.array()
    for _, record in ipairs(store.jobs(false, max_job_records, target and target.project_id)) do
        local live = live_jobs[record.job_id]
        local summary = public_job(live and live.record or record)
        summary.values = nil
        local log, truncated = bounded_text(summary.log, 1024)
        summary.log, summary.log_truncated = log, summary.log_truncated or truncated
        jobs[#jobs + 1] = summary
    end
    return {jobs = jobs}
end

local function request_cancel(job, state, failure)
    if job.cancel_state then return end
    job.cancel_state, job.cancel_error, job.awake = state, failure, reaper.time_precise()
    job.record.state = "cancelling"
    write_job(job)
end

function handlers.cancel_job(args, target)
    local record, job = find_job(args, target)
    if store.terminal[record.state] then return {job = public_job(record)} end
    check(job, "Select the job's originating live REAPER instance to cancel it.")
    request_cancel(job, "cancelled")
    return {job = public_job(record)}
end

function handlers.forget_job(args, target)
    local record, job = find_job(args, target)
    check(record.instance_id == instance_id, "Select the originating REAPER instance to forget this Lua job.")
    check(store.terminal[record.state], "Only a terminal Lua job can be forgotten.")
    check(not job or not job.persistence_pending,
        "The terminal job journal is not durable yet; resolve persistence before forgetting it.")
    check(not artifact_pending(record),
        "This terminal artifact job retains producer commit evidence and cannot be forgotten yet.")
    check(store.remove_job(record.job_id), "Could not forget the Lua job record.")
    return {forgotten = true}
end

local function finish(job, state, failure, values, primary_error)
    local record = job.record
    if job.finalized then
        if write_job(job) then
            live_jobs[record.job_id], terminal_retry[record.job_id] = nil, nil
        else
            terminal_retry[record.job_id] = job
        end
        return
    end
    job.finishing = true
    record.persistence_phase = "finalizing"
    local errors = {}
    local ok, closed, problem = pcall(coroutine.close, job.thread)
    if not ok then
        errors[#errors + 1] = diagnostic(closed)
    elseif not closed and not rawequal(problem, primary_error) then
        errors[#errors + 1] = diagnostic(problem)
    end
    if artifacts then
        local artifact_ok, artifact_problem = pcall(artifacts.finalize_job, job, state)
        if not artifact_ok then errors[#errors + 1] = diagnostic(artifact_problem) end
    end
    for index = #job.finalizers, 1, -1 do
        local ok, problem = pcall(job.finalizers[index])
        if not ok then errors[#errors + 1] = diagnostic(problem) end
    end
    if #errors > 0 then record.cleanup_error = bounded_text(table.concat(errors, "\n"), max_error) end
    -- A cleanup or artifact-finalization failure cannot be reported as a clean
    -- completed job. Cancellation/expiry/loss keeps its authoritative state.
    if state == "completed" and #errors > 0 then
        state = "failed"
        failure = bounded_text("Job finalization failed: " .. table.concat(errors, "\n"), max_error)
    end
    record.state, record.error, record.values = state, failure, values
    record.persistence_phase = "terminal"
    job.finalized = true
    if write_job(job) then
        live_jobs[record.job_id], terminal_retry[record.job_id] = nil, nil
    else
        -- Keep the terminal in-memory record until the journal write succeeds.
        -- A crash leaves the previous queued/running state, which store.read_job
        -- promotes to an authoritative lost/expired terminal record.
        job.persistence_pending = true
        live_jobs[record.job_id], terminal_retry[record.job_id] = job, job
    end
end

local function retry_terminal_writes()
    for id, job in pairs(terminal_retry) do
        if write_job(job) then
            live_jobs[id], terminal_retry[id] = nil, nil
        end
    end
end

local function main_step(job, call)
    local thread = coroutine.running()
    local hook, mask, count = debug.gethook(thread)
    local exhausted = {}
    local result = table.pack(pcall(function()
        check(hook == nil or type(hook) == "function", "The bridge cannot replace a native debug hook.")
        instruction_hook(thread, job.limit, exhausted)
        return call.callback(table.unpack(call.args, 1, call.args.n))
    end))
    if hook == nil or type(hook) == "function" then restore_hook(thread, hook, mask, count) end
    if exhausted[1] then return table.pack(false, "Lua instruction limit exceeded.") end
    return result
end

local function advance(job, now)
    if job.finishing then return end
    local project, record = job.project, job.record
    local project_open = projects_by_id[project.id]
    if not project_open then
        request_cancel(job, "failed", "The originating REAPER project tab closed.")
    elseif job.deadline and now >= job.deadline then
        request_cancel(job, "expired", "Lua job deadline elapsed.")
    end
    local stop = job.cancel_state and (not job.cooperative_cancel or not job.started)
    if now < job.awake and not stop then return end
    local function execute()
        if stop then
            finish(job, job.cancel_state, job.cancel_error)
            return
        end
        if not job.cancel_state then
            for _, handle in ipairs(job.handles) do resources.resolve(project, handle) end
        end
        if record.state == "queued" then
            common.check_revision(project.pointer, job.expected_revision, false)
            record.state, record.persistence_phase = "running", "running"
            write_job(job)
        end
        if not job.read_only then common.invalidate_revision() end
        local main_call = job.main_call
        if main_call then
            job.main_call = nil
            if not job.cancel_state then
                job.main_result = main_step(job, main_call)
                return
            end
            job.main_result = table.pack(false, "Lua job stopped before its main-thread operation.")
        end
        local inputs = job.main_result or {n = 0}
        job.main_result = nil
        local exhausted = {}
        instruction_hook(job.thread, job.limit, exhausted)
        job.started = true
        local returned = table.pack(coroutine.resume(job.thread, table.unpack(inputs, 1, inputs.n)))
        debug.sethook(job.thread)
        if not returned[1] or exhausted[1] then
            local failure = exhausted[1] and "Lua instruction limit exceeded." or diagnostic(returned[2])
            if job.cancel_state then
                -- A confirmed cancellation, expiry or loss remains authoritative even
                -- when the coroutine reports the cancellation error.
                finish(job, job.cancel_state, job.cancel_error or failure, nil, returned[2])
            else
                finish(job, "failed", failure, nil, returned[2])
            end
        elseif coroutine.status(job.thread) == "dead" then
            if job.cancel_state then
                finish(job, job.cancel_state, job.cancel_error)
                return
            end
            local values, created = {n = returned.n - 1}, {}
            for index = 2, returned.n do values[index - 1] = returned[index] end
            sync_projects()
            local ok, encoded = pcall(wire.encode, values, function(value)
                check(projects_by_id[project.id], "The originating project closed before returning this resource.")
                return resources.export(project, value, created)
            end, function(value) return resources.is_reference(project, value) end)
            if ok then
                finish(job, "completed", nil, encoded)
            else
                resources.cleanup(created)
                finish(job, "failed", diagnostic(encoded))
            end
        else
            write_job(job)
        end
    end
    local ok, problem
    if project_open then
        ok, problem = pcall(selected, project, execute, true)
    else
        ok, problem = pcall(execute)
    end
    if not ok and live_jobs[record.job_id] then
        if job.cancel_state then
            finish(job, job.cancel_state, job.cancel_error or diagnostic(problem), nil, problem)
        else
            finish(job, "failed", diagnostic(problem))
        end
    end
    runtime.observe_project_changes()
end

local discovery = submodule("mcp_reaper_discovery.lua", json, check, runtime, common, submodule, store)
for name, handler in pairs(discovery) do handlers[name] = handler end

local preference_registry = assert(loadfile(source_directory .. "mcp_reaper_preference_registry.lua"))(json)
local preference_module = assert(loadfile(source_directory .. "mcp_reaper_preferences.lua"))()
local function preference_host()
    local ok, profile = pcall(discovery.get_api_qualification_profile, {})
    if not ok or type(profile) ~= "table" then return nil end
    local providers = {core = {version = profile.reaper_build, available = true}}
    for _, row in ipairs(profile.providers or {}) do
        if row.id ~= "reaper" then
            providers[row.id] = {
                version = row.version ~= json.null and row.version or nil,
                available = row.availability == "runtime_export",
            }
        end
    end
    return {
        ini_path = type(reaper.get_ini_file) == "function" and reaper.get_ini_file() or nil,
        profile_id = preference_registry.profile_id,
        inventory_revision = profile.revision,
        providers = providers,
        resource_path = reaper.GetResourcePath(),
    }
end
local preferences = preference_module.new({
    json = json, check = check, common = common,
    instance_id = instance_id, session_id = runtime.session_id, new_id = new_id,
    registry = preference_registry, host = preference_host,
})
for name, handler in pairs(preferences.handlers) do handlers[name] = handler end

local native_scripts = submodule("mcp_reaper_native_scripts.lua", json, check, common, {
    directory = store.directory, root_directory = root_directory, source_directory = source_directory,
    instance_id = instance_id, session_id = runtime.session_id, new_id = new_id, store = store,
    target_project = target_project, selected = selected, check_target = check_target,
    project_by_id = function(id) return projects_by_id[id] end,
    diagnostic = diagnostic, report_cleanup = report_cleanup,
}, wire)
for name, handler in pairs(native_scripts.handlers) do handlers[name] = handler end

function handlers.start_reaimgui_size_callback(args, target)
    options(args, {})
    check_target(target)
    if not adapters.callback_available() then
        return {available = false, reason = "The installed ReaImGui exports do not support the size callback adapter."}
    end
    return native_scripts.handlers.start_native_script({
        source = adapters.callback_source, source_name = "MCP ReaImGui size callback",
    }, target)
end

local next_heartbeat, next_sweep = 0, 0
function runtime.tick()
    if stopped then return end
    local now = reaper.time_precise()
    if now >= next_heartbeat then
        next_heartbeat = now + 1
        check(store.heartbeat(false), "Could not publish the REAPER bridge instance manifest.")
    end
    if now >= next_sweep then
        next_sweep = now + 0.25
        runtime.observe_project_changes()
    end
    native_scripts.tick()
    retry_terminal_writes()
    local job = table.remove(queue, 1)
    if job then
        if job.awake <= now or job.cancel_state or (job.deadline and job.deadline <= now) then sync_projects() end
        advance(job, now)
        if live_jobs[job.record.job_id] and not job.finishing then queue[#queue + 1] = job end
    end
end

function runtime.shutdown(reason)
    if stopped then return end
    stopped = true
    if reason ~= "bridge_replaced" and reason ~= "shutdown" then
        local manifest = store.manifest(instance_id)
        reason = manifest and manifest.session_id ~= runtime.session_id and "bridge_replaced" or "shutdown"
    end
    -- Global hooks run before any live job finalization. They may write worker
    -- cancel records for jobs that are no longer live, but never confirm exit.
    for index = #global_shutdown_hooks, 1, -1 do
        local ok, problem = pcall(global_shutdown_hooks[index])
        if not ok then report_cleanup(diagnostic(problem)) end
    end
    for _, job in pairs(live_jobs) do
        local confirmed = false
        if not job.finalized then
            -- Producers register bounded, non-yielding work (for example writing
            -- a worker cancel marker) before the runtime finalizes the job. A hook
            -- may return true only after it has observed worker exit.
            for index = #job.shutdown_hooks, 1, -1 do
                local ok, result = pcall(job.shutdown_hooks[index])
                if not ok then
                    job.shutdown_hook_error = diagnostic(result)
                    report_cleanup(job.shutdown_hook_error)
                elseif result == true then
                    confirmed = true
                end
            end
        end
        if not job.finalized then
            if job.record.artifact_producer and not confirmed then
                -- An external artifact worker may still be alive or blocked. Do
                -- not claim terminal loss or authorize staging cleanup.
                job.finishing = true
                for _, field in ipairs({"artifact_writer", "artifact_deferred"}) do
                    local writer = job[field]
                    if type(writer) == "table" and writer.file then
                        pcall(function()
                            writer.file:close()
                            writer.file = nil
                        end)
                    end
                end
                job.record.state = "unreachable"
                job.record.error = "The REAPER bridge stopped before the artifact worker exit was confirmed. "
                    .. "Native work may still be running."
                job.record.persistence_phase = "shutdown_uncertain"
                write_job(job)
            else
                job.cancel_state = job.cancel_state
                    or (job.record.artifact_producer and "cancelled" or "lost")
                job.cancel_error = job.cancel_error
                    or (job.record.artifact_producer and "The REAPER bridge stopped after the artifact worker exit was confirmed."
                        or "The REAPER bridge stopped before this job completed.")
                finish(job, job.cancel_state, job.cancel_error)
            end
        else
            finish(job, job.record.state, job.record.error, job.record.values)
        end
    end
    native_scripts.shutdown()
    resources.shutdown()
    store.heartbeat(true)
    -- Bridge-owned Lua producer writes have stopped on this serialized path.
    -- External worker deletion still requires its own free-lock proof.
    if not store.retire_generation(reason) and store.process_start_kind then
        report_cleanup("Could not publish the generation retirement proof.")
    end
end

function runtime.dispatch(tool, args, target)
    local handler = handlers[tool]
    check(handler, "Unknown REAPER runtime tool.")
    return handler(args, target)
end

local edit_requests = submodule("mcp_reaper_edit_requests.lua", json, check, common, {
    store = store, instance_id = instance_id, session_id = runtime.session_id, check_target = check_target,
    target_project = target_project, selected = selected, diagnostic = diagnostic,
    project_if_open = function(project)
        sync_projects()
        return projects_by_id[project.id] == project
    end,
})
handlers.get_edit_request = edit_requests.get_edit_request
runtime.apply_edit_request = edit_requests.apply_edit_request

local workflow_tools
local function workflow_handler(name)
    if not workflow_tools then
        workflow_tools = submodule("mcp_reaper_workflows.lua", json, check, common, runtime)
    end
    return workflow_tools[name]
end

artifacts = submodule("mcp_reaper_artifacts.lua", json, check, common, {
    store = store, runtime = runtime, instance_id = instance_id, session_id = runtime.session_id,
    source_directory = source_directory, root_directory = root_directory, new_id = new_id,
    target_project = target_project, workflow_handler = workflow_handler,
})

-- Mark producer ownership as soon as the private sink exists, before its first
-- payload byte. Producers may also call mcp.register_artifact explicitly; the
-- operation is idempotent for the same ID and kind.
local begin_sink = artifacts.begin_sink
function artifacts.begin_sink(project, options)
    local writer = begin_sink(project, options)
    local owner = options and options.owner
    local job = type(owner) == "table" and owner.job_id and live_jobs[owner.job_id]
    if job then
        local kind = options.format and options.format.kind == "binary" and "binary" or "export"
        local ok, problem = pcall(register_job_artifact, job, writer.artifact_id, kind)
        if not ok then
            pcall(writer.abort, writer)
            error(problem, 0)
        end
    end
    return writer
end

function handlers.start_artifact_export(args, target)
    options(args, {expected_session_id = true, request_id = true, expected_revision = true,
        source = true, deadline_seconds = true})
    local result = artifacts.start_export(args, target)
    result.job_id = result.job.job_id
    return result
end

-- ART-03 replaces only the large legacy analysis path. Small jobs continue in
-- the original cooperative handler, preserving its result shape and units.
function handlers.start_audio_analysis(args, target)
    return artifacts.start_audio_analysis(args, target)
end

return runtime
