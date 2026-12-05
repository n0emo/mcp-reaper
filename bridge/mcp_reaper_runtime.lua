local json, check, common, root_directory, source_directory = ...
local runtime = {handlers = {}}
local handlers = runtime.handlers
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
local live_jobs, queue = {}, {}

local function public_job(record)
    local public = {}
    for key, value in pairs(record) do
        if key ~= "created_unix_ms" then public[key] = value end
    end
    return public
end

local function write_job(job)
    local ok, written = pcall(store.write_job, job.record)
    if not ok or not written then
        if not job.persistence_error then report_cleanup("Could not save Lua job " .. job.record.job_id .. ".") end
        job.persistence_error = true
        return false
    end
    job.persistence_error = nil
    return true
end

local function prune_jobs()
    local existing = store.jobs(true)
    local excess = #existing - max_job_records + 1
    if excess <= 0 then return end
    for index = #existing, 1, -1 do
        local record = existing[index]
        if store.terminal[record.state] and store.remove_job(record.job_id) then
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
    local record = {job_id = id, instance_id = instance_id, session_id = runtime.session_id, project_id = project.id,
        state = "queued", log = "", log_truncated = false, wire_version = wire.version, created_unix_ms = os.time() * 1000}
    local now = reaper.time_precise()
    local job = {record = record, project = project, finalizers = {}, handles = handles or {}, awake = now, limit = limit,
        deadline = deadline and now + deadline, expected_revision = args.expected_revision, read_only = args.read_only,
        cooperative_cancel = args.cooperative_cancel}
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
    local record = job and job.record or store.read_job(args.job_id)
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
    local record = find_job(args, target)
    check(store.terminal[record.state], "Only a terminal Lua job can be forgotten.")
    check(store.remove_job(record.job_id), "Could not forget the Lua job record.")
    return {forgotten = true}
end

local function finish(job, state, failure, values, primary_error)
    job.finishing = true
    local record = job.record
    local errors = {}
    local ok, closed, problem = pcall(coroutine.close, job.thread)
    if not ok then
        errors[#errors + 1] = diagnostic(closed)
    elseif not closed and not rawequal(problem, primary_error) then
        errors[#errors + 1] = diagnostic(problem)
    end
    for index = #job.finalizers, 1, -1 do
        local ok, problem = pcall(job.finalizers[index])
        if not ok then errors[#errors + 1] = diagnostic(problem) end
    end
    if #errors > 0 then record.cleanup_error = bounded_text(table.concat(errors, "\n"), max_error) end
    record.state, record.error, record.values = state, failure, values
    write_job(job)
    live_jobs[record.job_id] = nil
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
            record.state = "running"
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
            finish(job, "failed", exhausted[1] and "Lua instruction limit exceeded." or diagnostic(returned[2]), nil, returned[2])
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
    if not ok and live_jobs[record.job_id] then finish(job, "failed", diagnostic(problem)) end
    runtime.observe_project_changes()
end

local discovery = submodule("mcp_reaper_discovery.lua", json, check, runtime, common, submodule, store)
for name, handler in pairs(discovery) do handlers[name] = handler end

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
local stopped = false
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
    local job = table.remove(queue, 1)
    if job then
        if job.awake <= now or job.cancel_state or (job.deadline and job.deadline <= now) then sync_projects() end
        advance(job, now)
        if live_jobs[job.record.job_id] then queue[#queue + 1] = job end
    end
end

function runtime.shutdown()
    if stopped then return end
    stopped = true
    for _, job in pairs(live_jobs) do
        finish(job, "lost", "The REAPER bridge stopped before this job completed.")
    end
    native_scripts.shutdown()
    resources.shutdown()
    store.heartbeat(true)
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

return runtime
