local json, check, common, root_directory, source_directory = ...
local runtime = {handlers = {}}
local windows = package.config:sub(1, 1) == "\\"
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
-- Cheap process-local generation guard. The instance ID survives a bridge
-- reload in the same REAPER process, so a newer Lua session invalidates every
-- older callback immediately without a filesystem/manifest probe. The spool
-- path is hashed into the key so an unrelated spool (which reuses the process
-- instance ID) cannot evict this bridge. The native helper still owns the
-- durable generation fence for actual writes.
local function path_key(value)
    local hash = 2166136261
    value = tostring(value):gsub("\\", "/"):lower()
    for index = 1, #value do
        hash = ((hash ~ value:byte(index)) * 16777619) & 0xffffffff
    end
    return string.format("%08x", hash)
end
local session_generation_key = "session-generation:" .. instance_id .. ":" .. path_key(root_directory)
reaper.SetExtState(host_section, session_generation_key, runtime.session_id, false)
local function generation_current()
    return reaper.GetExtState(host_section, session_generation_key) == runtime.session_id
end
runtime.generation_current = generation_current
local function submodule(filename, ...)
    return assert(loadfile(source_directory .. filename))(...)
end
local store = submodule("mcp_reaper_runtime_store.lua", json, check, root_directory, instance_id, runtime.session_id)
local wire = submodule("mcp_reaper_runtime_wire.lua", json, check)
local async = submodule("mcp_reaper_async.lua", check)
runtime.async = async
local bridge_fs = submodule("mcp_reaper_bridge_fs.lua", json, check, {new_id = new_id})
local helper = bridge_fs.new(store)
helper.nonce = new_id()
local function trimmed(value)
    return (value:gsub("[/\\]+$", ""))
end
local function companion_manifest()
    if type(reaper.file_exists) ~= "function" then return nil end
    local source = trimmed(source_directory)
    local parent = source:gsub("[/\\][^/\\]+$", "")
    for _, directory in ipairs({source, parent}) do
        local candidate = directory .. "/artifact-worker.json"
        local ok, present = pcall(reaper.file_exists, candidate)
        if ok and present then return candidate end
    end
end
local function installed_source(resource)
    if type(resource) ~= "string" or resource == "" then return false end
    local expected = trimmed(resource):gsub("\\", "/") .. "/Scripts/mcp-reaper"
    return trimmed(source_directory):gsub("\\", "/"):lower() == expected:lower()
end
helper.companion = companion_manifest()
-- No verified companion candidate is an explicit Lua-only degraded install.
-- Presence is not trust: the verified supervisor still validates the archive
-- manifest/image before the helper is launched.
if helper.companion == nil then helper.candidate_missing = true end
helper.launch = function()
    -- Presence is only a candidate signal. The already verified asynchronous
    -- supervisor validates the manifest, build identity, receipt and executable
    -- image before starting it; the Lua bridge never executes or trusts the
    -- candidate on its own. An archive Layout has no GetResourcePath identity,
    -- so a nil resource is deliberate and must not skip bridge-fs.
    if not helper.companion then return nil end
    local resource
    if type(reaper.GetResourcePath) == "function" then
        local ok, value = pcall(reaper.GetResourcePath)
        if ok and installed_source(value) then resource = value end
    end
    return bridge_fs.command(store, source_directory, {nonce = helper.nonce, resource = resource})
end
runtime.bridge_fs = helper
store.bridge_fs = helper
function runtime.async_available()
    return windows and type(helper) == "table" and type(helper.enqueue) == "function"
        and type(helper.await) == "function" and type(helper.step) == "function"
        and not helper.candidate_missing
end
function runtime.bridge_mode()
    if type(helper.mode) == "function" then return helper:mode() end
    if helper.attached and helper:attached() then return "fast" end
    if helper.candidate_missing then return "degraded" end
    return "pending"
end
function runtime.step_client(allow_launch)
    if not windows or type(helper) ~= "table" or type(helper.step) ~= "function" then return false end
    if allow_launch ~= false and not helper:attached() and type(helper.enabled) == "function" and helper:enabled()
        and type(helper.ensure) == "function" then
        -- One bounded bootstrap attempt per turn. The supervisor owns the child
        -- process; this never waits for it and never falls back to per-operation
        -- PowerShell after a verified fast-mode candidate was selected.
        pcall(helper.ensure, helper)
    end
    if not helper:attached() then return false end
    local ok, problem = pcall(helper.step, helper)
    if not ok then helper.last_error = tostring(problem) end
    return ok
end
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

-- Track REAPER's native undo/UI critical sections cheaply. The wrappers are
-- installed once per REAPER process and only count nesting; a filesystem wait
-- must never be entered while either count is non-zero. If the host API table
-- is not writable, the edit-group probe in common still fails closed.
local native_guards = rawget(_G, "__mcp_reaper_native_guards_v1")
if not native_guards then
    native_guards = {undo = 0, ui = 0}
    local begin_block, end_block = reaper.Undo_BeginBlock2, reaper.Undo_EndBlock2
    local prevent_ui = reaper.PreventUIRefresh
    if type(begin_block) == "function" then
        pcall(function()
            reaper.Undo_BeginBlock2 = function(...)
                native_guards.undo = native_guards.undo + 1
                return begin_block(...)
            end
        end)
    end
    if type(end_block) == "function" then
        pcall(function()
            reaper.Undo_EndBlock2 = function(...)
                if native_guards.undo > 0 then native_guards.undo = native_guards.undo - 1 end
                return end_block(...)
            end
        end)
    end
    if type(prevent_ui) == "function" then
        pcall(function()
            reaper.PreventUIRefresh = function(delta)
                native_guards.ui = math.max(0, native_guards.ui + (tonumber(delta) or 0))
                return prevent_ui(delta)
            end
        end)
    end
    rawset(_G, "__mcp_reaper_native_guards_v1", native_guards)
end

local function native_guard_active()
    if common.in_edit_group and common.in_edit_group() then return true, "edit group" end
    if native_guards.undo > 0 then return true, "undo block" end
    if native_guards.ui > 0 then return true, "UI refresh suppression" end
    return false
end
runtime.native_guard_active = native_guard_active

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

local function restore_selection(previous, project, always_restore)
    sync_projects()
    if previous and projects_by_id[previous.id] and active_project ~= previous
        and (always_restore or (previous ~= project and (active_project == project or not projects_by_id[project.id]))) then
        reaper.SelectProjectInstance(previous.pointer)
        sync_projects()
    end
end

-- Validate the borrowed project entry by ID *and* pointer identity before any
-- native step resumes. A closed/replaced tab is a hard failure rather than a
-- silent native edit on whichever project happens to be active now.
local function validate_target(project)
    sync_projects()
    local live = projects_by_id[project.id]
    check(live and live.pointer == project.pointer,
        "The requested REAPER project tab closed or was replaced while the bridge waited; the request was not resumed.")
    if active_project ~= live then
        reaper.SelectProjectInstance(live.pointer)
        sync_projects()
        local selected_now = active_project
        check(selected_now and selected_now.id == project.id and selected_now.pointer == project.pointer,
            "REAPER could not reactivate the requested project after the bridge wait.")
    end
    return live
end

local target_guards = setmetatable({}, {__mode = "k"})
function runtime.target_guard(thread)
    return target_guards[thread or coroutine.running()]
end

-- Terminal job finalization and journal publication are metadata-only waits.
-- They may outlive the originating tab (a deleted target still needs a durable
-- terminal record), but they must never authorize another native edit.
function runtime.metadata_resume(enabled)
    local guard = target_guards[coroutine.running()]
    if not guard then return false end
    guard.metadata = enabled ~= false
    return true
end

local function selected_direct(project, callback, always_restore)
    local previous = active_project
    if not previous or previous ~= project then
        reaper.SelectProjectInstance(project.pointer)
        check(reaper.EnumProjects(-1) == project.pointer, "REAPER could not activate the requested project.")
    end
    local outcome = table.pack(pcall(callback, project.pointer))
    restore_selection(previous, project, always_restore)
    if not outcome[1] then error(outcome[2], 0) end
    return table.unpack(outcome, 2, outcome.n)
end

-- Windows can suspend a handler on a bridge-fs ticket. Execute the callback in
-- a private coroutine so this scope can restore the original tab selection
-- *before* yielding, then validate and reselect the intended target *before*
-- resuming any further native work.
local function selected_deferred(project, callback, always_restore)
    local previous = active_project
    if not previous or previous ~= project then
        reaper.SelectProjectInstance(project.pointer)
        check(reaper.EnumProjects(-1) == project.pointer, "REAPER could not activate the requested project.")
    end
    local thread = coroutine.create(function() return callback(project.pointer) end)
    target_guards[thread] = {project = project, previous = previous, always_restore = always_restore}
    local resume_args = {n = 0}
    while true do
        local returned = table.pack(coroutine.resume(
            thread, table.unpack(resume_args, 1, resume_args.n)))
        resume_args = {n = 0}
        if not returned[1] then
            target_guards[thread] = nil
            restore_selection(previous, project, always_restore)
            error(returned[2], 0)
        end
        if coroutine.status(thread) == "dead" then
            target_guards[thread] = nil
            restore_selection(previous, project, always_restore)
            return table.unpack(returned, 2, returned.n)
        end
        local yielded = returned[2]
        if async.is_main_call(yielded) then
            -- Synchronous main-thread dispatch runs inside the same deferred
            -- turn with the target project still selected.
            local outcome = coroutine.yield(yielded)
            resume_args = {outcome, n = 1}
        else
            -- Native guards must not span the wait. Always put the user's tab
            -- selection back first, even when a guard forces an immediate failure.
            restore_selection(previous, project, always_restore)
            if async.is_wait(yielded) then
                local guarded, guard = native_guard_active()
                if guarded then
                    async.settle(yielded.ticket,
                        "The bridge cannot suspend while a native " .. guard .. " is open; the request was not deferred.")
                    local valid, problem = pcall(validate_target, project)
                    if not valid then
                        pcall(coroutine.close, thread)
                        target_guards[thread] = nil
                        error(problem, 0)
                    end
                    -- Resume once so the await raises and the native scope unwinds
                    -- and rolls back in this same deferred turn.
                else
                    coroutine.yield(yielded)
                    local guard = target_guards[thread]
                    local valid, problem = true, nil
                    if not (guard and guard.metadata) then
                        valid, problem = pcall(validate_target, project)
                    end
                    if not valid then
                        -- Mark the ticket itself as failed before dropping the
                        -- suspended waiter; it must never look like a durable reply
                        -- for a project that is no longer the intended target.
                        yielded.ticket.error = problem
                        yielded.ticket.ready = true
                        pcall(coroutine.close, thread)
                        target_guards[thread] = nil
                        error(problem, 0)
                    end
                end
            else
                pcall(coroutine.close, thread)
                target_guards[thread] = nil
                error("The REAPER bridge handler suspended without a bridge-fs ticket.", 0)
            end
        end
    end
end

local function in_coroutine()
    local _, is_main = coroutine.running()
    return not is_main
end

function runtime.on_main(fn)
    local _, is_main = coroutine.running()
    if is_main or not async.can_main_call() then return fn() end
    local outcome = coroutine.yield(async.main_call(fn))
    if not outcome[1] then error(outcome[2], 0) end
    return table.unpack(outcome, 2, outcome.n)
end

local function selected(project, callback, always_restore)
    if windows and in_coroutine() then return selected_deferred(project, callback, always_restore) end
    return selected_direct(project, callback, always_restore)
end

function runtime.with_target(target, callback)
    local project = target_project(target)
    if target and target.project_id then return selected(project, callback, false) end
    if windows and in_coroutine() then return selected(project, callback, false) end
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
    local function run_on_main()
        return runtime.on_main(run)
    end
    if target and target.project_id then return selected(project, run_on_main, false) end
    if windows and in_coroutine() then return selected(project, run_on_main, false) end
    return run_on_main()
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
        local returned = table.pack(pcall(runtime.on_main, function()
            return invoke(table.unpack(inputs, 1, inputs.n))
        end))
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
    if windows and in_coroutine() then return selected(project, run, false) end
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

local function copy_public(public)
    local result = {}
    for key, value in pairs(public) do result[key] = value end
    return result
end

-- A live job's in-memory record may be ahead of its authoritative journal while
-- an asynchronous store.write_job is awaiting a native durability ack. Public
-- reads project only the last acknowledged snapshot until persistence settles.
local function job_view(record, job)
    if job and job.durable_public then return copy_public(job.durable_public) end
    return public_job(record)
end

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

-- Lua jobs can access their artifact_job table. Keep the native capture
-- capability and outstanding ticket private to the scheduler.
local captures = setmetatable({}, {__mode = "k"})

local function persist_record(job, record)
    record.updated_unix_ms = os.time() * 1000
    local ok, written, reason = pcall(store.write_job, record)
    if ok and not written and reason == "capture_pending" then return false, reason end
    if captures[job] then captures[job].pending = nil end
    if not ok or not written then
        if not job.persistence_error then report_cleanup("Could not save Lua job " .. record.job_id .. ".") end
        job.persistence_error = true
        return false
    end
    job.persistence_error = nil
    job.durable_public = public_job(record)
    return true
end

write_job = function(job)
    -- The render publisher becomes the sole writer once the candidate is
    -- staged. A cancellation or bridge reload must not overwrite its commit.
    if job.render_publication then return false end
    local capture = captures[job]
    -- Cancellation must reach the worker immediately. Keep its transition
    -- ordered before a terminal retry even if cleanup finishes in one turn.
    if capture and capture.cancelling then
        if not persist_record(job, capture.cancelling) then return false end
        capture.cancelling = nil
        if job.record.state == "cancelling" then return true end
    end
    local written, reason = persist_record(job, job.record)
    if reason == "capture_pending" and job.record.state == "cancelling" then
        capture.cancelling = json.decode(json.encode(job.record))
    end
    return written
end

local function poll_capture(job)
    local capture = captures[job]
    local pending = capture and capture.pending
    if not pending then return end
    local ack = store.poll_capture_progress(pending.ticket)
    if ack == pending.ticket then
        job.durable_public = pending.snapshot
        capture.pending = nil
    elseif ack == false then
        -- The next yield retries the latest record through the normal writer.
        capture.disabled, capture.pending = true, nil
    end
end

local function persist_yield(job)
    local record, saved = job.record, job.durable_public
    local progress_only = saved and saved.state == "running" and record.state == "running"
        and record.log == saved.log and record.log_truncated == saved.log_truncated
        and record.persistence_phase == "running" and not job.persistence_error
    local capture = captures[job]
    if progress_only and capture and capture.updated and not job.cancel_state
        and not capture.disabled and store.submit_capture_progress then
        -- The mutable record itself is the single latest waiting update.
        -- A slow writer never suspends the capture coroutine or its checks.
        if capture.pending then return end
        if record.progress ~= saved.progress or record.message ~= saved.message then
            record.updated_unix_ms = os.time() * 1000
            local ticket, reason = store.submit_capture_progress(record)
            if reason == "busy" then return end
            if ticket then
                capture.pending = {ticket = ticket, snapshot = json.decode(json.encode(public_job(record)))}
                return
            end
        end
    end
    if (capture and capture.pending) or not saved or record.state ~= saved.state
        or record.progress ~= saved.progress or record.message ~= saved.message
        or record.log ~= saved.log or record.log_truncated ~= saved.log_truncated then
        write_job(job)
    end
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
    if (progress ~= nil or message ~= nil) and captures[job] then captures[job].updated = nil end
    check(progress == nil or common.finite(progress) and progress >= 0 and progress <= 1,
        "Job progress must be a number from 0 to 1.")
    check(message == nil or type(message) == "string" and #message <= 1024 and utf8.len(message), "Invalid job progress message.")
    if progress ~= nil then job.record.progress = progress end
    if message ~= nil then job.record.message = message end
end

local function admit(project, args, inputs, factory, handles)
    check(generation_current(), "The bridge session generation was replaced; reload the bridge before native work.")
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
    -- Only start_native_job omits handles. A Lua script can imitate the
    -- worker's progress message and set fields on its own API table.
    if not handles then
        local capture = {}
        captures[job] = capture
        api.capture_progress = function(progress, message)
            apply_progress(job, progress, message)
            capture.updated = api.analysis_worker_ready == true and not job.cancel_state
        end
        api.flush_capture_progress = function()
            if not api.analysis_worker_ready or job.cancel_state or not generation_current() then return false end
            -- Only the worker can confirm drain. Never synthesize completion
            -- from an earlier fractional update while waiting for durability.
            if record.progress ~= 1 or record.message ~= "Waiting for the final analysis blocks" then return false end
            while not job.cancel_state and generation_current() do
                local saved = job.durable_public
                if job.persistence_error then return false end
                if not capture.pending and saved and saved.progress == 1 and saved.message == record.message then
                    capture.updated = nil
                    return true
                end
                -- Normal yield persistence submits the latest frame. On the
                -- next turn advance checks expiry and cancellation before
                -- polling the ticket and resuming this coroutine.
                api.yield()
            end
            return false
        end
    end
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
    check(generation_current(), "The bridge session generation was replaced; reload the bridge before native work.")
    sync_projects()
    local project = project_entries[pointer]
    check(project, "The requested REAPER project tab has closed.")
    return admit(project, args, {n = 0}, function(api) return function() return callback(api) end end)
end

function runtime.prepare_render_result(job, candidate_path, token, result)
    local values = wire.encode(table.pack(result), function()
        error("A render result cannot contain native handles.")
    end)
    local candidate = {}
    for key, value in pairs(job.record) do candidate[key] = value end
    candidate.state, candidate.persistence_phase = "completed", "terminal"
    candidate.updated_unix_ms, candidate.values = os.time() * 1000, values
    candidate.render_transaction = token
    candidate.render_files = result.artifacts or json.array({result.artifact})
    check(store.publish_private_record(candidate_path, candidate),
        "Could not prepare the durable render result.")
    job.record.render_transaction = token
    check(write_job(job), "Could not record ownership of render publication.")
    local path = store.job_path(candidate.instance_id, candidate.job_id)
    job.render_publication = {path = path, token = token, candidate = candidate}
end

function runtime.check_render_commit(job)
    local publication = job.render_publication
    if not publication then return end
    local record = store.read_private_record(publication.path)
    if record and record.render_transaction == publication.token and record.state == "completed"
        and record.job_id == job.record.job_id and record.session_id == job.record.session_id
        and record.project_id == job.record.project_id then
        return publication.candidate
    end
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
    local record, job = find_job(args, target)
    return {job = job_view(record, job)}
end

function handlers.list_jobs(args, target)
    options(args, {})
    check_target(target)
    local jobs = json.array()
    for _, record in ipairs(store.jobs(false, max_job_records, target and target.project_id)) do
        local live = live_jobs[record.job_id]
        local summary = job_view(record, live)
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
    local view = job_view(record, job)
    -- Once finish() has fixed the terminal result, cancellation is too late and
    -- must not replace a completed/failed/cancelled outcome while its terminal
    -- acknowledgement is pending.
    if job and (job.finishing or job.finalized or job.persistence_pending) then return {job = view} end
    if store.terminal[view.state] then return {job = view} end
    check(job, "Select the job's originating live REAPER instance to cancel it.")
    request_cancel(job, "cancelled")
    return {job = job_view(record, job)}
end

function handlers.forget_job(args, target)
    local record, job = find_job(args, target)
    check(record.instance_id == instance_id, "Select the originating REAPER instance to forget this Lua job.")
    if job and job.persistence_pending then
        check(false, "The terminal job journal is not durable yet; resolve persistence before forgetting it.")
    end
    local view = job_view(record, job)
    check(store.terminal[view.state], "Only a terminal Lua job can be forgotten.")
    check(not artifact_pending(record),
        "This terminal artifact job retains producer commit evidence and cannot be forgotten yet.")
    check(store.remove_job(record.job_id), "Could not forget the Lua job record.")
    return {forgotten = true}
end

local function finish(job, state, failure, values, primary_error)
    local record = job.record
    if job.render_publication then
        local committed = runtime.check_render_commit(job)
        if committed then
            state, failure, values = "completed", nil, committed.values
        else
            -- There is no worker settlement proof. Keep the journal and
            -- staging available to the publisher and to recovery readers.
            job.finishing = true
            for index = #job.finalizers, 1, -1 do pcall(job.finalizers[index]) end
            pcall(coroutine.close, job.thread)
            live_jobs[record.job_id] = nil
            return
        end
    end
    if job.finalized then
        job.persistence_pending = true
        if write_job(job) then
            job.persistence_pending = nil
            live_jobs[record.job_id], terminal_retry[record.job_id] = nil, nil
        else
            terminal_retry[record.job_id] = job
        end
        return
    end
    job.finishing = true
    job.wait_ticket = nil
    -- Finalization/journal waits are metadata-only and must stay durable even
    -- when the originating project tab closed while the job was pending.
    runtime.metadata_resume(true)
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
    if job.render_publication then
        live_jobs[record.job_id], terminal_retry[record.job_id] = nil, nil
        return
    end
    -- Mark the terminal state unacknowledged *before* the potentially yielding
    -- write. Public reads keep projecting the last durable snapshot while this
    -- is true; forget/cancel cannot race the acknowledgement window.
    job.persistence_pending = true
    if write_job(job) then
        job.persistence_pending = nil
        live_jobs[record.job_id], terminal_retry[record.job_id] = nil, nil
    else
        -- Keep the terminal in-memory record until the journal write succeeds.
        -- A crash leaves the previous queued/running state, which store.read_job
        -- promotes to an authoritative lost/expired terminal record.
        live_jobs[record.job_id], terminal_retry[record.job_id] = job, job
    end
end

local function retry_terminal_writes()
    for id, job in pairs(terminal_retry) do
        if write_job(job) then
            job.persistence_pending = nil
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

-- A managed job is advanced from the maintenance coroutine, so a callback run
-- there is not the main ReaScript Lua thread. Some native APIs (notably audio
-- accessors on Linux) require that thread. Park the callback here and run it
-- from runtime.tick() after the maintenance coroutine has returned, while the
-- deferred callback itself is still at top level.
local pending_main = nil

local function advance(job, now)
    if job.finishing then return end
    local project, record = job.project, job.record
    if not generation_current() then
        finish(job, job.cancel_state or "failed",
            job.cancel_error or "The bridge session generation was replaced; native work was not resumed.")
        return
    end
    sync_projects()
    local project_open = projects_by_id[project.id]
    if not project_open then
        request_cancel(job, "failed", "The originating REAPER project tab closed.")
    elseif job.deadline and now >= job.deadline then
        request_cancel(job, "expired", "Lua job deadline elapsed.")
    end
    poll_capture(job)
    local stop = job.cancel_state and (not job.cooperative_cancel or not job.started)
    if stop then
        -- Cancellation/expiry/ownership loss closes a suspended fs waiter
        -- without resuming the body.
    elseif job.wait_ticket then
        if not async.ready(job.wait_ticket) then return end
        job.wait_ticket = nil
        if not projects_by_id[project.id] then
            finish(job, job.cancel_state or "failed",
                job.cancel_error or "The originating REAPER project tab closed while the job waited.")
            return
        end
    elseif now < job.awake then
        return
    end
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
                pending_main = {job = job, call = main_call}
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
        elseif coroutine.status(job.thread) ~= "dead" and async.is_wait(returned[2]) then
            -- The same bridge-fs ticket marker used by request and maintenance
            -- coroutines. Keep the body suspended and never re-run its prefix.
            job.wait_ticket = returned[2].ticket
            write_job(job)
        elseif coroutine.status(job.thread) == "dead" then
            if job.render_publication then
                finish(job, "failed", "Render publication did not confirm a durable result.")
                return
            elseif job.cancel_state then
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
            persist_yield(job)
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

-- Run at top level of a deferred callback, never from the maintenance
-- coroutine. The job stays suspended in mcp.main() until its next turn.
local function flush_pending_main()
    local pending = pending_main
    if not pending then return end
    pending_main = nil
    local job = pending.job
    if job.finishing or not live_jobs[job.record.job_id] then return end
    if not generation_current() then
        finish(job, job.cancel_state or "failed",
            job.cancel_error or "The bridge session generation was replaced; main-thread work was not run.")
        return
    end
    sync_projects()
    if not projects_by_id[job.project.id] then
        finish(job, job.cancel_state or "failed",
            job.cancel_error or "The originating REAPER project tab closed before its main-thread operation.")
        return
    end
    local ok, problem = pcall(selected_direct, job.project, function()
        job.main_result = main_step(job, pending.call)
    end, true)
    if not ok and live_jobs[job.record.job_id] then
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

-- On Windows a synchronous reload otherwise launches PowerShell once for
-- every retained receipt before the verified helper can service any reads.
local startup_scans = {}
local function defer_scan(scan)
    startup_scans[#startup_scans + 1] = scan
end
local native_scripts = submodule("mcp_reaper_native_scripts.lua", json, check, common, {
    defer_scan = runtime.async_available() and defer_scan or nil,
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

local function format_ack_age(status)
    if type(status) ~= "table" or status.ack_age_ms == nil then
        return "unavailable"
    end
    local age = tostring(status.ack_age_ms) .. "ms"
    if status.ack_source then
        return age .. " (" .. tostring(status.ack_source) .. ")"
    end
    return age
end

local next_heartbeat, next_sweep = 0, 0
local maintenance = async.maintenance(function()
    if windows and not runtime.async_available() then
        local ok, problem = pcall(helper.tick, helper)
        if not ok and not helper.last_error then helper.last_error = tostring(problem) end
    end
    local now = reaper.time_precise()
    local degraded_windows = windows and not runtime.async_available()
    local heartbeat_interval = degraded_windows and 3 or 1
    local heartbeat_ran = false
    if now >= next_heartbeat then
        next_heartbeat = reaper.time_precise() + heartbeat_interval
        if not windows and store.process_start_kind == "linux-proc-start" then
            -- A broken publisher must not starve cancellation, job cleanup
            -- or retries. Suspend new claims until publication succeeds.
            local ok, published = pcall(store.heartbeat, false)
            local status = type(store.publisher_status) == "function" and store.publisher_status() or nil
            local available
            if status ~= nil then
                available = status.available == true
            else
                available = type(store.publisher_available) ~= "function" or store.publisher_available()
            end
            if not ok or not published or not available then
                local failed_check, reason, detail
                if not ok then
                    failed_check = "heartbeat_exception"
                    reason = "exception"
                    detail = diagnostic(published)
                elseif not published then
                    if status and status.publisher_exited then
                        failed_check = "publisher_exited"
                        reason = status.reason or "publisher_exited"
                    else
                        failed_check = "heartbeat_rejected"
                        reason = (status and (status.last_write_error or status.reason)) or "heartbeat_false"
                    end
                else
                    if status and status.publisher_exited then
                        failed_check = "publisher_exited"
                        reason = status.reason or "publisher_exited"
                    else
                        failed_check = "publisher_availability"
                        reason = (status and status.reason) or "ack_stale"
                    end
                end
                local publisher_exited = (failed_check == "publisher_exited")
                    or (status ~= nil and status.publisher_exited == true)
                local previous = runtime.publication_failure
                local should_report = (not runtime.publication_failed)
                    or (previous and not previous.publisher_exited and publisher_exited)
                runtime.publication_failed = true
                runtime.publication_failure = {
                    check = failed_check,
                    reason = reason,
                    detail = detail,
                    publisher_exited = publisher_exited,
                    ack_age_ms = status and status.ack_age_ms or nil,
                    ack_source = status and status.ack_source or nil,
                    exited_child = status and status.exited_child or nil,
                    paused_at = (previous and previous.paused_at) or now,
                }
                if should_report then
                    local age_text = format_ack_age(status)
                    if publisher_exited then
                        local child_suffix = (status and status.exited_child)
                            and (", child=" .. tostring(status.exited_child)) or ""
                        report_cleanup("Linux manifest publisher exited (check=" .. failed_check
                            .. ", reason=" .. tostring(reason) .. child_suffix
                            .. ", last ack age=" .. age_text
                            .. "). New requests are paused and will not resume automatically. "
                            .. "Reload the bridge (run 'MCP REAPER: Start bridge' or re-run mcp_reaper_bridge.lua) to restart the publisher.")
                    else
                        local detail_suffix = detail and (", detail=" .. detail) or ""
                        report_cleanup("Linux manifest publication paused (check=" .. failed_check
                            .. ", reason=" .. tostring(reason) .. detail_suffix
                            .. ", last ack age=" .. age_text
                            .. "). New requests are paused until publication recovers.")
                    end
                end
            elseif runtime.publication_failed then
                local previous = runtime.publication_failure or {}
                local paused_ms = math.max(0, math.floor((now - (previous.paused_at or now)) * 1000 + 0.5))
                local age_text = format_ack_age(status)
                runtime.publication_failed = nil
                runtime.publication_failure = nil
                runtime.last_publication_recovery = {
                    previous_check = previous.check,
                    previous_reason = previous.reason,
                    paused_ms = paused_ms,
                    ack_age_ms = status and status.ack_age_ms or nil,
                    ack_source = status and status.ack_source or nil,
                    recovered_at = now,
                }
                report_cleanup("Linux manifest publication recovered after " .. tostring(paused_ms)
                    .. "ms (previous check=" .. tostring(previous.check or "unknown")
                    .. ", reason=" .. tostring(previous.reason or "unknown")
                    .. ", last ack age=" .. age_text
                    .. "). Request polling has resumed.")
            else
                runtime.publication_failed = nil
                runtime.publication_failure = nil
            end
        else
            check(store.heartbeat(false), "Could not publish the REAPER bridge instance manifest.")
        end
        heartbeat_ran = true
    end
    if now >= next_sweep then
        next_sweep = now + 0.25
        runtime.observe_project_changes()
    end
    while #startup_scans > 0 do
        pcall(table.remove(startup_scans, 1))
    end
    -- In degraded Windows mode, stagger native-script inventory scans away from
    -- heartbeat turns so one deferred callback never stacks two PowerShell
    -- calls past the bridge request timeout.
    native_scripts.tick(degraded_windows and heartbeat_ran)
    retry_terminal_writes()
    local job = table.remove(queue, 1)
    if job then
        advance(job, now)
        if live_jobs[job.record.job_id] and not job.finishing then queue[#queue + 1] = job end
    end
    -- Degraded-mode startup/recovery scans can take several seconds on Windows;
    -- refresh the heartbeat before returning if the interval already elapsed.
    if degraded_windows and reaper.time_precise() >= next_heartbeat then
        check(store.heartbeat(false), "Could not publish the REAPER bridge instance manifest.")
        next_heartbeat = reaper.time_precise() + heartbeat_interval
    end
end)

-- Exactly one maintenance pass runs per deferred turn. A pass may suspend on a
-- bridge-fs ticket; later turns resume it only after the ticket settles, never
-- overlapping it with another tick.
local async_was_available = false
function runtime.tick()
    if stopped or not generation_current() then return end
    local available = runtime.async_available()
    if available then
        async_was_available = true
    elseif async_was_available and maintenance:waiting() then
        -- A verified fast-mode candidate that had been available disappeared
        -- during bootstrap. Do not leave the single maintenance pass pinned to
        -- a ticket that can never settle; abandon and fail closed.
        maintenance:abandon()
        runtime.last_maintenance_error =
            "The bridge-fs fast-mode candidate became unavailable during maintenance."
        return "error", runtime.last_maintenance_error
    end
    local status, problem = maintenance:step()
    if status == "error" then
        runtime.last_maintenance_error = diagnostic(problem)
    end
    flush_pending_main()
    return status
end

local shutdown_thread, shutdown_state, shutdown_pending, shutdown_failure, shutdown_finished

local function normalize_shutdown_reason(reason)
    if reason == "bridge_replaced" or reason == "shutdown" then return reason end
    if runtime.async_available() then
        return generation_current() and "shutdown" or "bridge_replaced"
    end
    local manifest = store.manifest(instance_id)
    return manifest and manifest.session_id ~= runtime.session_id and "bridge_replaced" or "shutdown"
end

-- One resumable body owns journal/job cleanup and then the native stop proof.
-- Deferred callers drive it until done or until their own deadline/atexit
-- boundary. A ticket is never resumed early and an unacknowledged drain is
-- always uncertainty, never durable success.
local function shutdown_body(reason, state)
    -- Global hooks run before any live job finalization. They may write worker
    -- cancel records for jobs that are no longer live, but never confirm exit.
    for index = #global_shutdown_hooks, 1, -1 do
        local ok, problem = pcall(global_shutdown_hooks[index])
        if not ok then report_cleanup(diagnostic(problem)) end
    end
    if store.stop_capture_progress then
        check(store.stop_capture_progress(), "Could not fence capture progress during shutdown.")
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
    local attached = helper and helper.attached and helper:attached()
    local degraded = not helper or helper.candidate_missing
        or type(helper.degraded) == "function" and helper:degraded()
    -- POSIX/Linux and Lua-only compatibility installations have no native
    -- fast-mode fence. Publish the durable Lua retirement proof after the local
    -- writer has stopped so a later generation can prove this one is closed.
    if not windows or degraded then
        local stopped_ok, stopped = pcall(store.heartbeat, true)
        if helper and type(helper.drain) == "function" then
            pcall(helper.drain, helper, reason)
        end
        -- POSIX heartbeat(true) also fences capture and joins the publisher.
        -- An absent Windows client says nothing about either POSIX writer.
        state.stopping_ack = stopped_ok and stopped == true
        state.drain_ack = state.stopping_ack and (not windows or not attached)
        if not state.drain_ack then
            state.uncertain = true
            return
        end
        local retired = store.retire_generation and store.retire_generation(reason)
        if retired == false and store.process_start_kind then
            report_cleanup("Could not publish the generation retirement proof.")
        end
        state.uncertain = retired ~= true
        return
    end
    if not runtime.async_available() then
        -- A candidate exists but this transitional client cannot acknowledge a
        -- native stop. Send the bounded legacy stop and leave retirement
        -- unclaimed rather than publishing a stale Lua proof.
        pcall(store.heartbeat, true)
        if type(helper.drain) == "function" then pcall(helper.drain, helper, reason) end
        state.uncertain = true
        report_cleanup("The bridge-fs client cannot acknowledge a native stop; retirement was not claimed.")
        return
    end
    -- Verified fast mode: the native helper owns the durable stopping fence.
    -- Queue the explicit tick(0) stopping heartbeat, wait for its durable ack,
    -- then drain with the canonical retirement proof. The client normalizes
    -- bridge_replaced to a shutdown drain with the retirement reason retained.
    helper.tick_sequence = (helper.tick_sequence or 0) + 1
    local stopped_reply = helper:await("tick", {
        tick_unix_ms = 0, tick_seq = helper.tick_sequence,
    }, {timeout_ms = 3000, retries = 0})
    check(type(stopped_reply) == "table" and stopped_reply.status == "applied",
        "The bridge-fs helper did not acknowledge the stopping heartbeat.")
    state.stopping_ack = true
    local reply = helper:await("drain", {reason = reason, retire_generation_reason = reason},
        {timeout_ms = 3000, retries = 0})
    check(type(reply) == "table" and reply.status == "draining",
        "The bridge-fs helper rejected the retirement drain.")
    state.drain_ack = true
    state.uncertain = false
end

function runtime.begin_shutdown(reason)
    if shutdown_finished then return shutdown_state end
    if shutdown_thread then return shutdown_state end
    if not stopped then
        stopped = true
        maintenance:abandon()
    end
    reason = normalize_shutdown_reason(reason)
    shutdown_state = {stopping_ack = false, drain_ack = false, uncertain = true, reason = reason}
    runtime.shutdown_state = shutdown_state
    shutdown_thread = coroutine.create(function()
        shutdown_body(reason, shutdown_state)
        shutdown_state.completed = true
    end)
    return shutdown_state
end

-- One bounded deferred pass. It performs at most one client:step outside the
-- waiting coroutine and resumes only a settled ticket.
function runtime.step_shutdown()
    if not shutdown_thread then return shutdown_finished and "done" or "idle" end
    if coroutine.status(shutdown_thread) == "dead" then
        shutdown_state.completed = true
        shutdown_thread, shutdown_pending = nil, nil
        return "done"
    end
    if shutdown_pending then
        if not async.ready(shutdown_pending) then
            local ok, problem = pcall(runtime.step_client, false)
            if not ok then
                shutdown_failure = problem
                shutdown_state.uncertain = true
                shutdown_state.error = diagnostic(problem)
                return "waiting", problem
            end
            if not async.ready(shutdown_pending) then return "waiting" end
        end
        shutdown_pending = nil
    end
    local returned = table.pack(coroutine.resume(shutdown_thread))
    if not returned[1] then
        shutdown_failure = returned[2]
        shutdown_state.uncertain = true
        shutdown_state.error = diagnostic(returned[2])
        shutdown_thread, shutdown_pending = nil, nil
        return "error", returned[2]
    end
    if coroutine.status(shutdown_thread) == "dead" then
        shutdown_state.completed = true
        shutdown_thread, shutdown_pending = nil, nil
        return "done"
    end
    if not async.is_wait(returned[2]) then
        shutdown_failure = "The bridge shutdown suspended without a bridge-fs ticket."
        shutdown_state.uncertain = true
        pcall(coroutine.close, shutdown_thread)
        shutdown_thread, shutdown_pending = nil, nil
        return "error", shutdown_failure
    end
    shutdown_pending = returned[2].ticket
    return "waiting", shutdown_pending
end

local shutdown_reported, shutdown_best_effort_sent
function runtime.finish_shutdown()
    if not shutdown_finished then
        shutdown_finished = true
        if shutdown_thread then
            pcall(coroutine.close, shutdown_thread)
            shutdown_thread, shutdown_pending = nil, nil
            shutdown_state.uncertain = true
        end
    end
    if shutdown_state and not shutdown_state.drain_ack and shutdown_state.uncertain then
        -- Best effort only: enqueue the stopping tick and drain behind whatever
        -- the unfinished journal pass already queued. No acknowledgement means
        -- no persistence claim; two bounded client passes just give the helper
        -- a chance to observe the requests before the supervisor cleans up.
        if not shutdown_best_effort_sent and runtime.async_available() and helper:attached()
            and type(helper.heartbeat) == "function" and type(helper.drain) == "function" then
            shutdown_best_effort_sent = true
            pcall(helper.heartbeat, helper, true, {timeout_ms = 3000})
            pcall(helper.drain, helper, shutdown_state.reason, {
                retire_generation_reason = shutdown_state.reason, timeout_ms = 3000,
            })
            for _ = 1, 2 do pcall(runtime.step_client, false) end
        end
        if not shutdown_reported then
            shutdown_reported = true
            report_cleanup(shutdown_failure
                or "The bridge-fs helper did not acknowledge stopping and retirement; "
                .. "no durable retirement proof was claimed.")
        end
    end
    return shutdown_state
end

-- Atexit/bounded compatibility entry point. While REAPER is alive the bridge
-- uses begin/step/finish across deferred turns instead. Here only a handful of
-- immediate passes are attempted: persistence remains explicitly uncertain if
-- tick(0)/drain have not settled, and the supervisor owns child cleanup.
function runtime.shutdown(reason)
    local state = runtime.begin_shutdown(reason)
    for _ = 1, 8 do
        local status = runtime.step_shutdown()
        if status == "done" or status == "error" or status == "idle" then break end
    end
    return runtime.finish_shutdown()
end

function runtime.dispatch(tool, args, target)
    local handler = handlers[tool]
    check(handler, "Unknown REAPER runtime tool.")
    check(generation_current(), "The bridge session generation was replaced; reload the bridge before native work.")
    return handler(args, target)
end

local edit_requests = submodule("mcp_reaper_edit_requests.lua", json, check, common, {
    defer_scan = runtime.async_available() and defer_scan or nil,
    store = store, instance_id = instance_id, session_id = runtime.session_id, check_target = check_target,
    target_project = target_project, selected = selected, diagnostic = diagnostic,
    project_if_open = function(project)
        sync_projects()
        return projects_by_id[project.id] == project
    end,
})
handlers.get_edit_request = edit_requests.get_edit_request
function runtime.apply_edit_request(...)
    check(generation_current(), "The bridge session generation was replaced; reload the bridge before native work.")
    return edit_requests.apply_edit_request(...)
end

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
